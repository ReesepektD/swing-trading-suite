# Stellar Sorter — container image for NAS deployment.
#
# The app itself needs nothing but the Python standard library; ffmpeg is
# installed only so ffprobe can read duration, resolution and codec. Dropping
# it gives a ~60MB image that still sorts by name, size and date.
FROM python:3.12-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*

# Run as a non-root user. On a NAS, override PUID/PGID at build or use
# docker-compose's `user:` so files keep the ownership your shares expect —
# a sorted library owned by the wrong user is a share you can no longer write.
ARG PUID=1000
ARG PGID=1000
RUN groupadd -g "${PGID}" sorter \
    && useradd -u "${PUID}" -g "${PGID}" -m -s /usr/sbin/nologin sorter

WORKDIR /app
COPY --chown=sorter:sorter . /app/video_sorter/

# Media is mounted read-write (the whole point is moving files); /config holds
# the credentials file, the probe cache and the undo journals, so they survive
# the container being recreated.
VOLUME ["/media", "/config"]

# All three matter: credentials, the probe cache and — most importantly —
# the undo journals must land on the mounted volume, not in a container layer
# that disappears the next time the image is rebuilt.
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    HOME=/config \
    XDG_CONFIG_HOME=/config \
    XDG_CACHE_HOME=/config/cache \
    XDG_DATA_HOME=/config/data

USER sorter
EXPOSE 8770

HEALTHCHECK --interval=30s --timeout=5s --start-period=5s --retries=3 \
    CMD python3 -c "import urllib.request,sys; \
        sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8770/', timeout=4).status==200 else 1)"

ENTRYPOINT ["python3", "-m", "video_sorter"]
CMD ["serve", "/media", "--host", "0.0.0.0", "--port", "8770", "--no-browser", \
     "--cache-file", "/config/probe-cache.json"]
