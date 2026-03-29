"""
Pytest conftest.py — глобальные настройки и shared fixtures.
"""

import os
import sys

# Гарантируем что src/ в PYTHONPATH при запуске из корня проекта
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

# Отключаем реальные сетевые вызовы в unit тестах (если socket установлен)
# В integration тестах переопределяется через фикстуры
