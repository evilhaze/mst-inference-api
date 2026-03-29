# =============================================================================
# MST Inference API — Multi-stage Dockerfile
# =============================================================================
# Stage 1: builder  — устанавливаем зависимости в изолированной среде
# Stage 2: runtime  — минимальный образ без build-инструментов
#
# Принципы:
#   - Non-root user (security)
#   - .dockerignore исключает tests/, .git/, секреты
#   - Deps кешируются отдельным слоем (быстрый ребилд)
#   - PYTHONDONTWRITEBYTECODE / PYTHONUNBUFFERED — стандарт для контейнеров
# =============================================================================

# ── Stage 1: Builder ──────────────────────────────────────────────────────────
FROM python:3.11-slim AS builder

WORKDIR /build

# Системные зависимости для компиляции (только в builder)
RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc \
    libpq-dev \
    && rm -rf /var/lib/apt/lists/*

# Копируем только requirements — слой кешируется пока файл не изменится
COPY requirements.txt .
RUN pip install --upgrade pip \
    && pip install --no-cache-dir --prefix=/install -r requirements.txt


# ── Stage 2: Runtime ──────────────────────────────────────────────────────────
FROM python:3.11-slim AS runtime

# Метаданные образа
LABEL org.opencontainers.image.title="mst-inference-api"
LABEL org.opencontainers.image.description="Real-time CTR prediction service"
LABEL org.opencontainers.image.version="1.0.0"

# Переменные окружения
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app \
    PORT=8000 \
    WORKERS=4 \
    LOG_LEVEL=info

WORKDIR /app

# Системные зависимости только для runtime (без gcc)
RUN apt-get update && apt-get install -y --no-install-recommends \
    libpq5 \
    curl \
    && rm -rf /var/lib/apt/lists/*

# Копируем установленные пакеты из builder
COPY --from=builder /install /usr/local

# Создаём non-root пользователя (security best practice)
RUN groupadd --gid 1001 appgroup \
    && useradd --uid 1001 --gid appgroup --no-create-home appuser

# Копируем исходники
COPY src/ ./src/

# Права доступа
RUN chown -R appuser:appgroup /app

USER appuser

# Health check для Docker / docker-compose
# Kubernetes использует собственные liveness/readiness probes
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD curl -f http://localhost:${PORT}/health || exit 1

EXPOSE ${PORT}

# Запуск через Gunicorn + Uvicorn workers
# --forwarded-allow-ips для работы за proxy/ingress
CMD ["sh", "-c", \
     "gunicorn src.main:app \
      --worker-class uvicorn.workers.UvicornWorker \
      --workers ${WORKERS} \
      --bind 0.0.0.0:${PORT} \
      --timeout 30 \
      --access-logfile - \
      --error-logfile - \
      --log-level ${LOG_LEVEL} \
      --forwarded-allow-ips '*'"]
