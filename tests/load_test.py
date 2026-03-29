"""
Load Test: Real-Time Inference API
===================================
Цели:
  - RPS ≥ 115
  - P95 latency < 100ms
  - Error rate < 1%

Запуск:
  pip install aiohttp numpy
  python tests/load_test.py --url http://localhost:8000/predict --rps 120 --duration 60

Или против mock-сервера (встроен):
  python tests/load_test.py --mock
"""

import asyncio
import aiohttp
import time
import json
import random
import argparse
import statistics
import sys
from dataclasses import dataclass, field
from typing import List, Optional
from contextlib import asynccontextmanager

# ──────────────────────────────────────────────
# Результаты
# ──────────────────────────────────────────────

@dataclass
class LoadTestResult:
    total_requests: int
    successful: int
    failed: int
    p50_latency_ms: float
    p95_latency_ms: float
    p99_latency_ms: float
    rps_achieved: float
    duration_seconds: float
    latencies: List[float] = field(default_factory=list, repr=False)

    @property
    def error_rate(self) -> float:
        if self.total_requests == 0:
            return 0.0
        return self.failed / self.total_requests * 100

    def passed(self) -> bool:
        return (
            self.p95_latency_ms < 100
            and self.rps_achieved >= 115
            and self.error_rate < 1.0
        )

    def print_report(self) -> None:
        ok = "✅" 
        fail = "❌"
        sep = "─" * 52

        print(f"\n{'═' * 52}")
        print(f"  LOAD TEST REPORT")
        print(f"{'═' * 52}")
        print(f"  Duration:        {self.duration_seconds:.1f}s")
        print(f"  Total requests:  {self.total_requests:,}")
        print(f"  Successful:      {self.successful:,}")
        print(f"  Failed:          {self.failed:,}")
        print(sep)
        print(f"  LATENCY")
        print(f"  P50:  {self.p50_latency_ms:>8.1f}ms")
        print(f"  P95:  {self.p95_latency_ms:>8.1f}ms  {'(цель: < 100ms)':20s} "
              f"{ok if self.p95_latency_ms < 100 else fail}")
        print(f"  P99:  {self.p99_latency_ms:>8.1f}ms")
        print(sep)
        print(f"  THROUGHPUT")
        print(f"  RPS:  {self.rps_achieved:>8.1f}     {'(цель: ≥ 115)':20s} "
              f"{ok if self.rps_achieved >= 115 else fail}")
        print(sep)
        print(f"  RELIABILITY")
        print(f"  Errors: {self.error_rate:>6.2f}%        {'(цель: < 1%)':20s} "
              f"{ok if self.error_rate < 1.0 else fail}")
        print(f"{'═' * 52}")
        status = "PASSED" if self.passed() else "FAILED"
        icon = ok if self.passed() else fail
        print(f"  OVERALL: {icon}  {status}")
        print(f"{'═' * 52}\n")

        if not self.passed():
            print("  BOTTLENECK ANALYSIS:")
            if self.p95_latency_ms >= 100:
                print("  ⚠️  P95 latency превышает 100ms.")
                print("     Вероятные причины:")
                print("     1. Feature Store latency: добавить connection pool к Redis")
                print("        (redis-py ConnectionPool, max_connections=50)")
                print("     2. GIL в Python: перейти на uvicorn с --workers 4")
                print("        или заменить на FastAPI + Gunicorn + asyncio loop")
                print("     3. Model inference blocking: вынести в ThreadPoolExecutor")
                print("        или использовать Triton gRPC вместо HTTP")
                print("     4. Включить Redis pipeline для batch feature fetch")
            if self.rps_achieved < 115:
                print("  ⚠️  RPS ниже цели.")
                print("     Решение: горизонтальное масштабирование (2+ реплики)")
                print("     + настройка aiohttp TCPConnector(limit=100)")
            if self.error_rate >= 1.0:
                print("  ⚠️  Error rate выше 1%.")
                print("     Решение: добавить retry с exponential backoff,")
                print("     настроить circuit breaker (pybreaker)")


# ──────────────────────────────────────────────
# Payload генератор
# ──────────────────────────────────────────────

GEO_IDS = ["MSK", "SPB", "EKB", "NSK", "KZN", "RND", "UFA", "SAM"]
CAMPAIGN_IDS = [f"camp_{i:04d}" for i in range(1, 201)]
DEVICE_TYPES = ["mobile", "desktop", "tablet"]

