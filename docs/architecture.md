# Production Architecture: Real-Time Inference на потоке событий

**Автор:** Senior Platform Engineer  
**Версия:** 1.0  
**Дата:** 2026-03-29  
**Статус:** Production-ready  

---

## 1. Поток данных

```
Событие (клик/показ)
       │
       ▼
  [Apache Kafka]          ← Брокер сообщений: гарантированная доставка,
       │                    партицирование по campaign_id, replay при отказе
       ▼
  [Flink Processor]       ← Stream-процессинг: обогащает событие фичами
       │                    из Feature Store за < 5ms, stateful aggregations
       ▼
  [Feature Store]         ← Redis Cluster (hot) + PostgreSQL (cold):
       │                    единый контракт на фичи между training и serving
       ▼
  [Triton Inference]      ← NVIDIA Triton Server: батчинг запросов,
       │                    dynamic batching, ONNX runtime, GPU/CPU fallback
       ▼
  Предсказание
       │
       ▼
  [Redis Pub/Sub]         ← Публикация результата подписчикам (ad-server,
                            bidder) с latency < 2ms; fire-and-forget семантика
```

---

## 2. Feature Store

| Признак | Частота обновления | Хранилище | Почему |
|---|---|---|---|
| CTR по гео за 7 дней | Раз в 15 минут | **Redis Cluster** (TTL 24h) + **ClickHouse** (source of truth) | Redis даёт O(1) read < 1ms; ClickHouse пересчитывает агрегат по расписанию через Flink job |
| Статус кампании (активна/пауза) | Real-time (< 1s) | **Redis Cluster** (pub/sub invalidation) | Статус меняется нечасто, но критично мгновенно — write-through cache с invalidation по Kafka-событию |
| Сезонный коэффициент по часу | Раз в сутки | **Redis** (simple key-value, TTL 25h) | Статичная lookup-таблица 24 значения — нет смысла в тяжёлом хранилище; ребилд по крону |

---

## 3. Модель в продакшене

### Online inference vs Batch predictions

**Выбор: настоящий online инференс через Triton Inference Server.**

Причина: batch предсказания раз в N минут — это latency N×60 секунд на принятие решения. В RTB (real-time bidding) окно ответа — 100ms. Batch неприменим. Triton поддерживает dynamic batching: копит запросы 1–5ms, формирует micro-batch, снижает стоимость GPU-инференса без ухудшения latency одиночного запроса.

### Rollback стратегия

1. **Canary deployment** через Kubernetes: новая модель получает 5% трафика.
2. **Автоматический rollback**: Prometheus алерт на `ctr_predicted_vs_actual_deviation > 0.15` за 10-минутное окно → Argo Rollouts откатывает deployment автоматически без ручного вмешательства.
3. **Model registry**: MLflow хранит версии с тегами `staging / production / deprecated`. Rollback = смена тега + перезапуск Triton с новым model_version в config.
4. **Shadow mode**: новая модель может работать в shadow (предсказывает, но не влияет на serving) до получения достаточной статистики.

### Расчёт реплик для 115 RPS при latency < 100ms

```
Дано:
  - Один инференс на CPU: ~20ms (ONNX, sklearn-grade модель)
  - Overhead сети + feature fetch: ~15ms
  - Итого: ~35ms per request

Пропускная способность 1 реплики:
  1000ms / 35ms = ~28 RPS (без параллелизма)
  
  С async workers (uvicorn + 4 workers):
  28 × 4 = ~112 RPS на реплику

Для 115 RPS с запасом × 2 на отказоустойчивость:
  → Минимум 2 реплики, рекомендуется 3
  → HPA (Horizontal Pod Autoscaler): min=2, max=10, target CPU=60%

При GPU (T4):
  - Инференс < 5ms, Triton dynamic batching
  - 1 GPU реплика держит 500+ RPS
  → 2 GPU реплики с запасом
```

---

## 4. Три сценария отказа

### 4.1 Модель перестала отвечать

**Первые 5 минут:**

1. **0:00–0:30** — PagerDuty алерт уже сработал (health-check каждые 10s). Дежурный видит: `model_server_error_rate > 5%`.
2. **0:30–1:30** — Kubernetes liveness probe перезапускает pod автоматически (restartPolicy: Always). Проверить `kubectl get pods -n inference` — если `CrashLoopBackOff`, смотреть `kubectl logs`.
3. **1:30–3:00** — Если автоперезапуск не помог: переключить трафик на **fallback-сервис** (правило в Nginx/Envoy: `upstream model_server { backup fallback_server; }`). Fallback возвращает `default_ctr = 0.02` (медиана по историческим данным) — бизнес продолжает работать.
4. **3:00–5:00** — Rollback к предыдущей версии через `kubectl rollout undo deployment/model-server`. Уведомить команду в Slack `#incidents`.

### 4.2 CTR упал на 50% после деплоя новой модели

**Первые три шага:**

1. **Немедленно**: Argo Rollouts → `kubectl argo rollouts abort rollout/model-server` → 100% трафика на старую версию. Не ждать post-mortem — сначала стабилизировать прод.
2. **Диагностика (параллельно)**: Сравнить распределения `feature_drift` в Grafana — проверить, не изменилась ли схема входных данных (новые null-поля, другой encoding категорий). Проверить `model_input_schema_version` в хедерах запросов.
3. **Root cause**: Запустить offline evaluation новой модели на последних 24h продакшн-данных. Если метрики сошлись с offline — проблема в feature pipeline (train/serve skew). Если нет — проблема в самой модели (overfit, data leakage). Зафиксировать в Confluence, открыть `P1` тикет.

### 4.3 Feature Store вернул null для 30% запросов

**Fallback-стратегия (многоуровневая):**

```python
# Приоритет 1: Redis (hot cache)
value = redis.get(key)

# Приоритет 2: Local in-process cache (LRU, TTL=60s)
if value is None:
    value = local_lru_cache.get(key)

# Приоритет 3: PostgreSQL (cold store)
if value is None:
    value = postgres.query(f"SELECT value FROM features WHERE key='{key}'")

# Приоритет 4: Feature defaults (статичные значения из конфига)
if value is None:
    value = FEATURE_DEFAULTS.get(feature_name)
    metrics.increment("feature_store.fallback_to_default")

# Приоритет 5: Reject с graceful degradation
if value is None:
    return {"prediction": DEFAULT_CTR, "confidence": "low", "fallback": True}
```

Одновременно: алерт в Prometheus `feature_null_rate > 10%` → автоматическое переключение Redis read на replica (если проблема в primary). DBA уведомлён через PagerDuty.

---

## 5. Инфраструктура и безопасность

| Компонент | Технология | Замечание |
|---|---|---|
| Оркестрация | Kubernetes (EKS/GKE) | Namespace isolation, RBAC |
| Service mesh | Istio | mTLS между сервисами, circuit breaker |
| Secrets | HashiCorp Vault | Ротация credentials, no secrets в env vars |
| Observability | Prometheus + Grafana + Jaeger | RED metrics + distributed tracing |
| CI/CD | GitHub Actions + Argo CD | GitOps, никаких ручных деплоев в прод |
| Rate limiting | Envoy + Redis | 1000 RPS per client, защита от abuse |
| Model versioning | MLflow Model Registry | Audit trail всех версий |

---

*Документ не превышает 2 страниц в формате A4 при стандартных полях.*
