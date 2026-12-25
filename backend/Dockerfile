# AURORA backend image (API, workers, migrate, db-provision, backup jobs all use this one image).
#
# BUILD CONTEXT = REPOSITORY ROOT (backend/ imports the `aurora` kernel package, which lives in ./aurora and is
# installed here as a regular, non-editable package). Compose: build: {context: ., dockerfile: backend/Dockerfile}.
# The root ignore file keeps the context small and keeps tests, caches and .env files out.
#
# Base image: pinned by digest (same content as python:3.12-slim-bookworm). Override with --build-arg PYTHON_IMAGE=...
# to use another registry or a newer digest.
ARG PYTHON_IMAGE=mirror.gcr.io/library/python:3.12-slim-bookworm@sha256:632b142d1919e68b62ff253ce73cec78dc0ea7ae7809f096f50e36311ac3d0b2
FROM ${PYTHON_IMAGE}

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

# postgresql-client-16 (pg_dump/pg_restore for the backup jobs, psql for db-provision) must match the PG16 servers:
# Debian bookworm only ships 15, and pg_dump 15 refuses to dump a 16 server. It therefore comes from the PGDG repo.
RUN echo 'Acquire::Retries "5";' > /etc/apt/apt.conf.d/80-retries \
    && apt-get update && apt-get install -y --no-install-recommends ca-certificates curl \
    && install -d /usr/share/postgresql-common/pgdg \
    && curl -fsSL --retry 5 --retry-delay 3 --retry-all-errors --connect-timeout 20 https://www.postgresql.org/media/keys/ACCC4CF8.asc -o /usr/share/postgresql-common/pgdg/apt.postgresql.org.asc \
    && echo "deb [signed-by=/usr/share/postgresql-common/pgdg/apt.postgresql.org.asc] https://apt.postgresql.org/pub/repos/apt bookworm-pgdg main" > /etc/apt/sources.list.d/pgdg.list \
    && apt-get update && apt-get install -y --no-install-recommends postgresql-client-16 \
    && apt-get purge -y --auto-remove curl \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
RUN addgroup --system app && adduser --system --ingroup app app

# Dependencies first (layer cache), then the aurora kernel package, then the application code.
COPY backend/requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt
COPY aurora/pyproject.toml aurora/README.md /tmp/aurora-src/
COPY aurora/aurora /tmp/aurora-src/aurora
RUN pip install --no-cache-dir /tmp/aurora-src && rm -rf /tmp/aurora-src
# Agent manifest catalog; it is loaded ONLY when the operator sets AURORA_AGENT_CATALOG=/opt/aurora/agent_catalog.json.
COPY aurora/agent_catalog.json /opt/aurora/agent_catalog.json

COPY backend/ ./
RUN chown -R app:app /app
# Mount point for the audit anchor volume (AUDIT_ANCHOR_DIR); a new named volume inherits this ownership.
RUN mkdir -p /audit-anchors && chown app:app /audit-anchors
USER app

EXPOSE 8000
HEALTHCHECK --interval=20s --timeout=5s --start-period=30s --retries=5 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health/ready', timeout=3).read()"
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
