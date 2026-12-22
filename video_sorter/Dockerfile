# Stellar Sorter — container image for NAS deployment.
#
# The app itself needs nothing but the Python standard library; ffmpeg is
# installed only so ffprobe can read duration, resolution and codec.
FROM python:3.12-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY . /app/video_sorter/

# Media is mounted read-write (the whole point is moving files); /config holds
# the credentials file, the probe cache and the undo journals, so they survive
# the container being recreated. World-writable here only so the image works
# under whatever UID it is started with; a bind mount replaces it anyway.
RUN mkdir -p /media /config && chmod 0777 /config
VOLUME ["/media", "/config"]

# All three XDG paths matter: credentials, the probe cache and — most
# importantly — the undo journals must land on the mounted volume, not in a
# container layer that disappears the next time the image is rebuilt.
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    HOME=/config \
    XDG_CONFIG_HOME=/config \
    XDG_CACHE_HOME=/config/cache \
    XDG_DATA_HOME=/config/data

# Never root. No user is created in the image on purpose: docker-compose's
# `user:` picks the UID/GID that owns your share at run time, and baking one
# in fails outright when the GID already exists — as 100 ("users"), the usual
# group on a NAS, does in Debian.
USER 1000:1000
EXPOSE 8770

# A TCP check rather than an HTTP one, so it holds with or without TLS.
HEALTHCHECK --interval=30s --timeout=5s --start-period=5s --retries=3 \
    CMD ["python3", "-c", "import socket; socket.create_connection(('127.0.0.1', 8770), 4).close()"]

ENTRYPOINT ["python3", "-m", "video_sorter"]
CMD ["serve", "/media", "--host", "0.0.0.0", "--port", "8770", "--no-browser", \
     "--cache-file", "/config/probe-cache.json"]
