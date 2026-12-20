# syntax=docker/dockerfile:1
# Two stages: dependencies are built into a virtualenv, then copied into a clean runtime image that has no
# compilers or package caches. Runs as an unprivileged user and works on a read-only root filesystem.
ARG PYTHON_IMAGE=python:3.12.8-slim-bookworm

FROM ${PYTHON_IMAGE} AS build
ENV PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
RUN python -m venv /venv
WORKDIR /src
COPY pyproject.toml README.md ./
COPY intellitech ./intellitech
RUN /venv/bin/pip install --upgrade pip setuptools \
 && /venv/bin/pip install ".[google,postgres,aws]" \
 && /venv/bin/python -m pip uninstall -y setuptools pip   # installers are not needed at runtime

FROM ${PYTHON_IMAGE}
ARG APP_VERSION=dev
LABEL org.opencontainers.image.title="intellitech" \
      org.opencontainers.image.source="https://github.com/Aimam17/Intellitech-solutions" \
      org.opencontainers.image.version="${APP_VERSION}"
ENV PATH=/venv/bin:$PATH PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 \
    INTELLITECH_APP_VERSION=${APP_VERSION} \
    INTELLITECH_HEARTBEAT_FILE=/tmp/intellitech-worker.heartbeat
# No package installers at runtime: the base image's pip (and the venv's, removed above) only add attack
# surface and scanner findings (pip vendors an old setuptools).
RUN python -m pip uninstall -y pip setuptools wheel
RUN apt-get update && apt-get upgrade -y && rm -rf /var/lib/apt/lists/* \
 && useradd --create-home --uid 10001 --shell /usr/sbin/nologin app \
 && mkdir -p /data && chown app:app /data
COPY --from=build /venv /venv
WORKDIR /home/app
COPY scripts ./scripts
USER 10001:10001
EXPOSE 8000
# The API's health check; worker and scheduler override it in docker-compose.yml.
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=4).status == 200 else 1)"
# The API is reachable only from oauth2-proxy on the internal compose network, so forwarded headers are
# trusted from that network. Identity itself is checked separately (X-Proxy-Secret, intellitech/auth.py).
CMD ["uvicorn", "intellitech.api:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers", \
     "--forwarded-allow-ips", "*", "--no-server-header", "--timeout-graceful-shutdown", "20"]
