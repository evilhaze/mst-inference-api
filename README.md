# MST Inference API

Real-time CTR prediction service with Redis caching, Prometheus observability, and Kubernetes-native deployment.

![CI/CD](https://img.shields.io/github/actions/workflow/status/mst-team/mst-inference-api/ci.yml?branch=main&label=CI%2FCD)
![Python](https://img.shields.io/badge/python-3.11-blue)
![Coverage](https://img.shields.io/badge/coverage-%E2%89%A580%25-brightgreen)
![Docker](https://img.shields.io/badge/docker-multi--stage-blue)

---

## Overview

MST Inference API predicts click-through rate (CTR) for ad events in real time. It sits behind an event-driven pipeline and serves predictions to downstream bidding systems.

**Key characteristics:**

- **115+ RPS** sustained throughput per instance (4 Gunicorn workers)
- **P95 < 100ms** end-to-end latency including Redis cache lookup
- **Redis caching** with cache-aside pattern and configurable TTL
- **Graceful degradation** — serves predictions without cache when Redis is unavailable
- **Kubernetes-native** — liveness/readiness probes, HPA, PDB, NetworkPolicy
- **Prometheus metrics** — request rate, latency histograms, cache hit rate, model version gauge

## Architecture

```
Event (click/impression)
       |
       v
  [Apache Kafka]        Partitioned by campaign_id, replay on failure
       |
       v
  [Flink Processor]     Enriches events with features from Feature Store
       |
       v
  [Feature Store]       Redis Cluster (hot) + PostgreSQL (cold)
       |
       v
  [MST Inference API]   FastAPI + ONNX Runtime, Redis prediction cache
       |
       v
  Prediction --> Bidding System / Analytics
```

## Quick Start

### Option A: Local (Python + uvicorn)

```bash
cd mst-inference-api
cp .env.example .env
pip install -r requirements.txt
uvicorn src.main:app --reload --port 8000
```

The API starts with a `DummyModel` if no `.onnx` file is present. Redis is optional — the service degrades gracefully.

### Option B: Docker Compose

```bash
cd mst-inference-api
cp .env.example .env
docker compose up -d            # API + Redis
docker compose --profile monitoring up -d  # + Prometheus + Grafana
```

Services:

| Service    | URL                     |
|------------|-------------------------|
| API        | http://localhost:8000   |
| Redis      | localhost:6379          |
| Prometheus | http://localhost:9090   |
| Grafana    | http://localhost:3000   |

### Option C: Kubernetes (Helm)

```bash
# Staging
helm install mst deploy/helm/mst-inference/ \
  -f deploy/helm/mst-inference/values-staging.yaml

# Production
helm install mst deploy/helm/mst-inference/ \
  -f deploy/helm/mst-inference/values-production.yaml
```

## API Reference

All endpoints return JSON. Auth is via `X-API-Key` header (disabled when `ALLOWED_API_KEYS` is empty).

| Method | Path            | Auth | Description                          |
|--------|-----------------|------|--------------------------------------|
| POST   | `/predict`      | Yes  | CTR prediction for an ad event       |
| GET    | `/health`       | No   | Liveness probe (healthy/degraded/unhealthy) |
| GET    | `/ready`        | No   | Readiness probe                      |
| GET    | `/metrics`      | No   | Prometheus metrics (scrape target)   |
| GET    | `/metrics/cache`| Yes  | Detailed cache statistics            |
| GET    | `/docs`         | No   | Swagger UI                           |

### POST /predict

Request:

```json
{
  "campaign_id": "camp_0001",
  "geo_id": "MSK",
  "device_type": "mobile",
  "hour_of_day": 14,
  "day_of_week": 2,
  "user_ctr_7d": 0.042,
  "bid_price": 15.5
}
```

Response:

```json
{
  "ctr_predicted": 0.0546,
  "cache_hit": false,
  "model_version": "dummy-v1",
  "inference_ms": 0.1
}
```

### GET /health

```json
{
  "status": "healthy",
  "checks": { "redis": "ok", "model": "ok" },
  "cache": {
    "hits": 120, "misses": 30,
    "cache_hit_rate": 0.8,
    "avg_model_latency_ms": 12.4
  },
  "config": { "ttl_seconds": 300, "key_prefix": "mst:pred" }
}
```

Status values: `healthy` (200), `degraded` (200, Redis down), `unhealthy` (503, model down).

### GET /metrics

Prometheus text format. Custom metrics:

| Metric                      | Type      | Labels              | Description                    |
|-----------------------------|-----------|---------------------|--------------------------------|
| `predict_requests_total`    | Counter   | `cache_hit`, `status` | Total prediction requests     |
| `predict_latency_seconds`   | Histogram | —                   | Inference latency (buckets < 100ms) |
| `model_info`                | Gauge     | `version`           | Currently loaded model version |

## Configuration

All settings via environment variables. Copy `.env.example` to `.env` for local development.

| Variable            | Default                    | Description                              |
|---------------------|----------------------------|------------------------------------------|
| `REDIS_URL`         | `redis://localhost:6379/0` | Redis connection URL                     |
| `CACHE_TTL_SECONDS` | `300`                      | Cache entry TTL (seconds)                |
| `MODEL_PATH`        | `models/model.onnx`        | Path to ONNX model file                 |
| `ALLOWED_API_KEYS`  | _(empty = dev mode)_       | Comma-separated API keys                |
| `CORS_ORIGINS`      | `*`                        | Comma-separated allowed origins          |
| `DEBUG`             | `false`                    | Debug mode                               |
| `LOG_LEVEL`         | `info`                     | Logging level (debug/info/warning/error) |
| `PORT`              | `8000`                     | Server port                              |
| `WORKERS`           | `4`                        | Gunicorn worker count                    |

## Development

```bash
make install          # Install dev deps + pre-commit hooks
make dev              # Run locally with hot-reload
make lint             # Ruff + mypy
make format           # Auto-fix formatting
make security         # Bandit SAST + pip-audit
make test             # All tests
make test-unit        # Fast unit tests only
make test-cov         # Tests with HTML coverage report (requires 80%+)
make ci               # Full CI pipeline locally: lint -> security -> test
make gen-api-key      # Generate a secure API key
make clean            # Remove caches and build artifacts
```

Docker targets:

```bash
make docker-build          # Build image
make docker-up             # API + Redis
make docker-up-monitoring  # + Prometheus + Grafana
make docker-test           # Run tests in container
make docker-down           # Stop all
make docker-logs           # Stream API logs
```

### Pre-commit hooks

Configured in `.pre-commit-config.yaml`. Installed automatically via `make install`. Runs ruff linting and formatting on every commit.

### Running tests

```bash
pytest tests/ -v                          # All tests
pytest tests/ -m unit -v                  # Unit only
pytest tests/ -m integration -v           # Integration only (needs Redis)
pytest tests/ --cov=src --cov-report=html # With coverage
```

## Load Testing

```bash
# Against running API (requires API + Redis)
make load-test

# With embedded mock server (standalone, no deps)
make load-test-mock
```

Direct invocation with custom parameters:

```bash
python tests/load_test.py \
  --url http://localhost:8000/predict \
  --rps 120 \
  --duration 60
```

**Target metrics:**

| Metric     | Target   |
|------------|----------|
| RPS        | >= 115   |
| P95 latency| < 100ms  |
| Error rate | < 1%     |

Expected production latency breakdown:

| Component              | Latency      |
|------------------------|--------------|
| Redis feature fetch    | 1-3ms        |
| ONNX inference (CPU)   | 8-20ms       |
| ONNX inference (GPU)   | 2-5ms        |
| Network RTT            | 5-15ms       |
| **Total P95 (prod)**   | **~55ms**    |

## Project Structure

```
mst-inference-api/
├── src/
│   ├── main.py                 # FastAPI application entrypoint
│   ├── config.py               # Pydantic-settings configuration
│   ├── schemas.py              # Request/response Pydantic models
│   ├── model.py                # ONNX model loader + DummyModel fallback
│   └── cached_predictor.py     # Redis cache-aside prediction layer
├── tests/
│   ├── test_api.py             # API endpoint tests (unit + integration)
│   ├── test_cached_predictor.py# Cache layer unit tests
│   ├── load_test.py            # Async load test (aiohttp)
│   ├── load_test_stdlib.py     # Lightweight load test (stdlib only)
│   └── LOAD_TEST_RESULTS.md    # Load test analysis
├── deploy/
│   ├── helm/mst-inference/     # Helm chart (values, templates)
│   ├── grafana/                # Grafana dashboards + datasources
│   └── k8s/manifests.yaml      # Raw Kubernetes manifests
├── docs/
│   └── architecture.md         # Production architecture documentation
├── models/                     # ONNX model files (gitignored)
├── .github/workflows/ci.yml    # CI/CD pipeline (7 jobs)
├── Dockerfile                  # Multi-stage production image
├── Dockerfile.test             # Test runner image
├── docker-compose.yml          # Dev stack (api + redis + monitoring)
├── Makefile                    # Build/test/deploy targets
├── pyproject.toml              # Python project config
├── requirements.txt            # Production dependencies
├── requirements-dev.txt        # Dev/CI dependencies
├── .pre-commit-config.yaml     # Pre-commit hooks
├── .env.example                # Environment variable template
└── CHANGELOG.md                # Release history
```

## Contributing

### Branch naming

```
feature/<short-description>
fix/<short-description>
chore/<short-description>
```

### Commit convention

```
<type>: <short summary>

types: feat, fix, refactor, test, docs, chore, ci
```

### PR workflow

1. Create a feature branch from `main`
2. Make changes, ensure `make ci` passes locally
3. Open a PR with a description of what and why
4. Require at least one review before merge
5. Squash-merge into `main`

### Code quality gates

All enforced in CI:

- Ruff linting (no warnings)
- mypy type checking
- bandit security scan
- pip-audit dependency audit
- pytest with >= 80% coverage
- Docker build succeeds
