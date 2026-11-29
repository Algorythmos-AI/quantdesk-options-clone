# syntax=docker/dockerfile:1
# Batch and session image of the options clone. It has no listening port and holds no key. quantdesk-core comes from a
# named build context (`--build-context core=<checkout at core.pin>`); the rest is hash-locked.
FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016 AS build
ENV PIP_DISABLE_PIP_VERSION_CHECK=1 PIP_NO_CACHE_DIR=1
WORKDIR /build
COPY requirements.txt ./
COPY --from=core requirements-build.txt /core-build/requirements-build.txt
COPY --from=core pyproject.toml README.md LICENSE /core-src/
COPY --from=core src /core-src/src
COPY --from=core contracts /core-src/contracts
# Hash-locked: pip refuses anything not in requirements.txt. Build tools stay in this stage.
RUN python -m venv /opt/venv \
 && /opt/venv/bin/pip install --require-hashes --no-compile -r requirements.txt \
 && /opt/venv/bin/pip install --require-hashes -r /core-build/requirements-build.txt \
 && /opt/venv/bin/pip install --no-deps --no-build-isolation --no-compile /core-src \
 && /opt/venv/bin/pip uninstall -y hatchling pathspec pluggy trove-classifiers packaging editables || true \
 && find /opt/venv -type d -name tests -prune -exec rm -r {} +

FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016
# Security updates for the final image (Trivy gate: libzstd1 CVE-2026-124851).
RUN apt-get update && apt-get -y --no-install-recommends upgrade && rm -rf /var/lib/apt/lists/*
# uid 10031 is the options clone's in quantdesk-infra's table
RUN useradd --system --uid 10031 --no-create-home --shell /usr/sbin/nologin qd
COPY --from=build /opt/venv /opt/venv
WORKDIR /app
COPY src ./src
COPY config ./config
ENV PATH=/opt/venv/bin:$PATH PYTHONPATH=/app/src PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 TZ=UTC
USER 10031
HEALTHCHECK --interval=60s --timeout=10s --retries=3 CMD ["python", "-I", "-m", "quantdesk_core"]
ENTRYPOINT ["python", "-m", "quantdesk_options_clone", "--config-dir", "/app/config", "--data", "/data"]
CMD ["--help"]
