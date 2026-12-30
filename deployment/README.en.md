# Deployment examples

[Français](README.md) · **English** · [Project](../README.en.md) · [Installation](../docs/INSTALLATION.en.md)

Commands are run from the project root. These files are examples: they do not change an instance already installed.

## Standard Docker

`docker-compose.yml` and the `Dockerfile` are at the project root:

```bash
docker compose up -d --build
```

The server listens on port 8787. Its data lives in `data/` and `exports/`, mounted as volumes. The container starts as root, gives these two folders to user `10001:10001` (`GSH_RUN_AS`), then leaves root before starting the server.

## ARM64 / modest machines profile

```bash
docker compose -f docker-compose.yml -f deployment/compose.arm64.yml config --quiet
docker compose -f docker-compose.yml -f deployment/compose.arm64.yml up -d --build
```

The first Compose file stays the root one, so that build and volume paths keep their base. This profile lowers the default budgets (workers, image cache); it does not replace your settings.

## Native Python launch

After preparing the Python environment (`pip install -r requirements.txt`) and the tools needed (Chromium and its driver, aria2):

```bash
bash deployment/run.sh
```

The launcher goes to the project root before starting `bootstrap.py`, even when called from another folder. `GSH_ROOT` chooses another state folder; do not point a test at production data.

## systemd example

[gamesourcehub.service.example](systemd/gamesourcehub.service.example) assumes `/opt/gamesourcehub`, a dedicated service user and a Python environment in `.venv`. Adapt these values before use. The service starts the same bootstrap through the launcher; it is not installed automatically.
