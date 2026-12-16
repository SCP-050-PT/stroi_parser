#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
rate_limiter.py — Умные задержки и защита от блокировки.
Версия: 2026-06-29

Контролирует скорость отправки, чтобы почтовые сервисы не забанили сервер.

Возможности:
  - Лимиты по доменам (корп. медленнее, крупные провайдеры — средне)
  - Адаптивная задержка (днём/ночью разная скорость)
  - Автопауза при rate limit от сервера
  - Блокировка домена при серии bounce'ей
  - Глобальный лимит писем/час
"""

import time
import random
import threading
from datetime import datetime, timedelta
from typing import Tuple, Optional, Dict, Any

from src.utils.email_db import get_db

# =============================================================================
# КОНФИГУРАЦИЯ
# =============================================================================

# Базовые задержки по категориям доменов (секунды: min, max)
DELAY_CONFIG = {
    "corp": {  # Корпоративные домены — самые чувствительные
        "min": 12.0,
        "max": 25.0,
        "burst": 3,  # сколько писем подряд без задержки
    },
    "big_provider": {  # Gmail, Mail.ru, Yandex — средняя чувствительность
        "min": 5.0,
        "max": 12.0,
        "burst": 5,
    },
    "default": {  # Остальные
        "min": 8.0,
        "max": 18.0,
        "burst": 4,
    },
}

# Категории доменов
CORP_DOMAINS = frozenset(
    {
        "mrsk-cp.ru",
        "mrsk-ural.ru",
        "mrsk-sib.ru",
        "mrsk-volga.ru",
        "antstroy.su",
        "isk-budmar.ru",
        "leto45.ru",
        "transmed.org",
        "pepsico.com",
        "sovcombank.ru",
        "russianpost.ru",
        "technoavia.ru",
        "t-mtech.ru",
        "sport-print.ru",
        "sprut.primorye.ru",
        "inmessage.ru",
        "primorye.ru",
        "omsk.tech",
    }
)

BIG_PROVIDERS = frozenset(
    {
        "mail.ru",
        "yandex.ru",
        "gmail.com",
        "outlook.com",
        "hotmail.com",
        "live.com",
        "yahoo.com",
        "rambler.ru",
        "bk.ru",
        "list.ru",
        "inbox.ru",
        "icloud.com",
        "me.com",
        "mac.com",
    }
)

# Адаптивные задержки по времени суток (множитель к базовой задержке)
TIME_MULTIPLIERS = {
    "night": {  # 23:00 - 07:00 — можно быстрее
        "start": 23,
        "end": 7,
        "multiplier": 0.8,
    },
    "morning": {  # 07:00 - 12:00 — пик, медленнее
        "start": 7,
        "end": 12,
        "multiplier": 1.2,
    },
    "day": {  # 12:00 - 18:00 — обычный режим
        "start": 12,
        "end": 18,
        "multiplier": 1.0,
    },
    "evening": {  # 18:00 - 23:00 — пик, медленнее
        "start": 18,
        "end": 23,
        "multiplier": 1.15,
    },
}

# Автопауза при rate limit
RATE_LIMIT_PAUSE_SECONDS = 300  # 5 минут
RATE_LIMIT_BACKOFF_MULTIPLIER = 2.0  # каждая следующая пауза ×2
MAX_RATE_LIMIT_PAUSE = 3600  # максимум 1 час

# Блокировка домена
DOMAIN_BLOCK_BOUNCE_THRESHOLD = 5  # 5 bounce подряд = блокировка
DOMAIN_BLOCK_HOURS = 1  # блокировать на 1 час

# Глобальный лимит
GLOBAL_HOURLY_LIMIT = 200  # макс. писем в час

# =============================================================================
# КЛАСС RATE LIMITER
# =============================================================================


class RateLimiter:
    """
    Умный rate limiter для email-рассылок.
    Потокобезопасен (threading.Lock).
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._last_send = {}  # domain -> timestamp последней отправки
        self._domain_burst = {}  # domain -> сколько подряд без задержки
        self._rate_limit_count = {}  # domain -> сколько раз подряд rate limit
        self._global_sent = []  # список timestamp'ов отправок (для лимита/час)
        self._paused_until = {}  # domain -> datetime до которого пауза

    # =====================================================================
    # ОПРЕДЕЛЕНИЕ КАТЕГОРИИ ДОМЕНА
    # =====================================================================

    def _get_domain_category(self, domain: str) -> str:
        """Определяет категорию домена."""
        domain = domain.lower().strip()
        if any(domain.endswith(d) for d in CORP_DOMAINS):
            return "corp"
        if any(domain.endswith(d) for d in BIG_PROVIDERS):
            return "big_provider"
        return "default"

    # =====================================================================
    # ВРЕМЕННОЙ МНОЖИТЕЛЬ
    # =====================================================================

    def _get_time_multiplier(self) -> float:
        """Возвращает множитель задержки в зависимости от времени суток."""
        now = datetime.now()
        hour = now.hour

        for period, cfg in TIME_MULTIPLIERS.items():
            start, end = cfg["start"], cfg["end"]
            if start <= end:
                if start <= hour < end:
                    return cfg["multiplier"]
            else:  # ночной период (переход через полночь)
                if hour >= start or hour < end:
                    return cfg["multiplier"]
        return 1.0

    # =====================================================================
    # РАСЧЁТ ЗАДЕРЖКИ
    # =====================================================================

    def get_delay(self, email: str, respect_burst: bool = True) -> float:
        """
        Рассчитывает задержку перед отправкой на этот email.
        Возвращает: секунды (float), которые нужно подождать.
        """
        domain = email.split("@")[1].lower().strip() if "@" in email else ""

        with self._lock:
            # 1. Проверка паузы (rate limit)
            if domain in self._paused_until:
                if datetime.now() < self._paused_until[domain]:
                    remaining = (
                        self._paused_until[domain] - datetime.now()
                    ).total_seconds()
                    return max(remaining, 1.0)
                else:
                    del self._paused_until[domain]

            # 2. Проверка блокировки домена
            db = get_db()
            is_blocked, blocked_until = db.is_domain_blocked(domain)
            if is_blocked:
                remaining = (
                    datetime.fromisoformat(blocked_until) - datetime.now()
                ).total_seconds()
                return max(remaining, 1.0)

            # 3. Базовая задержка по категории
            category = self._get_domain_category(domain)
            cfg = DELAY_CONFIG[category]
            base_delay = random.uniform(cfg["min"], cfg["max"])

            # 4. Временной множитель
            time_mult = self._get_time_multiplier()
            delay = base_delay * time_mult

            # 5. Burst-режим (первые N писем быстрее)
            if respect_burst:
                burst_count = self._domain_burst.get(domain, 0)
                if burst_count < cfg["burst"]:
                    delay *= 0.5  # в 2 раза быстрее для burst
                    self._domain_burst[domain] = burst_count + 1
                else:
                    self._domain_burst[domain] = 0  # сброс burst

            # 6. Проверка интервала с последней отправки
            now = time.time()
            if domain in self._last_send:
                elapsed = now - self._last_send[domain]
                if elapsed < delay:
                    delay = delay - elapsed  # ждём остаток

            self._last_send[domain] = now + delay
            return delay

    # =====================================================================
    # ГЛОБАЛЬНЫЙ ЛИМИТ
    # =====================================================================

    def check_global_limit(self) -> Tuple[bool, float]:
        """
        Проверяет, не превышен ли глобальный лимит писем/час.
        Возвращает: (can_send: bool, wait_seconds: float)
        """
        with self._lock:
            now = time.time()
            hour_ago = now - 3600

            # Очищаем старые записи
            self._global_sent = [ts for ts in self._global_sent if ts > hour_ago]

            if len(self._global_sent) < GLOBAL_HOURLY_LIMIT:
                return True, 0.0

            # Лимит превышен — сколько ждать
            oldest = min(self._global_sent)
            wait = 3600 - (now - oldest) + 1  # +1 сек запас
            return False, max(wait, 1.0)

    def record_send(self, email: str) -> None:
        """Записывает факт отправки для учёта лимитов."""
        with self._lock:
            self._global_sent.append(time.time())

    # =====================================================================
    # АВТОПАУЗА ПРИ RATE LIMIT
    # =====================================================================

    def handle_rate_limit(self, email: str, error_message: str = None) -> float:
        """
        Вызывается при получении rate limit от сервера.
        Увеличивает паузу для домена и возвращает время ожидания.
        """
        domain = email.split("@")[1].lower().strip() if "@" in email else ""

        with self._lock:
            count = self._rate_limit_count.get(domain, 0) + 1
            self._rate_limit_count[domain] = count

            # Экспоненциальная задержка: 5мин, 10мин, 20мин, 40мин, 60мин (max)
            pause = min(
                RATE_LIMIT_PAUSE_SECONDS
                * (RATE_LIMIT_BACKOFF_MULTIPLIER ** (count - 1)),
                MAX_RATE_LIMIT_PAUSE,
            )

            until = datetime.now() + timedelta(seconds=pause)
            self._paused_until[domain] = until

            return pause

    def reset_rate_limit(self, email: str) -> None:
        """Сбрасывает счётчик rate limit после успешной отправки."""
        domain = email.split("@")[1].lower().strip() if "@" in email else ""
        with self._lock:
            if domain in self._rate_limit_count:
                del self._rate_limit_count[domain]
            if domain in self._paused_until:
                del self._paused_until[domain]

    # =====================================================================
    # БЛОКИРОВКА ДОМЕНА
    # =====================================================================

    def handle_bounce(self, email: str, is_hard: bool = True) -> bool:
        """
        Вызывается при bounce. Возвращает True, если домен заблокирован.
        """
        domain = email.split("@")[1].lower().strip() if "@" in email else ""
        db = get_db()

        # Обновляем статистику домена
        db.update_domain_stats(domain, bounce=True, is_hard=is_hard)

        # Проверяем, не пора ли блокировать
        stats = db.get_domain_stats(domain)
        consecutive = stats.get("consecutive_bounces", 0)

        if consecutive >= DOMAIN_BLOCK_BOUNCE_THRESHOLD:
            db.block_domain(domain, hours=DOMAIN_BLOCK_HOURS)
            return True
        return False

    def is_domain_blocked(self, email: str) -> Tuple[bool, Optional[str]]:
        """Проверяет, заблокирован ли домен."""
        domain = email.split("@")[1].lower().strip() if "@" in email else ""
        db = get_db()
        return db.is_domain_blocked(domain)

    # =====================================================================
    # СТАТИСТИКА
    # =====================================================================

    def get_stats(self) -> Dict[str, Any]:
        """Возвращает текущую статистику rate limiter'а."""
        with self._lock:
            now = time.time()
            hour_ago = now - 3600
            recent_sends = [ts for ts in self._global_sent if ts > hour_ago]

            return {
                "hourly_sent": len(recent_sends),
                "hourly_limit": GLOBAL_HOURLY_LIMIT,
                "paused_domains": len(self._paused_until),
                "rate_limited_domains": len(self._rate_limit_count),
                "domain_burst_active": len(self._domain_burst),
            }


