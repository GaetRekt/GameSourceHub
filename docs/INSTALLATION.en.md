# Installing and setting up GameSourceHub

[Français](INSTALLATION.md) · **English** · [Contents](README.en.md) · [Project](../README.en.md)

## Requirements and installation

Docker and its Compose plugin, a persistent folder for the project, room for data/media/exports and network access to the sources used. The Dockerfile provides Python 3.12, Chromium and its driver, aria2 and Git. The catalogue's size, the media and the running jobs drive the real needs; measure the instance rather than reuse a universal figure.

1. Download the source ZIP of a published release and its SHA256 file, from the same tag.
2. Check the archive with `sha256sum -c SOURCE_NAME.zip.sha256`, then extract it into a dedicated folder.
3. Create a private `.env` with the options you want, `GSH_AUTH_TOKEN` in particular. Do not commit it or attach it to public diagnostics.
4. Run `docker compose build`, then `docker compose up -d` and `docker compose ps` in this folder.
5. Open http://localhost:8787 and check `/healthz`. The commands assume a new installation; keep the existing settings during an update.

The provided Compose publishes `8787:8787`: authentication matters if the network can reach this port. For a local-only installation, change this mapping to `127.0.0.1:8787:8787` in your configuration before starting. Do not apply this change implicitly to an existing instance.

## Useful settings

| Variable | Use |
| --- | --- |
| GSH_AUTH_TOKEN | Interface password / API token; in the browser, any user name |
| GSH_TRUSTED_ORIGINS | Allowed origins behind a reverse proxy |
| GSH_DISCOVERY_PUBLIC_URL | HTTPS origin announced to clients for Discovery |
| GSH_PUBLIC_DISCOVERY | Anonymous read access to the Discovery routes meant for it |
| GSH_PUBLIC_MEDIA | Anonymous read access to media; independent from Discovery |
| GSH_PUBLIC_DOWNLOADS | Public access to the downloads the API offers |
| GSH_PUBLIC_RESOLVER | Public access to the resolution features the API offers |
| GSH_RESOLVER_PUBLIC_URL | HTTPS origin announced for the remote resolver |
| GSH_MEDIA_PUBLIC_URL | Origin announced for media |
| GSH_MEDIA_CACHE_MAX_GIB | Image cache quota |
| GSH_SELF_UPDATE_ENABLED | Explicit opt-in for updates from the interface |
| GSH_ROOT | State folder for an isolated Python run |

Public openings are off by default and never open administration. Every variable, including those that fit the server to a small machine, is described in [Environment](ENVIRONMENT.en.md). Read also the comments of the [Compose file](../docker-compose.yml). Source session settings are saved in the private interface, never in this repository.

## Reverse proxy and clients

Forward the needed routes `/api/discovery/`, `/api/rom-discovery/`, `/api/store-downloads/`, `/api/rom-store-downloads/`, `/api/media/` and the resolver routes used, according to the announced capabilities. Keep authentication and cache headers. Check from the client the URLs actually announced; an HTTP 200 HTML page from a sign-in portal is not a Discovery JSON response.

## Data and updates

`data/` holds SQLite, derived indexes, manifests, metadata and caches; `exports/` holds the publishable outputs. Do not replace them with a source archive. Keep `.env`, Compose, sessions, data and mounts. Building the image does not replace checking the migrations and the compatibility with the old code.

For an existing instance: note the version and state, check the new archive, read the changelog and the migrations, wait for jobs to finish and prepare the way back to the previous code/image. A simple compatible code change can follow a procedure without a full copy of the data; a risky migration needs suitable protection. Do not run `docker compose down -v` to update.

### Container user

The server runs as the `gsh` user (10001:10001), no longer as root. The container starts as root just long enough to give `data/` and `exports/` to this user, then leaves root: an existing installation is taken over at the first start, with nothing to do. On the host, these files then belong to id 10001.

- Another user: `GSH_RUN_AS=1000:1000` in `.env` (for example the one owning the folder on the host). To stay root: `GSH_RUN_AS=0:0`.
- Writing to `data/` from the host or through `docker exec`: do it as the same user (`docker exec -u 10001:10001 …`). A file created as root is taken over at the next start.
- If the ownership change is refused (read-only volume, network share), the server stays root and says so in its log.
- Going back to an older image stays possible: root reads and writes these files.

The provided Compose also limits the container log to 3 files of 20 MB, and accepts a memory ceiling (`GSH_MEMORY_LIMIT`, `GSH_MEMORY_SWAP_LIMIT`). An installation that keeps its own Compose file must copy these lines to benefit from them.

Operating procedures for a personal installation are separate from the application repository. [Operations and troubleshooting](EXPLOITATION.en.md).

## Other ways to launch

The [deployment examples guide](../deployment/README.en.md) gathers the ARM64 Compose profile, the Python launcher and the systemd example.
