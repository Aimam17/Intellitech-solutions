# syntax=docker/dockerfile:1
# Two stages: dependencies are built into a virtualenv, then copied into a clean runtime image with no compilers,
# package caches or installers. Runs as an unprivileged user and works on a read-only root filesystem.
# The same image runs the API, the management API, the worker and the scheduler.
ARG PYTHON_IMAGE=python:3.12.8-slim-bookworm

FROM ${PYTHON_IMAGE} AS build
ENV PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
RUN python -m venv /venv
WORKDIR /src
COPY pyproject.toml README.md ./
COPY mktflow ./mktflow
RUN /venv/bin/pip install --upgrade pip setuptools \
 && /venv/bin/pip install ".[claude,postgres,aws,observability]" \
 && /venv/bin/python -m pip uninstall -y setuptools pip

FROM ${PYTHON_IMAGE}
ARG APP_VERSION=dev
LABEL org.opencontainers.image.title="mktflow" \
      org.opencontainers.image.source="https://github.com/Aimam17/Intellitech-solutions" \
      org.opencontainers.image.version="${APP_VERSION}"
ENV PATH=/venv/bin:$PATH PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 \
    MKTFLOW_APP_VERSION=${APP_VERSION} \
    MKTFLOW_APPS_DIR=/app/apps \
    MKTFLOW_BUSINESS_CONFIGS_DIR=/app/business-configs \
    MKTFLOW_HEARTBEAT_FILE=/tmp/mktflow-worker.heartbeat
RUN python -m pip uninstall -y pip setuptools wheel
# libgl1/libglib2.0-0 are not needed: opencv-python-headless has no GUI dependencies.
RUN apt-get update && apt-get upgrade -y && rm -rf /var/lib/apt/lists/* \
 && useradd --create-home --uid 10001 --shell /usr/sbin/nologin app \
 && mkdir -p /data && chown app:app /data
COPY --from=build /venv /venv
COPY apps /app/apps
COPY business-configs /app/business-configs
WORKDIR /home/app
USER 10001:10001
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=4).status == 200 else 1)"
# Behind the ALB, which sets X-Forwarded-For/Proto; identity is verified separately (signed x-amzn-oidc-data).
CMD ["uvicorn", "mktflow.api:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers", \
     "--forwarded-allow-ips", "*", "--no-server-header", "--timeout-graceful-shutdown", "20"]
