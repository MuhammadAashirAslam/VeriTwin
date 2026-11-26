"""Twin plugin discovery and isolated registration."""

from __future__ import annotations

import importlib
import importlib.metadata
import importlib.util
import inspect
import pkgutil
from collections.abc import Iterator
from types import ModuleType
from typing import Any

from veritwin.core.contracts import BaseTwin

TWIN_ENTRYPOINT_GROUP = "veritwin.twins"


class TwinRegistryError(Exception):
    """Base error raised by TwinRegistry operations."""


class TwinAlreadyRegisteredError(TwinRegistryError):
    """Raised when registering a twin with a name already in the registry."""


class TwinConflictError(TwinRegistryError):
    """Raised when a twin's mount prefix or owned tables collide with another twin."""


class TwinNotFoundError(TwinRegistryError):
    """Raised when looking up or removing an unregistered twin name."""


def _instantiate_twin_candidate(candidate: Any, source: str) -> BaseTwin:
    """Resolve a BaseTwin instance from an instance, subclass, or zero-arg factory."""
    if isinstance(candidate, BaseTwin):
        return candidate
    if inspect.isclass(candidate) and issubclass(candidate, BaseTwin):
        if inspect.isabstract(candidate):
            raise TwinRegistryError(f"Twin candidate from {source} is abstract: {candidate!r}")
        return candidate()
    if callable(candidate):
        result = candidate()
        if isinstance(result, BaseTwin):
            return result
    raise TwinRegistryError(
        f"Twin candidate from {source} must be a BaseTwin instance, concrete subclass, "
        f"or zero-argument factory returning BaseTwin; got {candidate!r}."
    )


def _extract_twin_from_module(module: ModuleType) -> BaseTwin | None:
    """Inspect a plugin module for a twin factory, class, or concrete BaseTwin subclass."""
    if hasattr(module, "create_twin") and callable(module.create_twin):
        return _instantiate_twin_candidate(module.create_twin, f"{module.__name__}.create_twin")
    if hasattr(module, "TWIN_CLASS"):
        return _instantiate_twin_candidate(module.TWIN_CLASS, f"{module.__name__}.TWIN_CLASS")

    subclasses = [
        obj
        for _, obj in inspect.getmembers(module, inspect.isclass)
        if issubclass(obj, BaseTwin)
        and obj is not BaseTwin
        and not inspect.isabstract(obj)
        and obj.__module__ == module.__name__
    ]
    if len(subclasses) == 1:
        return subclasses[0]()
    if len(subclasses) > 1:
        names = ", ".join(cls.__name__ for cls in subclasses)
        raise TwinRegistryError(
            f"Ambiguous twin plugin module {module.__name__!r}: found multiple BaseTwin "
            f"subclasses ({names}). Define create_twin() or TWIN_CLASS explicitly."
        )
    return None


