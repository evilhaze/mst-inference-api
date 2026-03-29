"""
Unit тест CachedPredictor без внешних зависимостей.
Использует in-memory mock Redis.
"""

import hashlib
import json
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Optional, Dict

# ── In-memory Redis mock ─────────────────────

class MockRedis:
    """Thread-safe in-memory Redis stub."""

    def __init__(self):
        self._store: Dict[str, tuple] = {}  # key → (value, expires_at or None)
        self._lock = threading.Lock()
        self._ping_ok = True

    def get(self, key: str) -> Optional[str]:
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
            if key in self._store:
                del self._store[key]
                return 1
            return 0

    def ping(self) -> bool:
        return self._ping_ok

    def __len__(self) -> int:
        return len(self._store)


# ── Копия CachedPredictor (без redis import) ──

class CacheMetrics:
    def __init__(self):
        self.hits = 0
        self.misses = 0
        self.errors = 0
        self.model_calls = 0
        self.total_latency_ms = 0.0
        self._lock = threading.Lock()

    def record_hit(self):
        with self._lock:
            self.hits += 1

    def record_miss(self):
        with self._lock:
            self.misses += 1

    def record_error(self):
        with self._lock:
            self.errors += 1

    def record_model_call(self, latency_ms: float):
        with self._lock:
            self.model_calls += 1
            self.total_latency_ms += latency_ms

    @property
    def total_requests(self):
        return self.hits + self.misses

    @property
    def hit_rate(self):
        return self.hits / self.total_requests if self.total_requests > 0 else 0.0

    @property
    def avg_model_latency_ms(self):
        return self.total_latency_ms / self.model_calls if self.model_calls > 0 else 0.0

    def to_dict(self):
        with self._lock:
            return {
                "hits": self.hits,
                "misses": self.misses,
                "errors": self.errors,
                "model_calls": self.model_calls,
                "total_requests": self.total_requests,
                "cache_hit_rate": round(self.hit_rate, 4),
                "avg_model_latency_ms": round(self.avg_model_latency_ms, 2),
            }


class CachedPredictor:
    def __init__(self, model, redis_client, ttl_seconds=300,
                 key_prefix="pred", max_features_size_bytes=4096):
        self.model = model
        self.redis = redis_client
        self.ttl = ttl_seconds
        self.key_prefix = key_prefix
        self.max_features_size_bytes = max_features_size_bytes
        self.metrics = CacheMetrics()

    def predict(self, features: dict) -> dict:
        cache_key = self._build_cache_key(features)
        cached = self._cache_get(cache_key)
        if cached is not None:
            self.metrics.record_hit()
            cached["cache_hit"] = True
            return cached

        self.metrics.record_miss()
        prediction = self._run_model(features)
        self._cache_set(cache_key, prediction)
        prediction["cache_hit"] = False
        return prediction

    def invalidate(self, features: dict) -> bool:
        key = self._build_cache_key(features)
        try:
            return self.redis.delete(key) > 0
        except Exception:
            return False

    def health(self) -> dict:
        redis_ok = self._check_redis()
        model_ok = self._check_model()

        if not model_ok:
            status = "unhealthy"
        elif not redis_ok:
            status = "degraded"
        else:
            status = "healthy"

        return {
            "status": status,
            "checks": {
                "redis": "ok" if redis_ok else "unavailable",
                "model": "ok" if model_ok else "error",
            },
            "cache": self.metrics.to_dict(),
            "config": {"ttl_seconds": self.ttl, "key_prefix": self.key_prefix},
        }

    def _build_cache_key(self, features: dict) -> str:
        s = json.dumps(features, sort_keys=True, default=str)
        if len(s.encode()) > self.max_features_size_bytes:
            raise ValueError(f"features too large: {len(s)} bytes")
        digest = hashlib.md5(s.encode()).hexdigest()
        return f"{self.key_prefix}:{digest}"

    def _cache_get(self, key: str) -> Optional[dict]:
        try:
            raw = self.redis.get(key)
            return json.loads(raw) if raw else None
        except Exception:
            self.metrics.record_error()
            return None

    def _cache_set(self, key: str, value: dict) -> None:
        try:
            payload = {k: v for k, v in value.items() if k != "cache_hit"}
            self.redis.setex(key, self.ttl, json.dumps(payload, default=str))
        except Exception:
            self.metrics.record_error()

    def _run_model(self, features: dict) -> dict:
        t0 = time.perf_counter()
        try:
            result = self.model.predict(features)
        except Exception:
            raise
        finally:
            self.metrics.record_model_call((time.perf_counter() - t0) * 1000)
        return result if isinstance(result, dict) else {"ctr_predicted": float(result)}

    def _check_redis(self) -> bool:
        try:
            return self.redis.ping()
        except Exception:
            return False

    def _check_model(self) -> bool:
        if hasattr(self.model, "health_check"):
            return self.model.health_check()
        return True


# ── Тестовая модель ───────────────────────────

class DemoModel:
    call_count = 0

    def predict(self, features: dict) -> dict:
        DemoModel.call_count += 1
        return {
            "ctr_predicted": round(0.05 * (1 + features.get("hour_of_day", 12) / 24), 4),
            "model_version": "v2.3.1",
        }

    def health_check(self) -> bool:
        return True


# ── Тесты ────────────────────────────────────

