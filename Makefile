# =============================================================================
# Makefile — MST Inference API
# Все частые команды в одном месте.
# =============================================================================

.PHONY: help install lint test test-cov load-test docker-build docker-up docker-down clean

# Цвета
BOLD  := \033[1m
RESET := \033[0m
GREEN := \033[32m
RED   := \033[31m

help: ## Показать этот help
	@grep -E '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) \
		| awk 'BEGIN {FS = ":.*?## "}; {printf "  $(BOLD)%-20s$(RESET) %s\n", $$1, $$2}'

# ── Установка ─────────────────────────────────────────────────────────────────

install: ## Установить dev-зависимости + pre-commit hooks
	pip install -r requirements-dev.txt
	pre-commit install
	@echo "$(GREEN)✓ Done$(RESET)"

# ── Качество кода ─────────────────────────────────────────────────────────────

lint: ## Запустить ruff + mypy
	ruff check src/ tests/
	ruff format --check src/ tests/
	mypy src/ --ignore-missing-imports
	@echo "$(GREEN)✓ Lint passed$(RESET)"

format: ## Автоисправление форматирования
	ruff check --fix src/ tests/
	ruff format src/ tests/

security: ## SAST + dependency audit
	bandit -r src/ -ll -ii
	pip-audit -r requirements.txt
	@echo "$(GREEN)✓ Security scan passed$(RESET)"

# ── Тесты ─────────────────────────────────────────────────────────────────────

test: ## Запустить все тесты
	pytest tests/ -v --tb=short

test-unit: ## Только unit тесты (быстро)
	pytest tests/ -m unit -v --tb=short

test-integration: ## Только integration тесты (требует Redis)
	pytest tests/ -m integration -v --tb=short

test-cov: ## Тесты с отчётом покрытия
	pytest tests/ \
		--cov=src \
		--cov-report=html:htmlcov \
		--cov-report=term-missing \
		--cov-fail-under=80 \
		-v
	@echo "$(GREEN)Coverage report: htmlcov/index.html$(RESET)"

load-test: ## Нагрузочный тест (требует запущенного API)
	python tests/load_test.py --url http://localhost:8000/predict --rps 120 --duration 60

load-test-mock: ## Нагрузочный тест со встроенным mock-сервером
	python tests/load_test.py --mock --rps 120 --duration 30

# ── Docker ────────────────────────────────────────────────────────────────────

docker-build: ## Собрать Docker образ
	docker build -t mst-inference-api:local .

docker-up: ## Поднять стек (api + redis)
	docker compose up -d
	@echo "$(GREEN)✓ API: http://localhost:8000$(RESET)"
	@echo "$(GREEN)✓ Health: http://localhost:8000/health$(RESET)"

docker-up-monitoring: ## Поднять стек + Prometheus + Grafana
	docker compose --profile monitoring up -d
	@echo "$(GREEN)✓ Grafana: http://localhost:3000 (admin/changeme)$(RESET)"

docker-test: ## Запустить тесты в Docker
	docker compose --profile test run --rm tests

docker-down: ## Остановить всё
	docker compose --profile monitoring down

docker-logs: ## Логи API
	docker compose logs -f api

# ── Dev ───────────────────────────────────────────────────────────────────────

dev: ## Запустить API локально с hot-reload
	uvicorn src.main:app --reload --port 8000 --log-level debug

health: ## Проверить /health локально
	curl -s http://localhost:8000/health | python3 -m json.tool

# ── CI pipeline (локальная симуляция) ────────────────────────────────────────

ci: lint security test ## Запустить полный CI pipeline локально
	@echo "$(GREEN)$(BOLD)✓ CI pipeline passed$(RESET)"

# ── Утилиты ───────────────────────────────────────────────────────────────────

clean: ## Удалить кэши и артефакты
	find . -type d -name __pycache__ -exec rm -rf {} + 2>/dev/null || true
	find . -type f -name "*.pyc" -delete
	rm -rf .pytest_cache .mypy_cache .ruff_cache htmlcov coverage.xml

gen-api-key: ## Сгенерировать безопасный API ключ
	@python3 -c "import secrets; print(secrets.token_hex(32))"
