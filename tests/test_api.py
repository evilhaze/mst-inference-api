"""
Pytest test suite — MST Inference API
======================================
Покрывает:
  - Unit: CachedPredictor, CacheMetrics, DummyModel
  - Integration: FastAPI endpoints с fakeredis
  - Edge cases: Redis failure, large payloads, invalid input
  - Contract: /health структура совместима с k8s probes

Запуск:
  pytest tests/ -v                              # Все тесты
  pytest tests/ -m unit -v                      # Только unit
  pytest tests/ -m integration -v               # Только integration
  pytest tests/ --cov=src --cov-report=html     # С покрытием
"""

import json
import threading
import time
from typing import Generator
from unittest.mock import MagicMock, patch

import pytest


# =============================================================================
# Fixtures
# =============================================================================

class MockRedis:
    """Thread-safe in-memory Redis stub без внешних зависимостей."""

    def __init__(self):
        self._store: dict = {}
        self._lock = threading.Lock()
        self._ping_ok = True

    def get(self, key: str):
        with self._lock:
            entry = self._store.get(key)
            if entry is None:
                return None
            value, expires_at = entry
            if expires_at and time.time() > expires_at:
                del self._store[key]
                return None
            return value

    def setex(self, key: str, ttl: int, value: str) -> None:
        with self._lock:
            self._store[key] = (value, time.time() + ttl)

    def delete(self, key: str) -> int:
        with self._lock:
            return 1 if self._store.pop(key, None) is not None else 0

    def ping(self) -> bool:
        return self._ping_ok

    def __len__(self) -> int:
        return len(self._store)

    def flush(self) -> None:
        with self._lock:
            self._store.clear()


class DummyModel:
    call_count = 0

    def predict(self, features: dict) -> dict:
        DummyModel.call_count += 1
        hour = features.get("hour_of_day", 12)
        ctr = round(0.05 * (1.0 + 0.3 * (9 <= hour <= 21)), 4)
        return {
            "ctr_predicted": ctr,
            "model_version": "dummy-v1",
            "inference_ms": 0.5,
        }

    def health_check(self) -> bool:
        return True


@pytest.fixture
def redis_mock() -> MockRedis:
    return MockRedis()


@pytest.fixture
def model() -> DummyModel:
    DummyModel.call_count = 0
    return DummyModel()


@pytest.fixture
def predictor(model, redis_mock):
    """Готовый CachedPredictor для тестов."""
    # Импортируем здесь чтобы тест не падал при отсутствии redis пакета
    import sys
    import os
    sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

    from tests.test_cached_predictor import CachedPredictor  # noqa: использует внутреннюю копию
    return CachedPredictor(model=model, redis_client=redis_mock, ttl_seconds=60)


@pytest.fixture
def sample_features() -> dict:
    return {
        "campaign_id": "camp_0001",
        "geo_id": "MSK",
        "device_type": "mobile",
        "hour_of_day": 14,
        "day_of_week": 2,
        "user_ctr_7d": 0.042,
        "bid_price": 15.5,
    }


# =============================================================================
# Unit Tests: CacheMetrics
# =============================================================================