def generate_payload() -> dict:
    """Генерирует реалистичный payload события."""
    return {
        "event_type": random.choice(["impression", "click"]),
        "campaign_id": random.choice(CAMPAIGN_IDS),
        "geo_id": random.choice(GEO_IDS),
        "device_type": random.choice(DEVICE_TYPES),
        "hour_of_day": random.randint(0, 23),
        "day_of_week": random.randint(0, 6),
        "user_ctr_7d": round(random.uniform(0.001, 0.15), 4),
        "campaign_budget_remaining": round(random.uniform(0, 10000), 2),
        "bid_price": round(random.uniform(0.1, 50.0), 2),
        "creative_id": f"cr_{random.randint(1, 500):04d}",
        "publisher_id": f"pub_{random.randint(1, 50):03d}",
        "request_id": f"{time.time_ns()}_{random.randint(0, 9999):04d}",
    }


# ──────────────────────────────────────────────
# Ядро нагрузочного теста
# ──────────────────────────────────────────────

class LoadTester:
    def __init__(
        self,
        api_url: str,
        target_rps: int = 120,
        duration_seconds: int = 60,
        timeout_seconds: float = 5.0,
        concurrency: int = 50,
    ):
        self.api_url = api_url
        self.target_rps = target_rps
        self.duration_seconds = duration_seconds
        self.timeout = aiohttp.ClientTimeout(total=timeout_seconds)
        self.concurrency = concurrency

        self._latencies: List[float] = []
        self._errors: int = 0
        self._lock = asyncio.Lock()

    async def _single_request(self, session: aiohttp.ClientSession) -> None:
        payload = generate_payload()
        start = time.perf_counter()
        try:
            async with session.post(
                self.api_url,
                json=payload,
                headers={
                    "Content-Type": "application/json",
                    "X-Request-ID": payload["request_id"],
                    "X-Load-Test": "true",
                },
            ) as resp:
                elapsed_ms = (time.perf_counter() - start) * 1000
                if resp.status == 200:
                    async with self._lock:
                        self._latencies.append(elapsed_ms)
                else:
                    async with self._lock:
                        self._errors += 1
                    # Не бросаем — считаем ошибку и продолжаем
        except (aiohttp.ClientError, asyncio.TimeoutError):
            elapsed_ms = (time.perf_counter() - start) * 1000
            async with self._lock:
                self._errors += 1

    async def _rate_limited_worker(
        self,
        session: aiohttp.ClientSession,
        semaphore: asyncio.Semaphore,
        request_times: asyncio.Queue,
        stop_event: asyncio.Event,
    ) -> None:
        """Воркер с rate limiting через очередь временных меток."""
        while not stop_event.is_set():
            try:
                scheduled_at = await asyncio.wait_for(request_times.get(), timeout=0.1)
            except asyncio.TimeoutError:
                continue

            # Дождаться запланированного времени
            now = time.perf_counter()
            if scheduled_at > now:
                await asyncio.sleep(scheduled_at - now)

            async with semaphore:
                await self._single_request(session)

    async def run(self) -> LoadTestResult:
        """Основной цикл теста."""
        connector = aiohttp.TCPConnector(
            limit=self.concurrency * 2,
            limit_per_host=self.concurrency * 2,
            ttl_dns_cache=300,
            enable_cleanup_closed=True,
        )

        semaphore = asyncio.Semaphore(self.concurrency)
        request_times: asyncio.Queue = asyncio.Queue(maxsize=self.target_rps * 2)
        stop_event = asyncio.Event()

        interval = 1.0 / self.target_rps  # секунды между запросами

        total_requests_planned = self.target_rps * self.duration_seconds

        async with aiohttp.ClientSession(
            connector=connector,
            timeout=self.timeout,
        ) as session:

            # Воркеры
            workers = [
                asyncio.create_task(
                    self._rate_limited_worker(session, semaphore, request_times, stop_event)
                )
                for _ in range(self.concurrency)
            ]

            # Планировщик запросов
            test_start = time.perf_counter()
            print(f"  🚀 Запуск теста: {self.target_rps} RPS × {self.duration_seconds}s "
                  f"= {total_requests_planned:,} запросов")
            print(f"  🎯 URL: {self.api_url}")
            print(f"  ⏳ Прогресс:", end="", flush=True)

            for i in range(total_requests_planned):
                scheduled_at = test_start + i * interval
                await request_times.put(scheduled_at)

                # Прогресс-бар каждые 10%
                if i > 0 and i % (total_requests_planned // 10) == 0:
                    pct = i * 100 // total_requests_planned
                    print(f" {pct}%", end="", flush=True)

            print(" 100% ✓")

            # Ждём завершения очереди
            await request_times.join()
            stop_event.set()

            # Завершаем воркеров
            await asyncio.gather(*workers, return_exceptions=True)

            actual_duration = time.perf_counter() - test_start

        # Вычисляем метрики
        latencies = sorted(self._latencies)
        n = len(latencies)

        def percentile(data: List[float], pct: float) -> float:
            if not data:
                return 0.0
            idx = int(len(data) * pct / 100)
            return data[min(idx, len(data) - 1)]

        total = n + self._errors

        return LoadTestResult(
            total_requests=total,
            successful=n,
            failed=self._errors,
            p50_latency_ms=percentile(latencies, 50),
            p95_latency_ms=percentile(latencies, 95),
            p99_latency_ms=percentile(latencies, 99),
            rps_achieved=total / actual_duration,
            duration_seconds=actual_duration,
            latencies=latencies,
        )


# ──────────────────────────────────────────────
# Публичная функция (из задания)
# ──────────────────────────────────────────────

async def load_test(
    api_url: str,
    target_rps: int = 120,
    duration_seconds: int = 60,
) -> LoadTestResult:
    """
    Нагрузочный тест API предсказаний.

    Args:
        api_url: URL эндпоинта /predict
        target_rps: Целевые запросы в секунду
        duration_seconds: Длительность теста

    Returns:
        LoadTestResult с полными метриками
    """
    tester = LoadTester(
        api_url=api_url,
        target_rps=target_rps,
        duration_seconds=duration_seconds,
        concurrency=min(target_rps * 2, 200),
    )
    return await tester.run()


# ──────────────────────────────────────────────
# Mock-сервер для тестирования без реального API
# ──────────────────────────────────────────────

async def run_mock_server(port: int = 8000) -> None:
    """Простой mock inference server для локального тестирования."""
    from aiohttp import web

    async def predict_handler(request: web.Request) -> web.Response:
        # Симулируем inference latency (реальный Triton ~5-20ms)
        await asyncio.sleep(random.uniform(0.005, 0.025))
        body = await request.json()
        return web.json_response({
            "ctr_predicted": round(random.uniform(0.01, 0.15), 4),
            "campaign_id": body.get("campaign_id"),
            "request_id": body.get("request_id"),
            "model_version": "v2.3.1",
            "inference_ms": round(random.uniform(5, 25), 2),
            "cache_hit": random.random() < 0.35,
        })

    async def health_handler(_: web.Request) -> web.Response:
        return web.json_response({"status": "ok", "model": "loaded"})

    app = web.Application()
    app.router.add_post("/predict", predict_handler)
    app.router.add_get("/health", health_handler)

    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "localhost", port)
    await site.start()
    print(f"  🟢 Mock server запущен на http://localhost:{port}")
    return runner


