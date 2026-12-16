"""
Инициализация модуля src
v3.2 — обновлённый email-отправщик
"""
from src.models.data_classes import (
    DailyStats,
    ContractResult,
    PurchaseResult,
    WinnerInfo,
)
from src.stroi_excel_manager import StroiExcelManager
from src.stroi_cache import StroiCache
from src.stroi_email_sender import send_email, get_stats as get_email_stats

create_stroi_parser = None

__all__ = [
    # Классы данных
    "DailyStats",
    "ContractResult",
    "PurchaseResult",
    "WinnerInfo",
    # Менеджеры
    "StroiExcelManager",
    "StroiCache",
    # Email
    "send_email",
    "get_email_stats",
]
