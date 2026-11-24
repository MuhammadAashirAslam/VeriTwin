## Summary

<!-- Describe what this pull request changes and why. -->

## Related Issue

<!-- Link any related issue, e.g. Closes #123 -->

## Type of Change

- [ ] Bug fix
- [ ] New feature / core improvement
- [ ] New SaaS twin plugin (`src/veritwin/twins/<service>/`)
- [ ] Documentation / CI / tooling

## Verification Checklist

- [ ] `uv run ruff check .` passes
- [ ] `uv run ruff format --check .` passes
- [ ] `uv run pyright` passes with zero errors
- [ ] `uv run pytest -v` passes with new or updated tests
- [ ] Twin plugins remain strictly isolated (no cross-twin imports)
- [ ] No `TODO`, `FIXME`, or placeholder stubs introduced