# =============================================================================
# УДОБНЫЕ ФУНКЦИИ (singleton)
# =============================================================================

_limiter = None
_limiter_lock = threading.Lock()


def get_limiter() -> RateLimiter:
    """Возвращает singleton-экземпляр rate limiter'а."""
    global _limiter
    if _limiter is None:
        with _limiter_lock:
            if _limiter is None:
                _limiter = RateLimiter()
    return _limiter


def get_delay(email: str) -> float:
    """Быстрая функция: сколько ждать перед отправкой."""
    limiter = get_limiter()
    return limiter.get_delay(email)


def wait_before_send(email: str) -> None:
    """Ждёт необходимое время перед отправкой."""
    delay = get_delay(email)
    if delay > 0:
        time.sleep(delay)


def check_and_wait(email: str) -> Tuple[bool, str]:
    """
    Полная проверка перед отправкой.
    Возвращает: (can_send: bool, message: str)
    """
    limiter = get_limiter()

    # 1. Глобальный лимит
    can_send, wait = limiter.check_global_limit()
    if not can_send:
        return (
            False,
            f"Глобальный лимит {GLOBAL_HOURLY_LIMIT} писем/час превышен. Ждать {wait:.0f}с",
        )

    # 2. Блокировка домена
    is_blocked, blocked_until = limiter.is_domain_blocked(email)
    if is_blocked:
        return False, f"Домен заблокирован до {blocked_until}"

    # 3. Задержка
    delay = limiter.get_delay(email)
    if delay > 0:
        time.sleep(delay)

    return True, "OK"
