# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [1.0.0] - 2026-03-29

### Added

- Real-time CTR inference API on FastAPI with Pydantic request/response schemas.
- Redis-backed prediction cache (cache-aside pattern) with configurable TTL and graceful degradation.
- `/health` endpoint compatible with Kubernetes liveness/readiness probes (healthy/degraded/unhealthy).
- `/ready` endpoint as a dedicated Kubernetes readiness probe.
- Load test suite for performance benchmarking under concurrent traffic.
- CI/CD pipeline with 7 jobs (lint, test, build, security scan, deploy staging, integration tests, deploy production).
- Docker multi-stage build for minimal production image.
- Kubernetes manifests: Deployment, HPA, PDB, NetworkPolicy.
- Helm chart (`deploy/helm/mst-inference/`) with values for staging and production environments.
- Prometheus metrics via `prometheus-fastapi-instrumentator`: `predict_requests_total`, `predict_latency_seconds`, `model_info` gauge.
- Grafana dashboard (`deploy/grafana/`) with panels for request rate, P95 latency, cache hit rate, error rate, and model version.
- Pre-commit hooks for code quality enforcement.

[Unreleased]: https://github.com/mst-team/mst-inference-api/compare/v1.0.0...HEAD
[1.0.0]: https://github.com/mst-team/mst-inference-api/releases/tag/v1.0.0
