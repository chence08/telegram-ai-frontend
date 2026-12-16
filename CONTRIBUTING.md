# Contributing

Keep changes focused on the frontend. A useful first contribution is a small fixture demonstrating a real variation in the API contract.

## Development

```bash
python3.12 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt ruff
scripts/check
.venv/bin/ruff check frontend tests
.venv/bin/ruff format --check frontend tests
```

Tests use temporary homes, mocked transports and synthetic messages. Use `PYTHONPATH=frontend .venv/bin/python -m unittest discover -s tests -p test_connectors.py` to run just the connector tests. See [operations](docs/operations.md) for the optional manual smoke test.

## Extending a connector

1. Check whether an exact ID mapping or checkpoint override works first.
2. For chat, place request differences in `frontend/profiles.py`. Test the public ID, an alias and the serialized body. Keep model-specific flags out of the generic profile.
3. For media, make the graph a pure function of the card. Test the model loader path, seed, output node and optional branches. Add a card only when a workflow needs different controls.
4. Document prerequisites and unsupported variants in [connectors](docs/connectors.md). Describe what was verified with fixtures and what was verified on hardware.

## Review checklist

- Does an offline server leave the frontend responsive? Can a stale button target the wrong endpoint?
- Are updates confined to the paired user or single authorized group? Do member actions stay isolated? Are captions and errors safely escaped and bounded?
- Do tests cover cancellation, errors and queue ownership as well as successful responses?
- Does the change keep credentials, logs, sessions, model weights and machine-specific identifiers out of Git?

Include the motivation, affected connector, test commands and known limits in a pull request. Avoid unrelated reformatting.
