# Contributing

Thanks for helping! Bug reports, ideas and pull requests are all welcome.

## Run the tests

You don't need Docker, a GPU or an Immich server for the tests:

```bash
python -m venv .venv
. .venv/bin/activate            # Windows: .venv\Scripts\Activate.ps1
pip install -r requirements-test.txt
python -m pytest -q
```

`tests/test_contract.py` downloads Immich's official OpenAPI spec and checks every
request the client makes against it. Set `IMMICH_SPEC_VERSION=v2.5.6` (or another tag) to
check a different Immich release. The video tests need `ffmpeg` on your PATH; they're
skipped without it.

## Run the app from source

```bash
docker compose -f docker-compose.yml -f docker-compose.build.yml up -d --build
```

## Guidelines

- Every Immich call goes through `app/immich.py` (declare the endpoint in `ENDPOINTS` with
  its permission; the contract test will tell you if it doesn't match the spec).
- Anything that changes Immich must be recorded in the audit log (`app/audit.py`) so it can
  be undone, and must never delete photos or videos.
- Schema changes go in a new numbered step in `app/migrations.py`; never edit old steps.
- Keep the UI dependency-free (plain HTML/CSS/JS).
