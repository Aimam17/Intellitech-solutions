FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg fonts-dejavu-core \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
RUN useradd --create-home --uid 10001 app
COPY pyproject.toml README.md ./
COPY clipflow ./clipflow
COPY scripts ./scripts
RUN pip install --no-cache-dir ".[google,postgres,s3,vision]"
USER app
EXPOSE 8000
CMD ["uvicorn", "clipflow.api:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers"]
