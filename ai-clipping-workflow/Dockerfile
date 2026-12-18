# Control plane image: API, Celery worker/beat, migrations, ops commands. CPU rendering included.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
RUN apt-get update && apt-get install -y --no-install-recommends \
        ffmpeg fonts-dejavu-core postgresql-client curl ca-certificates libegl1 libgles2 libgl1 \
    && rm -rf /var/lib/apt/lists/*
# MediaPipe BlazeFace short-range model for subject tracking
RUN mkdir -p /opt/models && curl -fsSL -o /opt/models/blaze_face_short_range.tflite \
    https://storage.googleapis.com/mediapipe-models/face_detector/blaze_face_short_range/float16/latest/blaze_face_short_range.tflite
WORKDIR /app
RUN useradd --create-home --uid 10001 app
COPY pyproject.toml README.md alembic.ini ./
COPY clipflow ./clipflow
COPY scripts ./scripts
RUN pip install --no-cache-dir ".[google,postgres,s3,vision]"
USER app
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --retries=3 CMD curl -fsS http://localhost:8000/health || exit 1
CMD ["uvicorn", "clipflow.api:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers", "--forwarded-allow-ips", "*"]