def test_cache_miss_then_hit():
    redis = MockRedis()
    model = DemoModel()
    predictor = CachedPredictor(model, redis, ttl_seconds=60)

    features = {"campaign_id": "c001", "geo_id": "MSK", "hour_of_day": 14}

    r1 = predictor.predict(features)
    assert r1["cache_hit"] is False, "Первый запрос должен быть cache miss"
    assert "ctr_predicted" in r1

    r2 = predictor.predict(features)
    assert r2["cache_hit"] is True, "Второй запрос должен быть cache hit"
    assert r1["ctr_predicted"] == r2["ctr_predicted"], "Предсказания должны совпадать"

    print("  ✅ test_cache_miss_then_hit")


def test_hit_rate_in_health():
    redis = MockRedis()
    model = DemoModel()
    predictor = CachedPredictor(model, redis, ttl_seconds=60)

    features = {"x": 1}
    predictor.predict(features)  # miss
    predictor.predict(features)  # hit
    predictor.predict(features)  # hit

    h = predictor.health()
    assert h["status"] == "healthy"
    assert h["cache"]["cache_hit_rate"] == round(2/3, 4), \
        f"Expected {round(2/3, 4)}, got {h['cache']['cache_hit_rate']}"

    print(f"  ✅ test_hit_rate_in_health (hit_rate={h['cache']['cache_hit_rate']})")


def test_model_called_once_for_same_features():
    redis = MockRedis()
    model = DemoModel()
    DemoModel.call_count = 0
    predictor = CachedPredictor(model, redis, ttl_seconds=60)

    features = {"y": 42}
    for _ in range(10):
        predictor.predict(features)

    assert DemoModel.call_count == 1, \
        f"Модель должна быть вызвана 1 раз, вызвана {DemoModel.call_count}"

    print(f"  ✅ test_model_called_once_for_same_features (calls={DemoModel.call_count})")


def test_different_features_different_keys():
    redis = MockRedis()
    model = DemoModel()
    predictor = CachedPredictor(model, redis, ttl_seconds=60)

    predictor.predict({"campaign_id": "c001"})
    predictor.predict({"campaign_id": "c002"})
    predictor.predict({"campaign_id": "c003"})

    assert len(redis) == 3, f"Должно быть 3 записи в кэше, есть {len(redis)}"
    assert predictor.metrics.misses == 3

    print("  ✅ test_different_features_different_keys")


def test_invalidation():
    redis = MockRedis()
    model = DemoModel()
    DemoModel.call_count = 0
    predictor = CachedPredictor(model, redis, ttl_seconds=60)

    features = {"z": 99}
    predictor.predict(features)  # miss → cache set
    predictor.predict(features)  # hit

    predictor.invalidate(features)

    predictor.predict(features)  # miss после инвалидации

    assert DemoModel.call_count == 2, \
        f"Ожидалось 2 вызова модели (до и после инвалидации), получено {DemoModel.call_count}"

    print("  ✅ test_invalidation")


def test_redis_unavailable_graceful_degradation():
    redis = MockRedis()
    redis._ping_ok = False
    # Полностью сломаем Redis: get возвращает исключение
    original_get = redis.get
    def broken_get(key):
        raise ConnectionError("Redis is down")
    redis.get = broken_get
    original_setex = redis.setex
    def broken_setex(*args):
        raise ConnectionError("Redis is down")
    redis.setex = broken_setex

    model = DemoModel()
    predictor = CachedPredictor(model, redis, ttl_seconds=60)

    # Должен работать без исключений
    r = predictor.predict({"q": 1})
    assert "ctr_predicted" in r, "Должно вернуть предсказание даже без Redis"
    assert r["cache_hit"] is False

    h = predictor.health()
    assert h["status"] == "degraded", f"Статус должен быть degraded, не {h['status']}"
    assert h["checks"]["redis"] == "unavailable"
    assert predictor.metrics.errors == 2  # get error + set error

    print(f"  ✅ test_redis_unavailable_graceful_degradation (status={h['status']})")


def test_health_endpoint_full_output():
    redis = MockRedis()
    model = DemoModel()
    predictor = CachedPredictor(model, redis, ttl_seconds=300, key_prefix="pred")

    for i in range(5):
        predictor.predict({"i": i})
    predictor.predict({"i": 0})  # hit

    h = predictor.health()

    required_fields = ["status", "checks", "cache", "config"]
    for f in required_fields:
        assert f in h, f"Отсутствует поле {f} в /health"

    cache = h["cache"]
    required_cache = ["hits", "misses", "errors", "model_calls",
                      "total_requests", "cache_hit_rate", "avg_model_latency_ms"]
    for f in required_cache:
        assert f in cache, f"Отсутствует поле cache.{f}"

    assert cache["hits"] == 1
    assert cache["misses"] == 5
    assert cache["cache_hit_rate"] == round(1/6, 4)
    assert cache["model_calls"] == 5

    print("  ✅ test_health_endpoint_full_output")
    print(f"\n  /health response sample:")
    print(json.dumps(h, indent=4))


# ── Запуск ───────────────────────────────────

if __name__ == "__main__":
    print("\n" + "═" * 50)
    print("  CachedPredictor — Unit Tests")
    print("═" * 50)

    tests = [
        test_cache_miss_then_hit,
        test_hit_rate_in_health,
        test_model_called_once_for_same_features,
        test_different_features_different_keys,
        test_invalidation,
        test_redis_unavailable_graceful_degradation,
        test_health_endpoint_full_output,
    ]

    passed = 0
    failed = 0
    for test in tests:
        try:
            test()
            passed += 1
        except AssertionError as e:
            print(f"  ❌ {test.__name__}: {e}")
            failed += 1
        except Exception as e:
            print(f"  💥 {test.__name__} CRASHED: {e}")
            failed += 1

    print(f"\n{'═' * 50}")
    print(f"  Results: {passed} passed, {failed} failed")
    print(f"{'═' * 50}\n")

    exit(0 if failed == 0 else 1)
