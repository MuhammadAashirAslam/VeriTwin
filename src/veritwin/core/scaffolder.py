"""Build a runnable twin in a VeriTwin source tree from an OpenAPI document."""

from __future__ import annotations

import json
import keyword
import re
from pathlib import Path
from string import Template

import yaml

_TEMPLATES = Path(__file__).with_name("templates")


def _resources(path: Path) -> list[str]:
    text = path.read_text(encoding="utf-8")
    try:
        try:
            spec = json.loads(text)
        except json.JSONDecodeError:
            spec = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ValueError("Invalid YAML or JSON document") from exc
    if not isinstance(spec, dict) or not str(spec.get("openapi", "")).startswith("3."):
        raise ValueError("Expected an OpenAPI 3 document")
    components = spec.get("components", {})
    if not isinstance(components, dict):
        raise ValueError("Expected an OpenAPI components object")
    schemas = components.get("schemas", {})
    if not isinstance(schemas, dict) or not all(isinstance(key, str) for key in schemas):
        raise ValueError("Expected named schemas in components.schemas")
    return sorted(schemas) or ["Item"]


def scaffold(
    openapi_path: Path, name: str, output_dir: Path, *, overwrite: bool = False
) -> list[Path]:
    """Write only the six managed files. Check all destinations before writing any."""
    if not re.fullmatch(r"[a-z][a-z0-9_-]*", name):
        raise ValueError("Service name must match [a-z][a-z0-9_-]*")
    module = name.replace("-", "_")
    if module.startswith("sqlite_") or module == "sqlite":
        raise ValueError("SQLite reserves table names beginning with sqlite_")
    if keyword.iskeyword(module):
        module += "_"
    root = output_dir.resolve()
    package = root / "src" / "veritwin" / "twins" / module
    test = root / "tests" / "conformance" / f"test_{module}_twin.py"
    targets = {
        package / file: file
        for file in ("__init__.py", "models.py", "seeds.py", "twin.py", "schema.sql")
    }
    targets[test] = "test_twin.py"
    for path in targets:
        if path.is_symlink() or not path.resolve().is_relative_to(root):
            raise ValueError(f"Unsafe output path: {path}")
        if path.exists() and (not overwrite or not path.is_file()):
            raise FileExistsError(f"{path} already exists. Use --overwrite to replace files.")
    values = {
        "name": name,
        "module": module,
        "table": module + "_resources",
        "class_name": "".join(part.capitalize() for part in module.split("_")) + "Twin",
        "resources": "\n".join(f"    {json.dumps(key)}," for key in _resources(openapi_path)),
    }
    rendered = {
        path: Template((_TEMPLATES / (file + ".tmpl")).read_text(encoding="utf-8")).substitute(
            values
        )
        for path, file in targets.items()
    }
    for path, content in rendered.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("w" if overwrite else "x", encoding="utf-8") as stream:
            stream.write(content)
    return list(rendered)
