# syntax=docker/dockerfile:1
# check=skip=SecretsUsedInArgOrEnv
# (parser directives must come first; that check flags ENV EYS_TOKEN_PATH,
# which is a path, not a secret)
# export-youtube-subscriptions on a built-in schedule (supercronic). See README "Docker".
#   docker build -t export-youtube-subscriptions:local .
# Builds for amd64 and arm64 (docker buildx build --platform linux/amd64,linux/arm64 .).

# ---- supercronic: pinned release, verified by SHA-256 before it is used ----
FROM python:3.12-slim AS supercronic
# Set by BuildKit for the platform being built; empty with the legacy builder,
# where dpkg's architecture (same names: amd64, arm64) is used instead.
ARG TARGETARCH
ARG SUPERCRONIC_VERSION=v0.2.51
# sha256sum of the release assets supercronic-linux-<arch>. The release notes
# publish SHA-1 (amd64 1692066e350a88ff4d7d6474fe3c7a6c41ec5e89, arm64
# 9d4c2000493215a1898502b2fc2dada3e8ea8c7a); these SHA-256 values were taken
# from the same downloads after their SHA-1 matched. Update all three together.
ARG SUPERCRONIC_SHA256_AMD64=cc232108374e8e2b537045f2d5eaa1229f619db314c3ba6a14d38b35dc0aa123
ARG SUPERCRONIC_SHA256_ARM64=4ae22576a78223d8ccdf5f3b3660a5cbb5288416bf0ca96afc4a36d195932b94
RUN set -eu; \
    arch="${TARGETARCH:-$(dpkg --print-architecture)}"; \
    case "$arch" in \
      amd64) sha256="$SUPERCRONIC_SHA256_AMD64" ;; \
      arm64) sha256="$SUPERCRONIC_SHA256_ARM64" ;; \
      *) echo "unsupported architecture '$arch' (supported: amd64, arm64)" >&2; exit 1 ;; \
    esac; \
    url="https://github.com/aptible/supercronic/releases/download/${SUPERCRONIC_VERSION}/supercronic-linux-${arch}"; \
    python -c 'import sys, urllib.request; urllib.request.urlretrieve(sys.argv[1], sys.argv[2])' "$url" /tmp/supercronic; \
    echo "${sha256}  /tmp/supercronic" | sha256sum -c -; \
    chmod 0755 /tmp/supercronic

# ---- runtime ----
FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1
# tzdata is already in python:*-slim (/usr/share/zoneinfo), so TZ works as is.
# Directories first: COPY --chmod would give a directory it creates the
# file mode too (0644, not traversable).
RUN mkdir -m 0755 -p /app/docker
COPY --chmod=0644 requirements.txt /app/requirements.txt
# google-api-python-client bundles discovery documents for ~600 Google APIs
# (~110 MB); the tool builds only youtube v3 (static discovery, no network),
# so the rest is deleted in the same layer. The import check fails the build
# if a new client version moves or renames the file.
RUN pip install --root-user-action=ignore -r /app/requirements.txt \
 && documents="$(python -c 'import googleapiclient, os; print(os.path.join(os.path.dirname(googleapiclient.__file__), "discovery_cache", "documents"))')" \
 && find "$documents" -type f ! -name 'youtube.v3.json' -delete \
 && python -c 'from googleapiclient.discovery import build; build("youtube", "v3", developerKey="offline-check", static_discovery=True)'
# Non-root user. UID/GID 1000 matches the first user on most Linux hosts, so
# files in a bind-mounted /data are yours; change it with `docker run --user`
# (README: file ownership).
RUN groupadd --gid 1000 eys \
 && useradd --uid 1000 --gid 1000 --create-home --shell /usr/sbin/nologin eys \
 && mkdir -p /data /config \
 && chown eys:eys /data /config
COPY --from=supercronic /tmp/supercronic /usr/local/bin/supercronic
# The app stays root-owned and read-only for the user that runs it.
COPY --chmod=0644 export-youtube-subscriptions export_youtube_subscriptions.py /app/
COPY --chmod=0755 docker/entrypoint.sh /app/docker/entrypoint.sh
# Read by the tool. EYS_CLIENT_SECRETS stays unset: the entrypoint runs in
# /config, where the client file search starts.
ENV EYS_OUTPUT_DIR=/data \
    EYS_TOKEN_PATH=/config/token.json
VOLUME ["/data", "/config"]
WORKDIR /config
USER 1000:1000
# auth mode only (EYS_AUTH_PORT); cron and run modes listen on nothing.
EXPOSE 8765
ENTRYPOINT ["/app/docker/entrypoint.sh"]
CMD ["cron"]