class TestCacheMetrics:

    def test_initial_state(self):
        from tests.test_cached_predictor import CacheMetrics
        m = CacheMetrics()
        assert m.hits == 0
        assert m.misses == 0
        assert m.hit_rate == 0.0
        assert m.total_requests == 0

    def test_hit_rate_calculation(self):
        from tests.test_cached_predictor import CacheMetrics
        m = CacheMetrics()
        for _ in range(3):
            m.record_hit()
        for _ in range(7):
            m.record_miss()
        assert m.hit_rate == pytest.approx(0.3, abs=0.001)
        assert m.total_requests == 10

    def test_zero_division_safe(self):
        from tests.test_cached_predictor import CacheMetrics
        m = CacheMetrics()
        assert m.hit_rate == 0.0  # Нет деления на ноль

    def test_thread_safety(self):
        """Конкурентные записи не должны терять счётчики."""
        from tests.test_cached_predictor import CacheMetrics
        m = CacheMetrics()
        threads = [threading.Thread(target=m.record_hit) for _ in range(100)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert m.hits == 100

    def test_to_dict_contains_required_fields(self):
        from tests.test_cached_predictor import CacheMetrics
        m = CacheMetrics()
        m.record_hit()
        d = m.to_dict()
        required = {"hits", "misses", "errors", "model_calls",
                    "total_requests", "cache_hit_rate", "avg_model_latency_ms"}
        assert required.issubset(d.keys())

    def test_avg_model_latency(self):
        from tests.test_cached_predictor import CacheMetrics
        m = CacheMetrics()
        m.record_model_call(10.0)
        m.record_model_call(20.0)
        assert m.avg_model_latency_ms == pytest.approx(15.0)


# =============================================================================
# Unit Tests: CachedPredictor
# =============================================================================

class TestCachedPredictorUnit:

    def test_first_call_is_cache_miss(self, predictor, sample_features):
        result = predictor.predict(sample_features)
        assert result["cache_hit"] is False
        assert "ctr_predicted" in result

    def test_second_call_is_cache_hit(self, predictor, sample_features):
        predictor.predict(sample_features)
        result = predictor.predict(sample_features)
        assert result["cache_hit"] is True

    def test_prediction_value_consistent_across_calls(self, predictor, sample_features):
        r1 = predictor.predict(sample_features)
        r2 = predictor.predict(sample_features)
        assert r1["ctr_predicted"] == r2["ctr_predicted"]

    def test_model_called_once_per_unique_features(self, predictor, model, sample_features):
        for _ in range(5):
            predictor.predict(sample_features)
        assert model.call_count == 1

    def test_different_features_yield_different_cache_keys(self, predictor, redis_mock):
        predictor.predict({"campaign_id": "A", "hour_of_day": 10})
        predictor.predict({"campaign_id": "B", "hour_of_day": 20})
        assert len(redis_mock) == 2

    def test_dict_order_does_not_affect_cache_key(self, predictor, redis_mock, model):
        f1 = {"a": 1, "b": 2}
        f2 = {"b": 2, "a": 1}
        predictor.predict(f1)
        predictor.predict(f2)
        # Оба запроса к одному и тому же ключу → модель вызвана 1 раз
        assert model.call_count == 1

    def test_invalidation_forces_model_recalculation(self, predictor, model, sample_features):
        predictor.predict(sample_features)  # miss → кэш заполнен
        predictor.invalidate(sample_features)
        predictor.predict(sample_features)  # miss снова после инвалидации
        assert model.call_count == 2

    def test_features_too_large_raises(self, predictor):
        large_features = {str(i): "x" * 100 for i in range(100)}
        with pytest.raises(ValueError, match="too large"):
            predictor.predict(large_features)

    def test_cache_hit_field_not_stored_in_redis(self, predictor, redis_mock, sample_features):
        """cache_hit не должен персистироваться в кэш."""
        predictor.predict(sample_features)
        # Читаем напрямую из Redis
        keys = list(redis_mock._store.keys())
        assert len(keys) == 1
        raw = redis_mock.get(keys[0])
        stored = json.loads(raw)
        assert "cache_hit" not in stored


# =============================================================================
# Unit Tests: Redis Failure Scenarios
# =============================================================================

class TestRedisFailure:

    def test_redis_get_failure_falls_back_to_model(self, redis_mock, model):
        from tests.test_cached_predictor import CachedPredictor

        original_get = redis_mock.get
        redis_mock.get = lambda k: (_ for _ in ()).throw(ConnectionError("timeout"))

        pred = CachedPredictor(model, redis_mock, ttl_seconds=60)
        result = pred.predict({"x": 1})

        assert "ctr_predicted" in result
        assert result["cache_hit"] is False
        assert pred.metrics.errors >= 1

    def test_redis_set_failure_does_not_crash(self, redis_mock, model):
        from tests.test_cached_predictor import CachedPredictor

        original_setex = redis_mock.setex
        redis_mock.setex = lambda *a: (_ for _ in ()).throw(ConnectionError("timeout"))

        pred = CachedPredictor(model, redis_mock, ttl_seconds=60)
        result = pred.predict({"x": 1})

        assert "ctr_predicted" in result  # Всё равно возвращаем результат
        assert pred.metrics.errors >= 1

    def test_health_status_degraded_when_redis_down(self, redis_mock, model):
        from tests.test_cached_predictor import CachedPredictor

        redis_mock._ping_ok = False
        pred = CachedPredictor(model, redis_mock, ttl_seconds=60)
        h = pred.health()

        assert h["status"] == "degraded"
        assert h["checks"]["redis"] == "unavailable"
        assert h["checks"]["model"] == "ok"

    def test_health_status_unhealthy_when_model_down(self, redis_mock):
        from tests.test_cached_predictor import CachedPredictor

        broken_model = MagicMock()
        broken_model.health_check.return_value = False

        pred = CachedPredictor(broken_model, redis_mock, ttl_seconds=60)
        h = pred.health()

        assert h["status"] == "unhealthy"


# =============================================================================
# Unit Tests: Health Endpoint Contract
# =============================================================================

class TestHealthContract:
    """
    Проверяем что /health возвращает структуру совместимую с k8s probes.
    Любое изменение структуры → сломает probe → этот тест упадёт первым.
    """

    def _get_health(self, redis_mock, model):
        from tests.test_cached_predictor import CachedPredictor
        pred = CachedPredictor(model, redis_mock, ttl_seconds=300)
        pred.predict({"a": 1})  # miss
        pred.predict({"a": 1})  # hit
        return pred.health()

    def test_top_level_keys_present(self, redis_mock, model):
        h = self._get_health(redis_mock, model)
        assert "status" in h
        assert "checks" in h
        assert "cache" in h
        assert "config" in h

    def test_status_is_valid_enum(self, redis_mock, model):
        h = self._get_health(redis_mock, model)
        assert h["status"] in ("healthy", "degraded", "unhealthy")

    def test_cache_hit_rate_in_range(self, redis_mock, model):
        h = self._get_health(redis_mock, model)
        rate = h["cache"]["cache_hit_rate"]
        assert 0.0 <= rate <= 1.0

    def test_cache_hit_rate_correct_value(self, redis_mock, model):
        h = self._get_health(redis_mock, model)
        # 1 hit из 2 запросов = 0.5
        assert h["cache"]["cache_hit_rate"] == pytest.approx(0.5, abs=0.001)

    def test_config_ttl_preserved(self, redis_mock, model):
        from tests.test_cached_predictor import CachedPredictor
        pred = CachedPredictor(model, redis_mock, ttl_seconds=999)
        h = pred.health()
        assert h["config"]["ttl_seconds"] == 999


# =============================================================================
# Integration Tests: FastAPI endpoints
# Используют httpx.AsyncClient (без реального сервера)
# =============================================================================

# Пропускаем если httpx/fastapi недоступны
pytest_plugins = []

try:
    import httpx
    import fastapi
    HAS_FASTAPI = True
except ImportError:
    HAS_FASTAPI = False


@pytest.mark.integration
@pytest.mark.skipif(not HAS_FASTAPI, reason="fastapi/httpx not installed")
class TestAPIEndpoints:
    """Integration тесты FastAPI через httpx TestClient."""

    @pytest.fixture
    def app_client(self, redis_mock, model):
        """Создаём тестовое приложение с подменёнными зависимостями."""
        from tests.test_cached_predictor import CachedPredictor
        from fastapi.testclient import TestClient
        from fastapi import FastAPI, Request
        from fastapi.responses import JSONResponse

        test_predictor = CachedPredictor(model, redis_mock, ttl_seconds=60)

        app = FastAPI()

        @app.post("/predict")
        async def predict(request: Request):
            body = await request.json()
            result = test_predictor.predict(body)
            return JSONResponse(result)

        @app.get("/health")
        async def health():
            h = test_predictor.health()
            code = 503 if h["status"] == "unhealthy" else 200
            return JSONResponse(h, status_code=code)

        return TestClient(app)

    def test_predict_returns_200(self, app_client, sample_features):
        resp = app_client.post("/predict", json=sample_features)
        assert resp.status_code == 200

    def test_predict_response_schema(self, app_client, sample_features):
        resp = app_client.post("/predict", json=sample_features).json()
        assert "ctr_predicted" in resp
        assert "cache_hit" in resp
        assert isinstance(resp["ctr_predicted"], float)
        assert isinstance(resp["cache_hit"], bool)

    def test_predict_ctr_in_valid_range(self, app_client, sample_features):
        resp = app_client.post("/predict", json=sample_features).json()
        assert 0.0 <= resp["ctr_predicted"] <= 1.0

    def test_predict_cache_hit_on_second_call(self, app_client, sample_features):
        app_client.post("/predict", json=sample_features)
        resp = app_client.post("/predict", json=sample_features).json()
        assert resp["cache_hit"] is True

    def test_health_returns_200(self, app_client):
        resp = app_client.get("/health")
        assert resp.status_code == 200

    def test_health_contains_cache_hit_rate(self, app_client, sample_features):
        app_client.post("/predict", json=sample_features)
        app_client.post("/predict", json=sample_features)
        h = app_client.get("/health").json()
        assert "cache_hit_rate" in h["cache"]
        assert h["cache"]["cache_hit_rate"] == pytest.approx(0.5, abs=0.01)
