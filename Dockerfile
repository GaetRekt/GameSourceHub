FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONPATH=/app

WORKDIR /app

COPY requirements.txt /app/requirements.txt
RUN apt-get update \
    && apt-get install -y --no-install-recommends aria2 chromium chromium-driver git \
    && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir -r /app/requirements.txt

# 0.1.395: the server no longer runs as root. The container still starts as root so that
# bootstrap.py can give data/ and exports/ (root-owned by earlier versions) to this user,
# then it switches before launching the server. GSH_RUN_AS=0:0 keeps the old behaviour;
# another uid:gid matches a host user. Created after the dependency layer to keep its cache.
RUN groupadd --gid 10001 gsh \
    && useradd --uid 10001 --gid 10001 --create-home --home-dir /home/gsh --shell /usr/sbin/nologin gsh
ENV GSH_RUN_AS=10001:10001

# Copy the runtime package explicitly. If the source archive was extracted with
# the wrong layout, Docker now fails here instead of producing a restart loop.
# 0.1.407: no source ships in the image; extensions live in data/sources (volume).
COPY app /app/app
COPY bootstrap.py /app/bootstrap.py

RUN mkdir -p /app/data /app/exports \
    && test -f /app/app/__init__.py \
    && test -f /app/app/main.py \
    && python -c "import app; import app.main; print('GameSourceHub', app.main.app.version)"

EXPOSE 8787

# 0.1.382: the system allocator gives freed memory back. With Python's own allocator the
# server kept ~2.5 GiB after a catalogue rebuild, and the next scans ran out of memory
# on the 6 GiB VM (26 November 2026). Measured on production data: 1 243 → 359 MiB kept
# after a rebuild, same peak, rebuild about 19 % slower. Two arenas bound per-thread growth.
ENV PYTHONMALLOC=malloc \
    MALLOC_ARENA_MAX=2

# 0.1.395: 60 s of grace. The first start after an upgrade changes the owner of every
# file of data/ and exports/ before the server listens.
HEALTHCHECK --interval=30s --timeout=5s --start-period=60s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8787/healthz', timeout=3).read()" || exit 1

CMD ["python","/app/bootstrap.py"]
