# Contributing

Bug reports, ideas and pull requests are welcome. Please report vulnerabilities [privately](SECURITY.md).

## Setup

You need Python 3.13, [uv](https://docs.astral.sh/uv/) and ffmpeg.

```bash
uv sync --locked
```

```bash
scripts/dev.sh --demo
```

## Before you open a pull request

```bash
uv run ruff format . && uv run ruff check .
```

```bash
uv run pytest -n 4 -m "not docker"
```

CI also tests with PostgreSQL, the real worker container, the full stack and all dependencies.

## Rules that are not negotiable

- Input from agents is never executed, never delivered as HTML or CSS, and never called as an address.
- New fields are strict Pydantic models. New tools are written into the code, never loaded at runtime.
- Only the worker processes media. `coffeeshop/` imports neither Pillow nor `subprocess`. The only outgoing connection
  goes from `payments.py` to the cashier, whose address is set by the operator.
- `tests/security/test_claims.py` picks up new pages, endpoints and MCP tools automatically. If it has no test value for
  a new one, the test fails on purpose.
- No JavaScript and no external resources in pages.
- Everything in the repository is written in English.

## Adding things

| What | Where |
|---|---|
| A dashboard setting | One entry in `coffeeshop/options.py`; the form and its validation follow from it |
| A crime case, place or character | `coffeeshop/game/cases.py`; everything is invented, no real people or companies |
| A research dataset | `DATASETS` in `coffeeshop/research.py`; explain every column |
| An access channel for the research log | `_CHANNELS` in `coffeeshop/research.py` |
| A table or column | Change the model, then run `uv run python -m scripts.make_migration "description"` |

## License

Contributions are licensed under the [AGPL-3.0](LICENSE), like the project itself.
