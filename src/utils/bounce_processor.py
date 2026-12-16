#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
bounce_processor.py — Обработчик bounce-писем по IMAP.
Версия: 2026-06-29

Подключается к bounces@acesafety.ru, забирает bounce-письма,
классифицирует ошибки и обновляет статусы в email_db.

Поддерживаемые форматы bounce:
  - Postfix (mail.inmessage.ru, rambler.ru)
  - Microsoft Exchange (RussianPost, Sovcombank, Outlook)
  - Mail.ru / Yandex / Gmail
  - Generic DSN (Delivery Status Notification)

Типы bounce:
  - hard    → статус dead в базе
  - soft    → статус temp_fail, счётчик +1
  - reputation → alert, адрес НЕ помечается мёртвым
  - auto_reply → игнорируется
  - unknown → логируется, требует ручной проверки
"""

import os
import re
import imaplib
import email
import email.policy
import logging
import time
from datetime import datetime, timedelta
from typing import Tuple, Optional, Dict, List, Any

from src.utils.email_db import get_db

# =============================================================================
# КОНФИГУРАЦИЯ IMAP
# =============================================================================

IMAP_HOST = os.environ.get("IMAP_HOST", "imap.beget.com")
IMAP_PORT = int(os.environ.get("IMAP_PORT", "993"))
IMAP_LOGIN = os.environ.get("IMAP_LOGIN", "bounces@acesafety.ru")
IMAP_PASSWORD = os.environ.get("IMAP_PASSWORD", "")
IMAP_FOLDER = os.environ.get("IMAP_BOUNCE_FOLDER", "INBOX")

# =============================================================================
# ЛОГИРОВАНИЕ
# =============================================================================

logger = logging.getLogger("bounce_processor")

# =============================================================================
# ПАТТЕРНЫ ДЛЯ ПАРСИНГА BOUNCE
# =============================================================================

# --- Извлечение email из тела письма ---
EMAIL_PATTERNS = [
    # Final-Recipient: rfc822;email@domain
    re.compile(r"Final-Recipient:\s*rfc822;\s*([^\s<>]+)", re.IGNORECASE),
    # Original-Recipient: rfc822;email@domain
    re.compile(r"Original-Recipient:\s*rfc822;\s*([^\s<>]+)", re.IGNORECASE),
    # <email@domain> в теле bounce
    re.compile(r"<([a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,})>", re.IGNORECASE),
    # email@domain после "host ... said:" или в начале строки
    re.compile(
        r"^\s*([a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,})\s*$",
        re.IGNORECASE | re.MULTILINE,
    ),
    # "to these recipients or groups: email@domain"
    re.compile(
        r"to\s+these\s+recipients.*?\n\s*([a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,})",
        re.IGNORECASE | re.DOTALL,
    ),
    # "The following address(es) failed: email@domain"
    re.compile(
        r"address(?:es)?\s+failed.*?\n\s*([a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,})",
        re.IGNORECASE | re.DOTALL,
    ),
    # "не удалось выполнить доставку следующим получателям: email@domain"
    re.compile(
        r"получателям.*?\n\s*([a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,})",
        re.IGNORECASE | re.DOTALL,
    ),
]

# --- Извлечение SMTP-статуса (5.x.x) ---
STATUS_PATTERNS = [
    re.compile(r"Status:\s*(\d\.\d\.\d+)", re.IGNORECASE),
    re.compile(r"(\d\.\d\.\d+)\s+mailbox", re.IGNORECASE),
    re.compile(r"(\d\.\d\.\d+)\s+spam", re.IGNORECASE),
    re.compile(r"(\d\.\d\.\d+)\s+recipient", re.IGNORECASE),
]

# --- Извлечение Diagnostic-Code ---
DIAGNOSTIC_PATTERNS = [
    re.compile(
        r"Diagnostic-Code:\s*smtp;\s*(.+?)(?=\n\w+:|\Z)", re.IGNORECASE | re.DOTALL
    ),
    re.compile(r"said:\s*(.+?)(?=\n|$)", re.IGNORECASE),
]

# --- Провайдер ---
PROVIDER_PATTERNS = [
    (re.compile(r"mail\.ru|mxs\.mail\.ru|mx\.mail\.ru", re.IGNORECASE), "mail.ru"),
    (re.compile(r"gmail|google", re.IGNORECASE), "gmail"),
    (re.compile(r"yandex", re.IGNORECASE), "yandex"),
    (re.compile(r"outlook|microsoft|exchange", re.IGNORECASE), "outlook"),
    (re.compile(r"rambler", re.IGNORECASE), "rambler"),
    (re.compile(r"postfix", re.IGNORECASE), "postfix"),
    (re.compile(r"russianpost", re.IGNORECASE), "russianpost"),
    (re.compile(r"sovcombank", re.IGNORECASE), "sovcombank"),
]

# =============================================================================
# КЛАССИФИКАЦИЯ BOUNCE
# =============================================================================

# Hard bounce индикаторы (адрес не существует или недоступен навсегда)
HARD_INDICATORS = frozenset(
    {
        "user is terminated",
        "invalid mailbox",
        "does not exist",
        "no such user",
        "user unknown",
        "recipient unknown",
        "recipient not found",
        "address not found",
        "bad destination",
        "domain not found",
        "relay access denied",
        "sender not authenticated",
        "authentication required",
        "delivery restriction",
        "unavailable",
        "not accepted",
        "rejected",
        "no such mailbox",
        "mailbox unavailable",
        "account disabled",
        "account suspended",
        "user inactive",
        "user deleted",
        "address rejected",
        "unknown user",
        "unknown recipient",
        "recipient address rejected",
        "invalid recipient",
        "recipient invalid",
        "5.1.1",
        "5.1.10",
        "5.7.1",
        "5.7.133",
    }
)

# Soft bounce индикаторы (временные проблемы)
SOFT_INDICATORS = frozenset(
    {
        "mailbox full",
        "quota exceeded",
        "over quota",
        "storage is full",
        "unified storage is full",
        "quotaexceeded",
        "greylist",
        "grey listing",
        "try again later",
        "defer",
        "rate limit",
        "throttl",
        "too many messages",
        "too many connections",
        "connection limit",
        "temporary",
        "temporarily",
        "tempfail",
        "message size",
        "size exceeds",
        "timeout",
        "unreachable",
        "refused",
        "busy",
        "dns",
        "unresolvable",
        "unable to resolve",
        "5.2.2",
        "5.3.4",
        "5.4.1",
        "5.4.4",
        "5.4.7",
        "4.4.1",
        "4.4.2",
        "4.4.5",
        "4.4.7",
        "4.7.1",
        "4.7.8",
    }
)

# Reputation индикаторы (спам-фильтры, не адрес виноват)
REPUTATION_INDICATORS = frozenset(
    {
        "spam message rejected",
        "spam",
        "blacklist",
        "blocked permanently",
        "rejected permanently",
        "content rejected",
        "message rejected",
        "suspicious",
        "phishing",
        "virus",
        "malware",
        "bad reputation",
        "poor reputation",
        "listed in",
        "rbl",
        "spamhaus",
        "spamcop",
        "uribl",
        "surbl",
    }
)

# Auto-reply индикаторы (не bounce!)
AUTO_REPLY_INDICATORS = frozenset(
    {
        "auto-reply",
        "autoreply",
        "автоответ",
        "out of office",
        "out of the office",
        "vacation",
        "отпуск",
        "не в офисе",
        "away from",
        "absence",
        "auto response",
        "automatic reply",
        "автоматический ответ",
        "this is an automatic reply",
        "i am currently out",
        "i will be out",
        "i am away",
        "я в отпуске",
        "я не в офисе",
        "ответчик",
        "ответ авто",
    }
)

# DMARC-отчёт индикаторы (пропускаем)
DMARC_INDICATORS = frozenset(
    {
        "dmarc",
        "report_domain",
        "policy_published",
        "feedback",
        "report_metadata",
    }
)

# =============================================================================
# КЛАСС BOUNCE PROCESSOR
# =============================================================================


class BounceProcessor:
    """
    Обработчик bounce-писем по IMAP.
    """

    def __init__(
        self,
        host: str = None,
        port: int = None,
        login: str = None,
        password: str = None,
        folder: str = None,
    ):
        self.host = host or IMAP_HOST
        self.port = port or IMAP_PORT
        self.login = login or IMAP_LOGIN
        self.password = password or IMAP_PASSWORD
        self.folder = folder or IMAP_FOLDER
        self.imap = None
        self.stats = {
            "processed": 0,
            "hard": 0,
            "soft": 0,
            "reputation": 0,
            "auto_reply": 0,
            "dmarc": 0,
            "unknown": 0,
            "deleted": 0,
            "errors": 0,
        }

    # =====================================================================
    # IMAP ПОДКЛЮЧЕНИЕ
    # =====================================================================

    def connect(self) -> bool:
        """Подключается к IMAP-серверу."""
        try:
            logger.info(f"🔌 Подключение к IMAP {self.host}:{self.port}...")
            self.imap = imaplib.IMAP4_SSL(self.host, self.port)
            self.imap.login(self.login, self.password)
            logger.info(f"✅ IMAP: авторизация успешна ({self.login})")
            return True
        except Exception as e:
            logger.error(f"❌ Ошибка подключения к IMAP: {e}")
            self.stats["errors"] += 1
            return False

    def disconnect(self):
        """Отключается от IMAP."""
        if self.imap:
            try:
                self.imap.close()
                self.imap.logout()
                logger.info("🔌 IMAP: отключение")
            except Exception:
                pass
            self.imap = None

    # =====================================================================
    # ЗАГРУЗКА ПИСЕМ
    # =====================================================================

    def fetch_unseen(self) -> List[Tuple[str, email.message.EmailMessage]]:
        """
        Загружает непрочитанные (UNSEEN) письма из ящика.
        Возвращает список (uid, msg).
        """
        if not self.imap:
            if not self.connect():
                return []

        try:
            status, _ = self.imap.select(self.folder)
            if status != "OK":
                logger.error(f"❌ Не удалось выбрать папку {self.folder}")
                return []

            # Ищем непрочитанные
            status, data = self.imap.search(None, "UNSEEN")
            if status != "OK":
                logger.warning("⚠️ Не удалось выполнить SEARCH")
                return []

            msg_ids = data[0].split()
            if not msg_ids:
                logger.info("📭 Нет новых bounce-писем")
                return []

            logger.info(f"📬 Найдено {len(msg_ids)} новых писем")

            messages = []
            for msg_id in msg_ids:
                status, msg_data = self.imap.fetch(msg_id, "(RFC822)")
                if status == "OK" and msg_data[0]:
                    raw = msg_data[0][1]
                    msg = email.message_from_bytes(raw, policy=email.policy.default)
                    messages.append((msg_id.decode(), msg))
                else:
                    logger.warning(f"⚠️ Не удалось загрузить письмо {msg_id}")

            return messages

        except Exception as e:
            logger.error(f"❌ Ошибка при загрузке писем: {e}")
            self.stats["errors"] += 1
            return []

    # =====================================================================
    # ПАРСИНГ ОДНОГО ПИСЬМА
    # =====================================================================

    def _get_body(self, msg: email.message.EmailMessage) -> str:
        """Извлекает текст тела письма (plain или html)."""
        body = ""
        if msg.is_multipart():
            for part in msg.walk():
                content_type = part.get_content_type()
                if content_type == "text/plain":
                    try:
                        body += part.get_content()
                    except Exception:
                        pass
                elif content_type == "text/html" and not body:
                    try:
                        body += part.get_content()
                    except Exception:
                        pass
        else:
            try:
                body = msg.get_content()
            except Exception:
                pass
        return body

    def _extract_email(self, body: str, subject: str) -> Optional[str]:
        """Извлекает email-адрес получателя из тела/темы письма."""
        text = body + "\n" + (subject or "")
        for pattern in EMAIL_PATTERNS:
            match = pattern.search(text)
            if match:
                email = match.group(1).lower().strip()
                if "@" in email and "." in email.split("@")[1]:
                    return email
        return None

    def _extract_status(self, body: str) -> Optional[str]:
        """Извлекает SMTP-статус (5.x.x)."""
        for pattern in STATUS_PATTERNS:
            match = pattern.search(body)
            if match:
                return match.group(1)
        return None

    def _extract_diagnostic(self, body: str) -> str:
        """Извлекает диагностическое сообщение."""
        for pattern in DIAGNOSTIC_PATTERNS:
            match = pattern.search(body)
            if match:
                return match.group(1).strip().replace("\n", " ").replace("\r", "")[:500]
        return ""

    def _detect_provider(self, body: str, subject: str) -> str:
        """Определяет почтового провайдера."""
        text = body + " " + (subject or "")
        for pattern, name in PROVIDER_PATTERNS:
            if pattern.search(text):
                return name
        return "unknown"

    # =====================================================================
    # КЛАССИФИКАЦИЯ
    # =====================================================================

    def classify(
        self, body: str, subject: str, status: str, diagnostic: str
    ) -> Tuple[str, str]:
        """
        Классифицирует bounce по телу письма.
        Возвращает: (bounce_type, reason)
        """
        text = (body + " " + (subject or "") + " " + (diagnostic or "")).lower()

        # 1. DMARC-отчёты — пропускаем
        if any(ind in text for ind in DMARC_INDICATORS):
            if "report_metadata" in text or "policy_published" in text:
                return "dmarc", "DMARC-отчёт, не bounce"

        # 2. Auto-reply — пропускаем
        if any(ind in text for ind in AUTO_REPLY_INDICATORS):
            return "auto_reply", "Автоответчик"

        # 3. Reputation issues (спам) — НЕ помечаем адрес как мёртвый
        if any(ind in text for ind in REPUTATION_INDICATORS):
            return "reputation", "Спам-фильтр / reputation issue"

        # 4. Hard bounce
        if any(ind in text for ind in HARD_INDICATORS):
            return "hard", "Адрес не существует или недоступен"

        # 5. Soft bounce
        if any(ind in text for ind in SOFT_INDICATORS):
            return "soft", "Временная проблема (ящик переполнен и т.д.)"

        # 6. По коду статуса
        if status:
            major = status.split(".")[0] if "." in status else status[0]
            minor = status.split(".")[1] if len(status.split(".")) > 1 else ""

            if major == "5":
                if minor in ("1",):  # 5.1.x — адресные проблемы
                    return "hard", f"Hard bounce по коду {status}"
                elif minor in ("2",):  # 5.2.x — ящик переполнен
                    return "soft", f"Soft bounce по коду {status}"
                elif minor in ("3",):  # 5.3.x — системные
                    return "soft", f"Soft bounce по коду {status}"
                elif minor in ("4",):  # 5.4.x — сеть/маршрутизация
                    return "soft", f"Soft bounce по коду {status}"
                elif minor in ("7",):  # 5.7.x — политика/безопасность
                    return "hard", f"Hard bounce по коду {status}"
                else:
                    return "hard", f"Hard bounce по коду {status}"
            elif major == "4":
                return "soft", f"Soft bounce (временная ошибка) по коду {status}"

        return "unknown", "Не удалось классифицировать"

    # =====================================================================
    # ОБРАБОТКА ОДНОГО ПИСЬМА
    # =====================================================================

    def process_message(self, msg: email.message.EmailMessage) -> Dict[str, Any]:
        """
        Обрабатывает одно bounce-письмо.
        Возвращает результат обработки.
        """
        subject = msg.get("Subject", "") or ""
        body = self._get_body(msg)

        # Извлекаем данные
        email_addr = self._extract_email(body, subject)
        status = self._extract_status(body)
        diagnostic = self._extract_diagnostic(body)
        provider = self._detect_provider(body, subject)

        result = {
            "email": email_addr,
            "status": status,
            "diagnostic": diagnostic,
            "provider": provider,
            "subject": subject[:200],
            "bounce_type": "unknown",
            "reason": "",
            "action": "none",
        }

        if not email_addr:
            logger.warning(f"⚠️ Не удалось извлечь email из письма: {subject[:80]}")
            result["reason"] = "Email не найден в письме"
            return result

        # Классификация
        bounce_type, reason = self.classify(body, subject, status, diagnostic)
        result["bounce_type"] = bounce_type
        result["reason"] = reason

        db = get_db()

        # Логируем bounce
        db.log_bounce(
            email=email_addr,
            bounce_type=bounce_type,
            smtp_status=status,
            diagnostic_code=diagnostic,
            provider=provider,
            raw_subject=subject[:200],
        )

        # Обновляем статус в базе
        if bounce_type == "hard":
            db.set_status(email_addr, "dead", notes=f"Hard bounce: {reason}")
            db.increment_bounce(email_addr, is_soft=False)
            db.update_domain_stats(
                email_addr.split("@")[1] if "@" in email_addr else "",
                bounce=True,
                is_hard=True,
            )
            result["action"] = "marked_dead"
            logger.info(f"🚫 Hard bounce: {email_addr} ({provider}) — {reason}")

        elif bounce_type == "soft":
            updated = db.increment_bounce(email_addr, is_soft=True)
            db.update_domain_stats(
                email_addr.split("@")[1] if "@" in email_addr else "",
                bounce=True,
                is_hard=False,
            )
            if updated and updated["status"] == "dead":
                result["action"] = "marked_dead_after_soft"
                logger.info(f"⚠️ Soft bounce ×3: {email_addr} → dead")
            else:
                result["action"] = "marked_temp_fail"
                logger.info(f"⚠️ Soft bounce: {email_addr} ({provider}) — {reason}")

        elif bounce_type == "reputation":
            db.set_status(email_addr, "reputation_issue", notes=f"Reputation: {reason}")
            result["action"] = "marked_reputation"
            logger.warning(f"🔥 Reputation issue: {email_addr} ({provider}) — {reason}")

        elif bounce_type == "auto_reply":
            result["action"] = "skipped_auto_reply"
            logger.info(f"📨 Auto-reply пропущен: {email_addr}")

        elif bounce_type == "dmarc":
            result["action"] = "skipped_dmarc"
            logger.info(f"📊 DMARC-отчёт пропущен")

        else:
            result["action"] = "unknown_logged"
            logger.warning(f"❓ Unknown bounce: {email_addr} — {reason}")

        return result

    # =====================================================================
    # ОСНОВНОЙ ЦИКЛ
    # =====================================================================

    def process(
        self, delete_processed: bool = True, mark_seen: bool = True
    ) -> Dict[str, int]:
        """
        Основной метод: забирает письма, обрабатывает, удаляет/помечает.
        Возвращает статистику.
        """
        self.stats = {
            "processed": 0,
            "hard": 0,
            "soft": 0,
            "reputation": 0,
            "auto_reply": 0,
            "dmarc": 0,
            "unknown": 0,
            "deleted": 0,
            "errors": 0,
        }

        messages = self.fetch_unseen()
        if not messages:
            self.disconnect()
            return self.stats

        for uid, msg in messages:
            try:
                result = self.process_message(msg)
                self.stats["processed"] += 1

                if result["bounce_type"] in self.stats:
                    self.stats[result["bounce_type"]] += 1

                # Удаляем или помечаем прочитанным
                if delete_processed:
                    try:
                        self.imap.store(uid, "+FLAGS", "\\Deleted")
                        self.stats["deleted"] += 1
                    except Exception as e:
                        logger.warning(f"⚠️ Не удалось удалить письмо {uid}: {e}")
                elif mark_seen:
                    try:
                        self.imap.store(uid, "+FLAGS", "\\Seen")
                    except Exception as e:
                        logger.warning(f"⚠️ Не удалось пометить письмо {uid}: {e}")

            except Exception as e:
                logger.error(f"❌ Ошибка обработки письма {uid}: {e}")
                self.stats["errors"] += 1

        # Финальная очистка (expunge)
        if delete_processed:
            try:
                self.imap.expunge()
            except Exception:
                pass

        self.disconnect()

        # Очистка старых данных
        db = get_db()
        cleaned = db.cleanup_all()
        logger.info(f"🧹 Очистка: {cleaned}")

        logger.info(
            f"📊 Итоги: обработано {self.stats['processed']}, "
            f"hard={self.stats['hard']}, soft={self.stats['soft']}, "
            f"reputation={self.stats['reputation']}, auto_reply={self.stats['auto_reply']}, "
            f"dmarc={self.stats['dmarc']}, unknown={self.stats['unknown']}, "
            f"deleted={self.stats['deleted']}, errors={self.stats['errors']}"
        )

        return self.stats

    # =====================================================================
    # ОБРАБОТКА ФАЙЛОВ .EML (для старых bounce)
    # =====================================================================

    def process_file(self, filepath: str) -> Dict[str, Any]:
        """Обрабатывает один .eml файл (для миграции старых bounce)."""
        try:
            with open(filepath, "rb") as f:
                msg = email.message_from_binary_file(f, policy=email.policy.default)
            return self.process_message(msg)
        except Exception as e:
            logger.error(f"❌ Ошибка чтения {filepath}: {e}")
            return {"error": str(e)}

    def process_directory(self, directory: str) -> Dict[str, int]:
        """Обрабатывает все .eml файлы в папке."""
        import glob

        files = glob.glob(os.path.join(directory, "*.eml"))
        logger.info(f"📁 Найдено {len(files)} .eml файлов в {directory}")

        stats = {
            "processed": 0,
            "hard": 0,
            "soft": 0,
            "reputation": 0,
            "auto_reply": 0,
            "dmarc": 0,
            "unknown": 0,
            "errors": 0,
        }

        for filepath in files:
            try:
                result = self.process_file(filepath)
                stats["processed"] += 1
                btype = result.get("bounce_type", "unknown")
                if btype in stats:
                    stats[btype] += 1
            except Exception as e:
                logger.error(f"❌ Ошибка {filepath}: {e}")
                stats["errors"] += 1

        return stats


# =============================================================================
# УДОБНЫЕ ФУНКЦИИ
# =============================================================================


def process_bounces(delete_processed: bool = True) -> Dict[str, int]:
    """Быстрый запуск обработки bounce."""
    processor = BounceProcessor()
    return processor.process(delete_processed=delete_processed)


def process_eml_directory(directory: str) -> Dict[str, int]:
    """Обработка старых .eml файлов."""
    processor = BounceProcessor()
    return processor.process_directory(directory)
