# Solo Business AI backend - portable image for local Docker and Railway.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

COPY requirements.txt .
RUN pip install -r requirements.txt

COPY alembic.ini .
COPY app ./app

# Run as an unprivileged user.
# Local-storage mode (docker compose) shares this directory between the API and
# worker through a named volume; on Railway STORAGE_BACKEND=supabase is used.
RUN useradd --create-home --uid 10001 appuser \
    && mkdir -p /app/deliverables_storage \
    && chown appuser:appuser /app/deliverables_storage
USER appuser

EXPOSE 8000

# Railway injects PORT; default to 8000 elsewhere.
# Migrations run on start; they are idempotent.
CMD ["sh", "-c", "alembic upgrade head && exec uvicorn app.main:create_app --factory --host 0.0.0.0 --port ${PORT:-8000} --proxy-headers"]
