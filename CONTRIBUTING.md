# Contributing

Use Python 3.12 or 3.13. From the repository root, run:

```sh
uv sync
uv run ruff check .
uv run ruff format --check .
uv run mypy
uv run pytest
```

For VS Code extension changes, run `npm ci`, `npm run build`, and
`npm run check` from `extension/`.

Include a small reproducer for recorder or replay bugs. Share generated traces
only if their recorded locals and object data are safe to disclose.
