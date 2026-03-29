"""
Model loader — абстракция над ONNX runtime / sklearn / custom.

В production: загружает ONNX модель через onnxruntime.InferenceSession.
В тестах: возвращает DummyModel без файловых зависимостей.
"""

import logging
import os
from typing import Any, Protocol

import numpy as np

logger = logging.getLogger(__name__)


# ── Интерфейс модели (Protocol = duck typing с подсказками типов) ─────────────

class ModelProtocol(Protocol):
    def predict(self, features: dict) -> dict: ...
    def health_check(self) -> bool: ...


# ── ONNX модель (production) ─────────────────────────────────────────────────

class ONNXModel:
    """
    Обёртка над ONNX Runtime InferenceSession.

    Ожидает модель с одним input 'features' (float32 вектор)
    и одним output 'ctr_predicted' (float32 скаляр).
    """

    FEATURE_NAMES = [
        "hour_of_day", "day_of_week", "user_ctr_7d",
        "campaign_budget_remaining", "bid_price",
    ]

    def __init__(self, model_path: str):
        try:
            import onnxruntime as ort
        except ImportError:
            raise ImportError("onnxruntime required: pip install onnxruntime")

        logger.info("Loading ONNX model from %s", model_path)
        self._session = ort.InferenceSession(
            model_path,
            providers=["CUDAExecutionProvider", "CPUExecutionProvider"],
        )
        self._input_name = self._session.get_inputs()[0].name
        logger.info("Model loaded. Provider: %s", self._session.get_providers())

    def predict(self, features: dict) -> dict:
        vector = np.array(
            [[features.get(f, 0.0) for f in self.FEATURE_NAMES]],
            dtype=np.float32,
        )
        outputs = self._session.run(None, {self._input_name: vector})
        ctr = float(outputs[0][0])
        return {
            "ctr_predicted": round(max(0.0, min(1.0, ctr)), 4),
            "model_version": "onnx-v1",
        }

    def health_check(self) -> bool:
        try:
            dummy = {f: 0.0 for f in self.FEATURE_NAMES}
            self.predict(dummy)
            return True
        except Exception:
            return False


# ── Dummy модель (тесты / demo) ───────────────────────────────────────────────

class DummyModel:
    """Детерминированная заглушка для тестов и локального запуска без .onnx файла."""

    VERSION = "dummy-v1"

    def predict(self, features: dict) -> dict:
        hour = features.get("hour_of_day", 12)
        ctr_base = features.get("user_ctr_7d", 0.05)
        # Простая линейная формула — предсказуемая для тестов
        ctr = round(ctr_base * (1.0 + 0.3 * (9 <= hour <= 21)), 4)
        return {
            "ctr_predicted": max(0.0, min(1.0, ctr)),
            "model_version": self.VERSION,
            "inference_ms": 0.1,
        }

    def health_check(self) -> bool:
        return True


# ── Фабрика ───────────────────────────────────────────────────────────────────

def load_model(model_path: str) -> ModelProtocol:
    """
    Загружает модель по пути.
    Если файл не найден — возвращает DummyModel (удобно для dev/staging без артефакта).
    """
    if not os.path.exists(model_path):
        logger.warning(
            "Model file not found at '%s'. Using DummyModel. "
            "Set MODEL_PATH env var to load a real ONNX model.",
            model_path,
        )
        return DummyModel()

    return ONNXModel(model_path)