class TwinRegistry:
    """Registry managing isolated VeriTwin plugins with collision enforcement."""

    def __init__(self) -> None:
        self._twins: dict[str, BaseTwin] = {}
        self._mount_owners: dict[str, str] = {}
        self._table_owners: dict[str, str] = {}

    def register(self, twin: BaseTwin) -> None:
        """Register a twin while enforcing unique name, mount prefix, and table ownership."""
        if not isinstance(twin, BaseTwin):
            raise TwinRegistryError(f"Expected a BaseTwin instance, got {type(twin).__name__}.")

        meta = twin.meta
        if meta.name in self._twins:
            raise TwinAlreadyRegisteredError(f"Twin {meta.name!r} is already registered.")

        existing_mount_owner = self._mount_owners.get(meta.mount_prefix)
        if existing_mount_owner is not None:
            raise TwinConflictError(
                f"Twin {meta.name!r} mount_prefix {meta.mount_prefix!r} conflicts with "
                f"registered twin {existing_mount_owner!r}."
            )

        for table in meta.tables:
            lower_table = table.lower()
            existing_table_owner = self._table_owners.get(lower_table)
            if existing_table_owner is not None:
                raise TwinConflictError(
                    f"Twin {meta.name!r} table {table!r} conflicts with registered twin "
                    f"{existing_table_owner!r}."
                )

        self._twins[meta.name] = twin
        self._mount_owners[meta.mount_prefix] = meta.name
        for table in meta.tables:
            self._table_owners[table.lower()] = meta.name

    def unregister(self, name: str) -> BaseTwin:
        """Remove and return a registered twin, releasing its mount prefix and tables."""
        twin = self._twins.pop(name, None)
        if twin is None:
            raise TwinNotFoundError(f"Twin {name!r} is not registered.")
        self._mount_owners.pop(twin.meta.mount_prefix, None)
        for table in twin.meta.tables:
            self._table_owners.pop(table.lower(), None)
        return twin

    def get(self, name: str) -> BaseTwin:
        """Retrieve a registered twin by name."""
        twin = self._twins.get(name)
        if twin is None:
            raise TwinNotFoundError(f"Twin {name!r} is not registered.")
        return twin

    def list_twins(self) -> list[BaseTwin]:
        """Return all registered twins in deterministic name order."""
        return [self._twins[name] for name in sorted(self._twins)]

    def names(self) -> tuple[str, ...]:
        """Return sorted names of all registered twins."""
        return tuple(sorted(self._twins))

    def owner_of_table(self, table: str) -> str | None:
        """Return the name of the twin owning a SQLite table, or None if unowned."""
        return self._table_owners.get(table.lower())

    def discover_builtins(
        self,
        package_name: str = "veritwin.twins",
        *,
        skip_existing: bool = False,
    ) -> list[BaseTwin]:
        """Discover and register built-in twin subpackages under the given package."""
        package = importlib.import_module(package_name)
        package_paths = getattr(package, "__path__", None)
        if package_paths is None:
            return []

        discovered: list[BaseTwin] = []
        for module_info in sorted(pkgutil.iter_modules(package_paths), key=lambda m: m.name):
            if module_info.name.startswith("_"):
                continue

            subpkg_name = f"{package_name}.{module_info.name}"
            subpkg = importlib.import_module(subpkg_name)
            twin = _extract_twin_from_module(subpkg)
            if twin is None:
                twin_submodule_name = f"{subpkg_name}.twin"
                if importlib.util.find_spec(twin_submodule_name) is not None:
                    twin_module = importlib.import_module(twin_submodule_name)
                    twin = _extract_twin_from_module(twin_module)

            if twin is None:
                continue

            if skip_existing and twin.meta.name in self._twins:
                continue
            self.register(twin)
            discovered.append(twin)

        return discovered

    def discover_entrypoints(
        self,
        group: str = TWIN_ENTRYPOINT_GROUP,
        *,
        skip_existing: bool = False,
    ) -> list[BaseTwin]:
        """Discover and register external twin plugins exposed via Python entry points."""
        eps = importlib.metadata.entry_points(group=group)
        discovered: list[BaseTwin] = []
        for ep in sorted(eps, key=lambda item: item.name):
            loaded = ep.load()
            twin = _instantiate_twin_candidate(loaded, f"entrypoint:{group}:{ep.name}")
            if skip_existing and twin.meta.name in self._twins:
                continue
            self.register(twin)
            discovered.append(twin)
        return discovered

    def discover_all(self, *, skip_existing: bool = False) -> list[BaseTwin]:
        """Discover both built-in twins and external entry-point twins."""
        discovered = self.discover_builtins(skip_existing=skip_existing)
        discovered.extend(self.discover_entrypoints(skip_existing=skip_existing))
        return discovered

    def __contains__(self, name: object) -> bool:
        return isinstance(name, str) and name in self._twins

    def __len__(self) -> int:
        return len(self._twins)

    def __iter__(self) -> Iterator[BaseTwin]:
        return iter(self.list_twins())


def default_registry() -> TwinRegistry:
    """Create a TwinRegistry populated with all discovered built-in and entry-point twins."""
    registry = TwinRegistry()
    registry.discover_all()
    return registry


__all__ = [
    "TWIN_ENTRYPOINT_GROUP",
    "TwinAlreadyRegisteredError",
    "TwinConflictError",
    "TwinNotFoundError",
    "TwinRegistry",
    "TwinRegistryError",
    "default_registry",
]
