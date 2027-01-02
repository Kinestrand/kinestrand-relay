# syntax=docker/dockerfile:1

# Bookworm's slim Python image. No extra packages: Relay uses the standard library.
FROM python:3.11-slim-bookworm@sha256:ef56ae98435cc40d8a27020b0b32a9941515acd5840f0fba34858bb34dd362d1

LABEL org.opencontainers.image.title="Kinestrand Relay"

RUN groupadd --gid 1001 relay \
    && useradd --uid 1001 --gid 1001 --home-dir /app --no-create-home --shell /usr/sbin/nologin relay \
    && command -v setpriv >/dev/null

WORKDIR /app

COPY --link --chown=1001:1001 server.py index.html mcp_server.py chat_hook.py relay_import.py relay_memory.py relay_maintenance.py relay_jobs.py relay_vault.py relay_skills.py ./
COPY --link --chown=1001:1001 assets ./assets
COPY --link --chown=1001:1001 cloud ./cloud
COPY --link --chown=1001:1001 tools ./tools
COPY --link deploy/fly/entrypoint.sh /entrypoint.sh

# The entrypoint starts as root so it can hand the data volume to the relay
# user, then it drops privileges before server.py runs.
# Git on Windows saves the script with Windows line endings, which stop it from starting.
RUN sed -i 's/\r$//' /entrypoint.sh && chmod 755 /entrypoint.sh

ENV PYTHONUNBUFFERED=1 \
    KINESTRAND_RELAY_BIND=0.0.0.0 \
    KINESTRAND_RELAY_PORT=8080 \
    KINESTRAND_RELAY_DATA_DIR=/data

EXPOSE 8080

ENTRYPOINT ["/entrypoint.sh"]