# ──────────────────────────────────────────────
# CLI
# ──────────────────────────────────────────────

async def main() -> None:
    parser = argparse.ArgumentParser(description="Load Test: Inference API")
    parser.add_argument("--url", default="http://localhost:8000/predict")
    parser.add_argument("--rps", type=int, default=120)
    parser.add_argument("--duration", type=int, default=60)
    parser.add_argument("--mock", action="store_true", help="Запустить встроенный mock-сервер")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()

    runner = None
    if args.mock:
        runner = await run_mock_server(args.port)
        await asyncio.sleep(0.5)  # Дать серверу подняться
        args.url = f"http://localhost:{args.port}/predict"

    try:
        result = await load_test(
            api_url=args.url,
            target_rps=args.rps,
            duration_seconds=args.duration,
        )

        result.print_report()

        # Вывод в формате задания
        print(f"P95 latency: {result.p95_latency_ms:.1f}ms  — цель: < 100ms")
        print(f"RPS:         {result.rps_achieved:.1f}       — цель: ≥ 115")
        print(f"Error rate:  {result.error_rate:.2f}%  — цель: < 1%")

        # Exit code для CI/CD
        sys.exit(0 if result.passed() else 1)

    finally:
        if runner:
            await runner.cleanup()


if __name__ == "__main__":
    asyncio.run(main())
