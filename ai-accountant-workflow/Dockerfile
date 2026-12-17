FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app

RUN useradd --create-home --uid 10001 app
COPY pyproject.toml README.md ./
COPY intellitech ./intellitech
COPY scripts ./scripts
RUN pip install --no-cache-dir ".[google,postgres,aws]"

USER app
EXPOSE 8000
CMD ["uvicorn", "intellitech.api:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers"]
