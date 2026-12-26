# Contributing to GlassReef

Thanks for your interest in contributing to **GlassReef**!

## Development Workflow

1. Fork `glassreef/control-plane` and create a feature branch from `main`.
2. Make focused, well-tested changes.
3. Run the strict lint and test suite before opening a PR:

```bash
uv sync --frozen --no-install-project
uv run --no-sync pyflakes *.py routers/*.py tests/*.py
PYTHONPATH=. uv run --no-sync pytest -v
```

Or run inside Docker without installing host Python dependencies:

```bash
docker build -t glassreef-control-plane:dev .
docker run --rm -v "$PWD:/work" -w /work glassreef-control-plane:dev sh -c '
  pip install -q pytest pytest-asyncio pyflakes &&
  python3 -m pyflakes *.py routers/*.py tests/*.py &&
  python3 -m pytest -v tests/
'
```

## Guidelines
- All contributions are licensed under the **Apache License 2.0**.
- Never commit secrets, personal hostnames, `.env` files, or API keys.
- Preserve tenant isolation: every new tenant-scoped Postgres table must be added to the `FORCE ROW LEVEL SECURITY` list in `db.py` and documented in `docs/ARCHITECTURE.md`.
