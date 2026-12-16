"""
Фильтры для строительных тендеров.
Критические: сумма, категории работ, регионы.
"""

import re
from typing import Optional, List, Dict, Any
from dataclasses import dataclass
from loguru import logger


@dataclass
class FilterConfig:
    """Конфигурация фильтров"""

    min_price: int = 100_000  # минимальная сумма контракта
    max_price: Optional[int] = None  # максимальная сумма (None = без ограничения)
    priority_regions: List[str] = None  # приоритетные регионы
    exclude_keywords: List[str] = None  # ключевые слова для исключения
    include_keywords: List[str] = None  # ключевые слова для включения


class TenderFilter:
    """
    Фильтр строительных тендеров.
    Правила:
      1. Сумма ≥ 100 000 ₽ (микро-контракты не окупают БАЗУ)
      2. Исключить чистую поставку без монтажа
      3. Исключить проектирование / консалтинг
      4. Исключить электроэнергию / ЖКХ-услуги
      5. Оставить: строительство, ремонт, благоустройство, клининг, содержание дорог
    """

    # Ключевые слова для ИСКЛЮЧЕНИЯ (нижний регистр)
    EXCLUDE_KEYWORDS_DEFAULT = [
        # Чистая поставка без монтажа
        "поставка",
        "поставка без монтажа",
        "поставка оборудования",
        "поставка материалов",
        "поставка товаров",
        "поставка запчастей",
        "поставка без выполнения работ",
        "поставка без установки",
        # Проектирование / консалтинг
        "проектирование",
        "проектные работы",
        "разработка проектной документации",
        "разработка рабочей документации",
        "консалтинг",
        "консультационные услуги",
        "экспертиза",
        "инженерные изыскания",
        "геодезические работы",
        "геологические изыскания",
        "экологические изыскания",
        # Электроэнергия / ЖКХ-услуги
        "электроэнергия",
        "теплоснабжение",
        "водоснабжение",
        "водоотведение",
        "газоснабжение",
        "коммунальные услуги",
        "жкх",
        "жилищно-коммунальные",
        "вывоз мусора",
        "утилизация отходов",
        "обращение с отходами",
        "дератизация",
        "дезинсекция",
        "дезинфекция",
    ]

    # Ключевые слова для ВКЛЮЧЕНИЯ (нижний регистр) — хотя бы одно должно быть
    INCLUDE_KEYWORDS_DEFAULT = [
        # Строительство
        "строительство",
        "строительно-монтажные работы",
        "смр",
        "возведение",
        "возведение здания",
        "возведение сооружения",
        "строительство здания",
        "строительство сооружения",
        "строительство объекта",
        "строительство инженерных сетей",
        # Ремонт
        "ремонт",
        "капитальный ремонт",
        "текущий ремонт",
        "ремонт здания",
        "ремонт помещений",
        "ремонт фасада",
        "ремонт кровли",
        "ремонт инженерных систем",
        "реконструкция",
        "реставрация",
        "модернизация",
        # Благоустройство
        "благоустройство",
        "благоустройство территории",
        "благоустройство прилегающей территории",
        "ландшафтные работы",
        "озеленение",
        "освещение территории",
        # Клининг
        "клининг",
        "уборка",
        "уборка помещений",
        "уборка территории",
        "мойка окон",
        "мойка фасада",
        "очистка фасада",
        # Содержание дорог
        "содержание дорог",
        "содержание автомобильных дорог",
        "зимнее содержание дорог",
        "летнее содержание дорог",
        "уборка снега",
        "посыпка дорог",
        "покос травы",
        "ремонт дорог",
        "яремонт дорожного полотна",
    ]

    # Регионы-приоритеты (по умолчанию пусто — все регионы)
    PRIORITY_REGIONS_DEFAULT = []

    def __init__(self, config: Optional[FilterConfig] = None):
        self.config = config or FilterConfig()
        self.exclude_keywords = [
            kw.lower()
            for kw in (self.config.exclude_keywords or self.EXCLUDE_KEYWORDS_DEFAULT)
        ]
        self.include_keywords = [
            kw.lower()
            for kw in (self.config.include_keywords or self.INCLUDE_KEYWORDS_DEFAULT)
        ]
        self.priority_regions = (
            self.config.priority_regions or self.PRIORITY_REGIONS_DEFAULT
        )

    def _normalize_text(self, text: str) -> str:
        """Нормализует текст для поиска ключевых слов"""
        if not text:
            return ""
        # Убираем лишние пробелы, приводим к нижнему регистру
        text = text.lower()
        text = re.sub(r"\s+", " ", text)
        # Убираем пунктуацию (кроме дефиса)
        text = re.sub(r"[^\w\s\-]", " ", text)
        return text.strip()

    def filter_by_price(self, price: Optional[float]) -> tuple[bool, str]:
        """
        Фильтр по сумме контракта.
        Returns: (passes, reason)
        """
        if price is None:
            return True, "цена не указана"

        if price < self.config.min_price:
            return False, f"сумма {price:,.0f} ₽ < минимума {self.config.min_price:,} ₽"

        if self.config.max_price and price > self.config.max_price:
            return (
                False,
                f"сумма {price:,.0f} ₽ > максимума {self.config.max_price:,} ₽",
            )

        return True, f"сумма {price:,.0f} ₽ проходит"

    def filter_by_keywords(self, title: str, description: str = "") -> tuple[bool, str]:
        """
        Фильтр по ключевым словам.
        Исключает — если найдено слово из exclude.
        Включает — если найдено хотя бы одно слово из include (или include пуст).
        Returns: (passes, reason)
        """
        text = self._normalize_text(f"{title} {description}")

        # 1. Проверяем исключения
        for keyword in self.exclude_keywords:
            if keyword in text:
                return False, f"исключено по ключевому слову: '{keyword}'"

        # 2. Проверяем включения (если список не пуст)
        if self.include_keywords:
            found_include = False
            for keyword in self.include_keywords:
                if keyword in text:
                    found_include = True
                    break

            if not found_include:
                return False, "не найдено ключевых слов для включения"

        return True, "ключевые слова проходят"

    def filter_by_region(self, region: Optional[str]) -> tuple[bool, str, bool]:
        """
        Фильтр по региону.
        Returns: (passes, reason, is_priority)
        """
        if not region or not self.priority_regions:
            return True, "регион не фильтруется", False

        region_lower = region.lower()

        for pr in self.priority_regions:
            if pr.lower() in region_lower:
                return True, f"приоритетный регион: {region}", True

        return True, f"регион {region} (не приоритетный)", False

    def apply_all(self, **kwargs) -> tuple[bool, Dict[str, Any]]:
        """
        Применяет ВСЕ фильтры.
        kwargs: price, title, description, region, publish_date, etc.

        Returns: (passes, details)
            passes — True если прошёл все фильтры
            details — словарь с результатами каждого фильтра
        """
        details = {
            "price": {"passes": True, "reason": "не проверялось"},
            "keywords": {"passes": True, "reason": "не проверялось"},
            "region": {"passes": True, "reason": "не проверялось", "priority": False},
            "overall": {"passes": True, "reason": "все фильтры пройдены"},
        }

        # 1. Фильтр по цене
        price = kwargs.get("price")
        passes, reason = self.filter_by_price(price)
        details["price"] = {"passes": passes, "reason": reason}
        if not passes:
            details["overall"] = {"passes": False, "reason": reason}
            return False, details

        # 2. Фильтр по ключевым словам
        title = kwargs.get("title", "")
        description = kwargs.get("description", "")
        passes, reason = self.filter_by_keywords(title, description)
        details["keywords"] = {"passes": passes, "reason": reason}
        if not passes:
            details["overall"] = {"passes": False, "reason": reason}
            return False, details

        # 3. Фильтр по региону
        region = kwargs.get("region")
        passes, reason, is_priority = self.filter_by_region(region)
        details["region"] = {
            "passes": passes,
            "reason": reason,
            "priority": is_priority,
        }
        if not passes:
            details["overall"] = {"passes": False, "reason": reason}
            return False, details

        return True, details

    def log_filter_result(self, identifier: str, passes: bool, details: Dict[str, Any]):
        """Логирует результат фильтрации"""
        status = "✅ ПРОХОДИТ" if passes else "❌ ОТБРОШЕНО"
        logger.info(f"   {status} | {identifier}")
        for key, value in details.items():
            if key != "overall":
                icon = "✅" if value.get("passes") else "❌"
                logger.info(f"      {icon} {key}: {value['reason']}")


# === ГЛОБАЛЬНЫЙ ЭКЗЕМПЛЯР ===
_default_filter = None


def get_default_filter() -> TenderFilter:
    """Возвращает глобальный фильтр по умолчанию"""
    global _default_filter
    if _default_filter is None:
        _default_filter = TenderFilter()
    return _default_filter


def reset_filter(config: Optional[FilterConfig] = None):
    """Сбрасывает/пересоздаёт глобальный фильтр"""
    global _default_filter
    _default_filter = TenderFilter(config) if config else TenderFilter()
