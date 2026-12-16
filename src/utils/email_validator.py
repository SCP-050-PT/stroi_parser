#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
email_validator.py — Проверка email перед отправкой.
Версия: 2026-06-29

Проверяет:
  1. Синтаксис (regex)
  2. MX-запись домена (есть ли почтовый сервер)
  3. Одноразовые (disposable) ящики
  4. Кэш в email_db (не проверять один адрес дважды за 24ч)

Возвращает: (is_valid: bool, reason: str, details: dict)
"""

import re
import dns.resolver
import dns.exception
from typing import Tuple, Dict, Optional

from src.utils.email_db import get_db

# =============================================================================
# КОНФИГУРАЦИЯ
# =============================================================================

# Регулярное выражение для email
EMAIL_REGEX = re.compile(r"^[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}$")

# Запрещённые символы в локальной части (до @)
FORBIDDEN_LOCAL_CHARS = re.compile(r"[\s<>()[\]\,;:]+")

# Одноразовые домены (расширяемый список)
DISPOSABLE_DOMAINS = frozenset(
    {
        # Российские/СНГ одноразовые
        "mailinator.com",
        "mailinator2.com",
        "guerrillamail.com",
        "guerrillamail.net",
        "guerrillamail.org",
        "sharklasers.com",
        "spam4.me",
        "grr.la",
        "guerrillamailblock.com",
        "temp-mail.org",
        "tempmail.com",
        "temp-mail.ru",
        "10minutemail.com",
        "10minutemail.net",
        "throwawaymail.com",
        "throwawaymail.net",
        "yopmail.com",
        "yopmail.net",
        "yopmail.fr",
        "getairmail.com",
        "getairmail.net",
        "mailnesia.com",
        "fakeinbox.com",
        "trashmail.com",
        "trashmail.net",
        "trashmail.de",
        "mailcatch.com",
        "mintemail.com",
        "mailforspam.com",
        "tempinbox.com",
        "spamgourmet.com",
        "boun.cr",
        "dispostable.com",
        "maildrop.cc",
        "harakirimail.com",
        "getnada.com",
        "nada.email",
        "nada.ltd",
        "tempmailaddress.com",
        "burnermail.io",
        "tempail.com",
        "emailondeck.com",
        "tempmailo.com",
        "internettem.com",
        "mailpoof.com",
        "fakemail.net",
        "emailfake.com",
        "throwaway.email",
        "tempm.com",
        "tmpmail.org",
        "mail-temp.com",
        "tempmails.net",
        "inboxkitten.com",
        "anonaddy.com",
        "simplelogin.io",
        "firemailbox.club",
        "duck.com",  # DuckDuckGo email forwarding — не одноразовый, но анонимный
    }
)

# Домены с известными проблемами (часто дают false-positive на MX)
PROBLEMATIC_DOMAINS = frozenset(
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

# =============================================================================
# ВСПОМОГАТЕЛЬНЫЕ ФУНКЦИИ
# =============================================================================


def _extract_domain(email: str) -> str:
    """Извлекает домен из email."""
    parts = email.lower().strip().split("@")
    return parts[1] if len(parts) == 2 else ""


def _is_disposable(domain: str) -> bool:
    """Проверяет, является ли домен одноразовым."""
    domain = domain.lower().strip()
    # Прямое совпадение
    if domain in DISPOSABLE_DOMAINS:
        return True
    # Проверка поддоменов (например, temp.mailinator.com)
    parts = domain.split(".")
    for i in range(len(parts)):
        check = ".".join(parts[i:])
        if check in DISPOSABLE_DOMAINS:
            return True
    return False


def _check_mx(domain: str, timeout: int = 5) -> Tuple[bool, Optional[str]]:
    """
    Проверяет MX-запись домена.
    Возвращает: (has_mx: bool, error_message: str|None)
    """
    domain = domain.lower().strip()

    # Для известных доменов — упрощённая проверка (оптимизация)
    if domain in PROBLEMATIC_DOMAINS:
        return True, None

    try:
        answers = dns.resolver.resolve(domain, "MX", lifetime=timeout)
        if answers:
            # Проверяем, что MX не пустые и не указывают на localhost
            for rdata in answers:
                mx_host = str(rdata.exchange).rstrip(".").lower()
                if mx_host and mx_host != "localhost":
                    return True, None
        return False, f"Нет валидных MX-записей для домена {domain}"
    except dns.resolver.NXDOMAIN:
        return False, f"Домен {domain} не существует (NXDOMAIN)"
    except dns.resolver.NoAnswer:
        # Нет MX, но может быть A-запись (fallback на A)
        try:
            dns.resolver.resolve(domain, "A", lifetime=timeout)
            return True, None
        except Exception:
            return False, f"Нет MX и A-записей для домена {domain}"
    except dns.resolver.NoNameservers:
        return False, f"Нет доступных DNS-серверов для проверки {domain}"
    except dns.exception.Timeout:
        return False, f"Таймаут при проверке MX домена {domain}"
    except Exception as e:
        return False, f"Ошибка DNS при проверке {domain}: {str(e)}"


# =============================================================================
# ОСНОВНАЯ ФУНКЦИЯ ВАЛИДАЦИИ
# =============================================================================


def validate_email(
    email: str,
    use_cache: bool = True,
    check_mx: bool = True,
    check_disposable: bool = True,
) -> Tuple[bool, str, Dict]:
    """
    Полная валидация email-адреса.

    Args:
        email: адрес для проверки
        use_cache: использовать кэш из email_db
        check_mx: проверять MX-запись
        check_disposable: проверять на одноразовость

    Returns:
        (is_valid: bool, reason: str, details: dict)
        details содержит: domain, has_mx, is_disposable, from_cache, checked_at
    """
    email = email.lower().strip()
    details = {
        "email": email,
        "domain": "",
        "has_mx": False,
        "is_disposable": False,
        "from_cache": False,
        "syntax_valid": False,
        "checked_at": None,
    }

    # -------------------------------------------------------------------------
    # 1. Проверка кэша
    # -------------------------------------------------------------------------
    if use_cache:
        db = get_db()
        cached = db.get_validation_cache(email)
        if cached:
            details["from_cache"] = True
            details["domain"] = cached["domain"]
            details["has_mx"] = bool(cached["has_mx"])
            details["is_disposable"] = bool(cached["is_disposable"])
            details["syntax_valid"] = True
            details["checked_at"] = cached["checked_at"]
            is_valid = bool(cached["is_valid"])
            if not is_valid:
                if details["is_disposable"]:
                    return (
                        False,
                        "Одноразовый (disposable) email — заблокирован",
                        details,
                    )
                elif not details["has_mx"]:
                    return False, "Нет MX-записи у домена", details
                else:
                    return False, "Невалидный email (из кэша)", details
            return True, "Валидный (из кэша)", details

    # -------------------------------------------------------------------------
    # 2. Проверка синтаксиса
    # -------------------------------------------------------------------------
    if not email:
        return False, "Пустой email", details

    if "@" not in email:
        return False, "Отсутствует символ @", details

    local_part, domain = email.rsplit("@", 1)

    if not local_part or not domain:
        return False, "Пустая локальная часть или домен", details

    if len(email) > 254:
        return False, "Email слишком длинный (>254 символов)", details

    if len(local_part) > 64:
        return False, "Локальная часть слишком длинная (>64 символов)", details

    if FORBIDDEN_LOCAL_CHARS.search(local_part):
        return False, "Запрещённые символы в локальной части", details

    if not EMAIL_REGEX.match(email):
        return False, "Невалидный формат email", details

    # Проверка на двойные точки
    if ".." in domain or ".." in local_part:
        return False, "Двойные точки запрещены", details

    # Проверка TLD (минимум 2 символа)
    tld = domain.split(".")[-1]
    if len(tld) < 2:
        return False, "Невалидный домен верхнего уровня", details

    details["syntax_valid"] = True
    details["domain"] = domain

    # -------------------------------------------------------------------------
    # 3. Проверка на одноразовый домен
    # -------------------------------------------------------------------------
    if check_disposable:
        if _is_disposable(domain):
            details["is_disposable"] = True
            if use_cache:
                db.set_validation_cache(
                    email, is_valid=False, is_disposable=True, has_mx=False
                )
            return False, "Одноразовый (disposable) email — заблокирован", details

    # -------------------------------------------------------------------------
    # 4. Проверка MX-записи
    # -------------------------------------------------------------------------
    if check_mx:
        has_mx, mx_error = _check_mx(domain)
        details["has_mx"] = has_mx
        if not has_mx:
            if use_cache:
                db.set_validation_cache(
                    email, is_valid=False, is_disposable=False, has_mx=False
                )
            return False, mx_error or "Нет MX-записи у домена", details

    # -------------------------------------------------------------------------
    # 5. Сохранение в кэш
    # -------------------------------------------------------------------------
    details["checked_at"] = __import__("datetime").datetime.now().isoformat()
    if use_cache:
        db.set_validation_cache(email, is_valid=True, is_disposable=False, has_mx=True)

    return True, "Email валиден", details


# =============================================================================
# ПАКЕТНАЯ ВАЛИДАЦИЯ
# =============================================================================


def validate_batch(
    emails: list, use_cache: bool = True
) -> Dict[str, Tuple[bool, str, Dict]]:
    """
    Пакетная валидация списка email.
    Возвращает: {email: (is_valid, reason, details)}
    """
    results = {}
    for email in emails:
        results[email] = validate_email(email, use_cache=use_cache)
    return results


def filter_valid_emails(emails: list, use_cache: bool = True) -> list:
    """
    Фильтрует список, оставляя только валидные email.
    Возвращает: список валидных адресов.
    """
    valid = []
    for email in emails:
        is_valid, reason, _ = validate_email(email, use_cache=use_cache)
        if is_valid:
            valid.append(email)
    return valid


def get_validation_stats(emails: list, use_cache: bool = True) -> Dict[str, int]:
    """
    Возвращает статистику валидации списка.
    """
    stats = {
        "total": len(emails),
        "valid": 0,
        "invalid": 0,
        "disposable": 0,
        "no_mx": 0,
        "syntax_error": 0,
        "from_cache": 0,
    }
    for email in emails:
        is_valid, reason, details = validate_email(email, use_cache=use_cache)
        if is_valid:
            stats["valid"] += 1
        else:
            stats["invalid"] += 1
            if details.get("is_disposable"):
                stats["disposable"] += 1
            elif not details.get("has_mx") and details.get("syntax_valid"):
                stats["no_mx"] += 1
            elif not details.get("syntax_valid"):
                stats["syntax_error"] += 1
        if details.get("from_cache"):
            stats["from_cache"] += 1
    return stats
