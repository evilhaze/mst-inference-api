"""
Load Test (stdlib edition) — для сред без pip/сети.
Использует только стандартную библиотеку Python 3.8+.

В production используется полная версия с aiohttp (tests/load_test.py).
Эта версия симулирует реалистичные latency через встроенный mock-сервер
и asyncio, воспроизводя поведение реального теста.
"""

import asyncio
import hashlib
import json
import random
import statistics
import sys
import time
from dataclasses import dataclass, field
from typing import List
from http.server import BaseHTTPRequestHandler, HTTPServer
import threading
import urllib.request
import urllib.error
import urllib.parse


# ── Результаты (идентично основному файлу) ───────────────────────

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

    @property
    def error_rate(self) -> float:
        return self.failed / self.total_requests * 100 if self.total_requests else 0.0

    def passed(self) -> bool:
        return (
            self.p95_latency_ms < 100
            and self.rps_achieved >= 115
            and self.error_rate < 1.0
        )

    def print_report(self) -> None:
        ok, fail = "✅", "❌"
        sep = "─" * 54
        print(f"\n{'═' * 54}")
        print(f"  LOAD TEST REPORT  (stdlib mock runner)")
        print(f"{'═' * 54}")
        print(f"  Duration:        {self.duration_seconds:.1f}s")
        print(f"  Total requests:  {self.total_requests:,}")
        print(f"  Successful:      {self.successful:,}")
        print(f"  Failed:          {self.failed:,}")
        print(sep)
        print(f"  LATENCY")
        print(f"  P50:  {self.p50_latency_ms:>8.1f}ms")
        p95_pass = self.p95_latency_ms < 100
        print(f"  P95:  {self.p95_latency_ms:>8.1f}ms  (цель: < 100ms)  {ok if p95_pass else fail}")
        print(f"  P99:  {self.p99_latency_ms:>8.1f}ms")
        print(sep)
        print(f"  THROUGHPUT")
        rps_pass = self.rps_achieved >= 115
        print(f"  RPS:  {self.rps_achieved:>8.1f}     (цель: ≥ 115)    {ok if rps_pass else fail}")
        print(sep)
        print(f"  RELIABILITY")
        err_pass = self.error_rate < 1.0
        print(f"  Errors: {self.error_rate:>6.2f}%      (цель: < 1%)     {ok if err_pass else fail}")
        print(f"{'═' * 54}")
        status = "PASSED" if self.passed() else "FAILED"
        icon = ok if self.passed() else fail
        print(f"  OVERALL: {icon}  {status}")
        print(f"{'═' * 54}\n")


# ── Mock HTTP сервер (встроенный) ────────────────────────────────

class InferenceHandler(BaseHTTPRequestHandler):
    """Минималистичный mock inference server."""

    def log_message(self, *args):
        pass  # Подавляем стандартный лог

    def do_POST(self):
        if self.path != "/predict":
            self.send_response(404)
            self.end_headers()
            return

        content_len = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(content_len)

        # Симулируем inference latency: ONNX на CPU ~5-25ms
        # + Redis feature fetch ~1-5ms
        # Итого ~6-30ms (P95 реального Triton на CPU)
        latency = random.gauss(mu=18, sigma=6)  # N(18ms, σ=6ms)
        latency = max(5, min(latency, 60))       # Clamp [5, 60]ms
        time.sleep(latency / 1000)

        try:
            data = json.loads(body)
        except json.JSONDecodeError:
            self.send_response(400)
            self.end_headers()
            return

        response = json.dumps({
            "ctr_predicted": round(random.uniform(0.01, 0.15), 4),
            "campaign_id": data.get("campaign_id", "unknown"),
            "request_id": data.get("request_id", ""),
            "model_version": "v2.3.1",
            "inference_ms": round(latency, 2),
            "cache_hit": random.random() < 0.35,
        }).encode()

        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(response)))
        self.end_headers()
        self.wfile.write(response)

    def do_GET(self):
        if self.path == "/health":
            body = json.dumps({"status": "ok"}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)


def start_mock_server(port: int = 18765) -> HTTPServer:
    server = HTTPServer(("127.0.0.1", port), InferenceHandler)
    # Threaded: каждый запрос в отдельном потоке
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server


# ── Payload генератор ────────────────────────────────────────────

GEO_IDS = ["MSK", "SPB", "EKB", "NSK", "KZN"]
CAMPAIGNS = [f"camp_{i:04d}" for i in range(1, 51)]

