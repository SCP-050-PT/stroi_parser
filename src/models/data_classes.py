"""
Классы данных: PurchaseResult, ContractResult, WinnerInfo, DailyStats
"""

from dataclasses import dataclass, asdict
from datetime import datetime
from threading import Lock
from typing import Dict, List, Optional


@dataclass
class PurchaseResult:
    """Результат поиска закупки"""

    notice_id: str
    purchase_number: str
    url: str
    title: str = ""
    publish_date: str = ""
    law_type: str = ""
    documents_url: str = ""
    notice_type: str = ""  # zk20, ea20, ea44 и т.д.


@dataclass
class ContractResult:
    """Результат поиска в Реестре контрактов"""

    reestr_number: str
    contract_url: str
    organization: str = ""
    inn: str = ""
    email: str = ""
    phone: str = ""
    address: str = ""
    region: str = ""
    status: str = ""
    publish_date: str = ""
    law_type: str = "44-ФЗ"
    contract_price: str = ""  
    contract_number: str = ""


@dataclass
class WinnerInfo:
    """Информация о победителе"""

    organization: str = ""
    inn: str = ""
    email: str = ""
    phone: str = ""
    confidence: float = 0.0
    source: str = ""  # "ai_agent", "protocol", "contract_registry"


class DailyStats:
    """Статистика за текущий день (сброс в 00:00)"""

    def __init__(self):
        self._date = datetime.now().date()
        self._today_count = 0
        self._session_count = 0
        self._lock = Lock()

    def _check_reset(self):
        """Сбрасывает счётчики если наступил новый день"""
        current_date = datetime.now().date()
        with self._lock:
            if current_date != self._date:
                self._date = current_date
                self._today_count = 0

    def add_found(self, count: int = 1):
        """Добавляет найденного победителя"""
        self._check_reset()
        with self._lock:
            self._today_count += count
            self._session_count += count

    def reset_session(self):
        """Сбрасывает счётчик за сессию"""
        with self._lock:
            self._session_count = 0

    def get_stats(self) -> Dict[str, int]:
        """Возвращает статистику"""
        self._check_reset()
        with self._lock:
            return {
                "today": self._today_count,
                "session": self._session_count,
            }
