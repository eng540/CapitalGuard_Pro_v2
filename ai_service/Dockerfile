# ai_service/Dockerfile
FROM python:3.11.9-slim-bookworm

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1

# تثبيت التبعيات الأساسية فقط
RUN apt-get update && apt-get install -y --no-install-recommends \
    curl ca-certificates \
 && rm -rf /var/lib/apt/lists/*

RUN useradd -m -u 10002 aiservice
WORKDIR /app

# نسخ التبعيات وتثبيتها
COPY requirements.txt /app/requirements.txt
RUN python -m pip install --upgrade pip \
 && pip install --no-cache-dir -r /app/requirements.txt

# نسخ كود الخدمة
COPY . /app

ENV PYTHONPATH=/app
RUN chown -R aiservice:aiservice /app
USER aiservice

EXPOSE 8001
HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
  CMD curl -fsS http://127.0.0.1:${PORT:-8001}/health || exit 1

# تشغيل الخادم على المنفذ 8001
# Standalone worker: hosts inject PORT; default stays 8001.
CMD ["sh", "-lc", "exec uvicorn main:app --host 0.0.0.0 --port ${PORT:-8001}"]