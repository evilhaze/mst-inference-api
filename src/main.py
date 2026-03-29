"""
MST Inference API — FastAPI entrypoint
======================================
Запуск:
  uvicorn src.main:app --reload --port 8000          # Dev
  gunicorn src.main:app --worker-class uvicorn.workers.UvicornWorker --workers 4

Переменные окружения (см. .env.example):
  REDIS_URL         — redis://localhost:6379/0
  MODEL_PATH        — /app/models/model.onnx
  API_KEY_HEADER    — X-API-Key (для auth)
  ALLOWED_API_KEYS  — comma-separated список ключей
  LOG_LEVEL         — info / debug / warning
"""

import logging
import os
import time
from contextlib import asynccontextmanager
from typing import AsyncGenerator

import redis as redis_lib
from fastapi import Depends, FastAPI, HTTPException, Request, Security
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.security.api_key import APIKeyHeader
from prometheus_client import Counter, Gauge, Histogram
from prometheus_fastapi_instrumentator import Instrumentator

from src.cached_predictor import CachedPredictor
from src.config import Settings
from src.model import load_model
from src.schemas import HealthResponse, PredictRequest, PredictResponse

logger = logging.getLogger(__name__)

# ── Config ────────────────────────────────────────────────────────────────────

settings = Settings()

# ── Globals (инициализируются в lifespan) ────────────────────────────────────

predictor: CachedPredictor | None = None

# ── Prometheus custom metrics ───────────────────────────────────────────────

PREDICT_REQUESTS_TOTAL = Counter(
    "predict_requests_total",
    "Total number of /predict requests",
    labelnames=["cache_hit", "status"],
)

PREDICT_LATENCY_SECONDS = Histogram(
    "predict_latency_seconds",
    "Latency of /predict endpoint in seconds",
    buckets=(0.005, 0.01, 0.025, 0.05, 0.075, 0.1, 0.25, 0.5, 1.0),
)

MODEL_INFO = Gauge(
    "model_info",
    "Model metadata",
    labelnames=["version"],
)

# ── Lifespan (startup / shutdown) ────────────────────────────────────────────

@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator:
    """Инициализация при старте, cleanup при завершении."""
    global predictor

    logger.info("Starting MST Inference API v%s", app.version)

    # Redis connection pool (не одиночное соединение!)
    redis_client = redis_lib.Redis.from_url(
        settings.redis_url,
        decode_responses=True,
        socket_connect_timeout=2,
        socket_timeout=1,
        retry_on_timeout=True,
        health_check_interval=30,
        max_connections=50,
    )

    model = load_model(settings.model_path)
    predictor = CachedPredictor(
        model=model,
        redis_client=redis_client,
        ttl_seconds=settings.cache_ttl_seconds,
        key_prefix="mst:pred",
    )

    MODEL_INFO.labels(version=app.version).set(1)

    logger.info("Model loaded. Redis connected. Ready.")
    yield

    # Shutdown
    redis_client.close()
    logger.info("Shutdown complete.")


# ── App ───────────────────────────────────────────────────────────────────────

app = FastAPI(
    title="MST Inference API",
    description=(
        "Real-time CTR prediction with Redis caching.\n\n"
        "## Quick start\n\n"
        "```bash\n"
        'curl -X POST http://localhost:8000/predict \\\n'
        '  -H "Content-Type: application/json" \\\n'
        '  -H "X-API-Key: YOUR_KEY" \\\n'
        '  -d \'{"campaign_id":"camp_0001","geo_id":"MSK","device_type":"mobile",'
        '"hour_of_day":14,"day_of_week":2,"user_ctr_7d":0.042,"bid_price":1.25}\'\n'
        "```"
    ),
    version="1.0.0",
    docs_url="/docs",
    redoc_url=None,
    lifespan=lifespan,
)

# CORS (ограничен конкретными origins в prod)
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins_list,
    allow_methods=["GET", "POST"],
    allow_headers=["*"],
)

# ── Auth ──────────────────────────────────────────────────────────────────────

api_key_header = APIKeyHeader(name="X-API-Key", auto_error=False)

async def verify_api_key(api_key: str | None = Security(api_key_header)) -> str:
    """Проверка API ключа. Пропускаем если ALLOWED_API_KEYS не задан (dev mode)."""
    if not settings.allowed_api_keys_list:
        return "dev"
    if not api_key or api_key not in settings.allowed_api_keys_list:
        raise HTTPException(status_code=401, detail="Invalid or missing API key")
    return api_key

# ── Middleware: request timing ────────────────────────────────────────────────

@app.middleware("http")
async def add_timing_header(request: Request, call_next):
    start = time.perf_counter()
    response = await call_next(request)
    elapsed_ms = (time.perf_counter() - start) * 1000
    response.headers["X-Process-Time-Ms"] = f"{elapsed_ms:.2f}"
    return response

# ── Routes ────────────────────────────────────────────────────────────────────

@app.post("/predict", response_model=PredictResponse, dependencies=[Depends(verify_api_key)])
async def predict(body: PredictRequest) -> PredictResponse:
    """
    Предсказание CTR для события (клик/показ).

    Принимает JSON с feature-вектором, возвращает ctr_predicted + cache_hit.
    """
    if predictor is None:
        raise HTTPException(status_code=503, detail="Service not initialized")

    try:
        start = time.perf_counter()
        result = predictor.predict(features=body.model_dump())
        latency = time.perf_counter() - start

        PREDICT_LATENCY_SECONDS.observe(latency)
        PREDICT_REQUESTS_TOTAL.labels(
            cache_hit=str(result.get("cache_hit", False)),
            status="success",
        ).inc()

        return PredictResponse(**result)
    except ValueError as exc:
        PREDICT_REQUESTS_TOTAL.labels(cache_hit="False", status="error").inc()
        raise HTTPException(status_code=422, detail=str(exc))
    except Exception as exc:
        PREDICT_REQUESTS_TOTAL.labels(cache_hit="False", status="error").inc()
        logger.error("Prediction failed: %s", exc, exc_info=True)
        raise HTTPException(status_code=500, detail="Inference error")


@app.get("/health", response_model=HealthResponse)
async def health() -> JSONResponse:
    """
    Health check совместимый с Kubernetes liveness + readiness probe.

    - 200 healthy:  модель и Redis работают
    - 200 degraded: Redis недоступен, работаем без кэша
    - 503 unhealthy: модель не отвечает
    """
    if predictor is None:
        return JSONResponse(
            content={"status": "starting", "checks": {}},
            status_code=503,
        )

    health_data = predictor.health()
    status_code = 503 if health_data["status"] == "unhealthy" else 200
    return JSONResponse(content=health_data, status_code=status_code)


@app.get("/metrics/cache")
async def cache_metrics(api_key: str = Depends(verify_api_key)) -> JSONResponse:
    """Детальные метрики кэша (для Prometheus scraping или дашборда)."""
    if predictor is None:
        raise HTTPException(status_code=503, detail="Service not initialized")
    return JSONResponse(content=predictor.metrics.to_dict())


@app.get("/ready")
async def readiness() -> JSONResponse:
    """Kubernetes readiness probe — отдельно от liveness."""
    if predictor is None:
        return JSONResponse(content={"ready": False}, status_code=503)
    h = predictor.health()
    ready = h["status"] in ("healthy", "degraded")
    return JSONResponse(content={"ready": ready}, status_code=200 if ready else 503)


# ── Prometheus instrumentation (after all routes are defined) ────────────────

Instrumentator().instrument(app).expose(app, endpoint="/metrics")