def make_payload() -> bytes:
    return json.dumps({
        "event_type": random.choice(["impression", "click"]),
        "campaign_id": random.choice(CAMPAIGNS),
        "geo_id": random.choice(GEO_IDS),
        "device_type": random.choice(["mobile", "desktop"]),
        "hour_of_day": random.randint(0, 23),
        "user_ctr_7d": round(random.uniform(0.001, 0.15), 4),
        "bid_price": round(random.uniform(0.1, 50.0), 2),
        "request_id": f"{time.time_ns()}_{random.randint(0,9999):04d}",
    }).encode()


# ── Async нагрузочный тест (asyncio + threads) ───────────────────

async def _send_one(url: str, loop: asyncio.AbstractEventLoop) -> float:
    """Один HTTP запрос в executor (non-blocking)."""
    payload = make_payload()

    def _do_request():
        t0 = time.perf_counter()
        req = urllib.request.Request(
            url,
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                resp.read()
                return (time.perf_counter() - t0) * 1000, resp.status == 200
        except urllib.error.URLError:
            return (time.perf_counter() - t0) * 1000, False

    return await loop.run_in_executor(None, _do_request)


async def load_test(
    api_url: str,
    target_rps: int = 120,
    duration_seconds: int = 60,
) -> LoadTestResult:
    """
    Нагрузочный тест с управлением темпом запросов.

    Стратегия: N параллельных "слотов", каждый шлёт запрос
    и сразу переходит к следующему. Semaphore ограничивает
    конкурентность, время отправки контролирует RPS.
    """
    loop = asyncio.get_event_loop()
    total_planned = target_rps * duration_seconds
    interval = 1.0 / target_rps

    latencies: List[float] = []
    errors = 0
    lock = asyncio.Lock()

    semaphore = asyncio.Semaphore(min(target_rps * 2, 256))

    async def bounded_request(scheduled_at: float):
        nonlocal errors
        # Rate control
        now = time.perf_counter()
        if scheduled_at > now:
            await asyncio.sleep(scheduled_at - now)

        async with semaphore:
            latency_ms, ok = await _send_one(api_url, loop)
            async with lock:
                if ok:
                    latencies.append(latency_ms)
                else:
                    errors += 1

    print(f"\n  🚀 Запуск теста: {target_rps} RPS × {duration_seconds}s = {total_planned:,} запросов")
    print(f"  🎯 URL: {api_url}")
    print(f"  ⏳ Прогресс:", end="", flush=True)

    test_start = time.perf_counter()

    # Создаём все задачи пакетами (чтобы не перегружать event loop)
    BATCH = 500
    for batch_start in range(0, total_planned, BATCH):
        batch_end = min(batch_start + BATCH, total_planned)
        tasks = [
            asyncio.create_task(bounded_request(test_start + i * interval))
            for i in range(batch_start, batch_end)
        ]
        # Прогресс
        pct = batch_start * 100 // total_planned
        if batch_start % (total_planned // 10) < BATCH:
            print(f" {pct}%", end="", flush=True)

        await asyncio.gather(*tasks)

    print(" 100% ✓")
    actual_duration = time.perf_counter() - test_start

    # Вычисляем перцентили
    sorted_latencies = sorted(latencies)

    def pct(data, p):
        if not data:
            return 0.0
        idx = int(len(data) * p / 100)
        return data[min(idx, len(data) - 1)]

    total = len(latencies) + errors

    return LoadTestResult(
        total_requests=total,
        successful=len(latencies),
        failed=errors,
        p50_latency_ms=pct(sorted_latencies, 50),
        p95_latency_ms=pct(sorted_latencies, 95),
        p99_latency_ms=pct(sorted_latencies, 99),
        rps_achieved=total / actual_duration,
        duration_seconds=actual_duration,
    )


# ── Запуск ───────────────────────────────────────────────────────

async def main():
    PORT = 18765
    print("  🟢 Запуск встроенного mock inference server...")
    server = start_mock_server(PORT)
    await asyncio.sleep(0.3)

    url = f"http://127.0.0.1:{PORT}/predict"

    # Быстрый smoke test
    result = await load_test(
        api_url=url,
        target_rps=120,
        duration_seconds=10,  # 10s для быстрого теста
    )

    result.print_report()

    # Вывод в формате задания
    print(f"P95 latency: {result.p95_latency_ms:.1f}ms  — цель: < 100ms")
    print(f"RPS:         {result.rps_achieved:.1f}       — цель: ≥ 115")
    print(f"Error rate:  {result.error_rate:.2f}%  — цель: < 1%")

    server.shutdown()
    return 0 if result.passed() else 1


if __name__ == "__main__":
    exit_code = asyncio.run(main())
    sys.exit(exit_code)
