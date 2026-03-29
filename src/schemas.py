"""
Pydantic-схемы запросов и ответов для MST Inference API.
"""

from typing import Any, Dict, Literal, Optional

from pydantic import BaseModel, Field


class PredictRequest(BaseModel):
    campaign_id: str = Field(..., example="camp_0001", description="ID рекламной кампании")
    geo_id: str = Field(..., example="MSK", description="Гео-регион пользователя")
    device_type: str = Field(..., example="mobile", description="Тип устройства")
    hour_of_day: int = Field(..., ge=0, le=23, example=14, description="Час дня (0-23)")
    day_of_week: int = Field(..., ge=0, le=6, example=2, description="День недели (0=Пн, 6=Вс)")
    user_ctr_7d: float = Field(..., ge=0.0, le=1.0, example=0.042, description="CTR пользователя за 7 дней")
    bid_price: float = Field(..., gt=0, example=1.25, description="Ставка (bid) в условных единицах")

    model_config = {"json_schema_extra": {"examples": [
        {
            "campaign_id": "camp_0001",
            "geo_id": "MSK",
            "device_type": "mobile",
            "hour_of_day": 14,
            "day_of_week": 2,
            "user_ctr_7d": 0.042,
            "bid_price": 1.25,
        }
    ]}}


class PredictResponse(BaseModel):
    ctr_predicted: float = Field(..., example=0.0732, description="Предсказанный CTR")
    cache_hit: bool = Field(..., example=False, description="Результат взят из кэша")
    model_version: str = Field(..., example="v2.3.1", description="Версия модели")
    inference_ms: Optional[float] = Field(None, example=12.4, description="Время инференса (мс)")


class HealthResponse(BaseModel):
    status: Literal["healthy", "degraded", "unhealthy"] = Field(..., example="healthy")
    checks: Dict[str, Any] = Field(..., example={"redis": "ok", "model": "ok"})
    cache: Dict[str, Any] = Field(..., example={"hits": 120, "misses": 30, "cache_hit_rate": 0.8})
    config: Dict[str, Any] = Field(..., example={"ttl_seconds": 300, "key_prefix": "mst:pred"})
