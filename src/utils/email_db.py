#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
email_db.py — Центральная SQLite-база для email-рассылок.
Версия: 2026-06-29

Таблицы:
  - emails: адреса, статусы, счётчики
  - send_log: история отправок
  - daily_sent: deduplication (1 письмо/адрес/день)
  - domain_stats: статистика по доменам
  - validation_cache: кэш email_validator
  - bounce_log: история bounce от bounce_processor
"""

import os
import sqlite3
import threading
import json
from datetime import datetime, timedelta
from typing import Optional, List, Dict, Any

# =============================================================================
# КОНФИГУРАЦИЯ
# =============================================================================

DATA_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data"
)
os.makedirs(DATA_DIR, exist_ok=True)
DB_PATH = os.path.join(DATA_DIR, "email_status.db")

# TTL кэша валидации (часы)
VALIDATION_CACHE_TTL_HOURS = 24

# Сколько soft bounce подряд = dead
MAX_SOFT_BOUNCE_STREAK = 3

# Сколько дней хранить send_log
SEND_LOG_RETENTION_DAYS = 90

# Сколько дней хранить bounce_log
BOUNCE_LOG_RETENTION_DAYS = 90


# =============================================================================
# ИНИЦИАЛИЗАЦИЯ БАЗЫ
# =============================================================================

INIT_SQL = """
-- Основная таблица адресов
CREATE TABLE IF NOT EXISTS emails (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    email TEXT UNIQUE NOT NULL COLLATE NOCASE,
    domain TEXT NOT NULL COLLATE NOCASE,
    status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active', 'dead', 'temp_fail', 'unsubscribed', 'reputation_issue')),
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now')),
    last_sent_at TEXT,
    last_bounce_at TEXT,
    bounce_count INTEGER NOT NULL DEFAULT 0,
    soft_bounce_streak INTEGER NOT NULL DEFAULT 0,
    sent_count INTEGER NOT NULL DEFAULT 0,
    notes TEXT
);

CREATE INDEX IF NOT EXISTS idx_emails_status ON emails(status);
CREATE INDEX IF NOT EXISTS idx_emails_domain ON emails(domain);
CREATE INDEX IF NOT EXISTS idx_emails_email ON emails(email);

-- История отправок
CREATE TABLE IF NOT EXISTS send_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    email TEXT NOT NULL COLLATE NOCASE,
    domain TEXT NOT NULL COLLATE NOCASE,
    template_index INTEGER,
    subject TEXT,
    status TEXT NOT NULL CHECK(status IN ('sent', 'bounce_hard', 'bounce_soft', 'bounce_rate_limit', 'invalid', 'skipped_blacklist', 'skipped_duplicate', 'error', 'reputation_issue')),
    error_code TEXT,
    error_message TEXT,
    sent_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_send_log_email ON send_log(email);
CREATE INDEX IF NOT EXISTS idx_send_log_sent_at ON send_log(sent_at);
CREATE INDEX IF NOT EXISTS idx_send_log_status ON send_log(status);

-- Deduplication: кого отправили сегодня
CREATE TABLE IF NOT EXISTS daily_sent (
    email TEXT NOT NULL COLLATE NOCASE,
    sent_date TEXT NOT NULL DEFAULT (date('now')),
    sent_count INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (email, sent_date)
);

CREATE INDEX IF NOT EXISTS idx_daily_sent_date ON daily_sent(sent_date);

-- Статистика по доменам
CREATE TABLE IF NOT EXISTS domain_stats (
    domain TEXT PRIMARY KEY NOT NULL COLLATE NOCASE,
    total_sent INTEGER NOT NULL DEFAULT 0,
    total_bounce INTEGER NOT NULL DEFAULT 0,
    hard_bounce_count INTEGER NOT NULL DEFAULT 0,
    soft_bounce_count INTEGER NOT NULL DEFAULT 0,
    last_sent_at TEXT,
    last_bounce_at TEXT,
    consecutive_bounces INTEGER NOT NULL DEFAULT 0,
    is_blocked INTEGER NOT NULL DEFAULT 0,
    blocked_until TEXT,
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_domain_stats_blocked ON domain_stats(is_blocked);

-- Кэш email_validator
CREATE TABLE IF NOT EXISTS validation_cache (
    email TEXT PRIMARY KEY NOT NULL COLLATE NOCASE,
    domain TEXT NOT NULL COLLATE NOCASE,
    is_valid INTEGER NOT NULL,
    is_disposable INTEGER NOT NULL DEFAULT 0,
    has_mx INTEGER NOT NULL,
    checked_at TEXT NOT NULL DEFAULT (datetime('now')),
    expires_at TEXT NOT NULL DEFAULT (datetime('now', '+{ttl} hours'))
);

CREATE INDEX IF NOT EXISTS idx_validation_expires ON validation_cache(expires_at);

-- История bounce от bounce_processor
CREATE TABLE IF NOT EXISTS bounce_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    email TEXT NOT NULL COLLATE NOCASE,
    domain TEXT NOT NULL COLLATE NOCASE,
    bounce_type TEXT NOT NULL CHECK(bounce_type IN ('hard', 'soft', 'reputation', 'auto_reply', 'unknown')),
    smtp_status TEXT,
    diagnostic_code TEXT,
    provider TEXT,
    raw_subject TEXT,
    processed_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_bounce_log_email ON bounce_log(email);
CREATE INDEX IF NOT EXISTS idx_bounce_log_processed ON bounce_log(processed_at);

-- Триггер: автообновление updated_at для emails
CREATE TRIGGER IF NOT EXISTS trg_emails_updated
AFTER UPDATE ON emails
FOR EACH ROW
BEGIN
    UPDATE emails SET updated_at = datetime('now') WHERE id = NEW.id;
END;
""".format(ttl=VALIDATION_CACHE_TTL_HOURS)


# =============================================================================
# КЛАСС БАЗЫ ДАННЫХ
# =============================================================================


class EmailDatabase:
    """Потокобезопасная обёртка над SQLite для email-рассылок."""

    _instance = None
    _lock = threading.Lock()

    def __new__(cls, db_path: str = None):
        if cls._instance is None:
            with cls._lock:
                if cls._instance is None:
                    cls._instance = super().__new__(cls)
                    cls._instance._initialized = False
        return cls._instance

    def __init__(self, db_path: str = None):
        if self._initialized:
            return
        self.db_path = db_path or DB_PATH
        self._local = threading.local()
        self._init_db()
        self._initialized = True

    def _get_conn(self) -> sqlite3.Connection:
        """Возвращает thread-local соединение."""
        if not hasattr(self._local, "conn") or self._local.conn is None:
            self._local.conn = sqlite3.connect(self.db_path, check_same_thread=False)
            self._local.conn.row_factory = sqlite3.Row
            self._local.conn.execute("PRAGMA foreign_keys = ON")
            self._local.conn.execute("PRAGMA journal_mode = WAL")
            # Проверяем/создаём таблицы при первом подключении
            try:
                self._local.conn.execute("SELECT 1 FROM emails LIMIT 1")
            except sqlite3.OperationalError:
                self._local.conn.executescript(INIT_SQL)
                self._local.conn.commit()
        return self._local.conn

    def _init_db(self):
        """Создаёт таблицы при первом запуске."""
        with self._lock:
            conn = sqlite3.connect(self.db_path)
            try:
                conn.executescript(INIT_SQL)
                conn.commit()
            except sqlite3.OperationalError:
                # Таблицы уже существуют — игнорируем
                pass
            finally:
                conn.close()

    def _execute(self, sql: str, params: tuple = ()) -> sqlite3.Cursor:
        """Выполняет запрос в транзакции."""
        conn = self._get_conn()
        try:
            cursor = conn.execute(sql, params)
            conn.commit()
            return cursor
        except sqlite3.Error as e:
            conn.rollback()
            raise e

    # =========================================================================
    # EMAILS — основная таблица адресов
    # =========================================================================

    def get_email(self, email: str) -> Optional[Dict[str, Any]]:
        """Возвращает запись об адресе или None."""
        cursor = self._execute(
            "SELECT * FROM emails WHERE email = ?", (email.lower().strip(),)
        )
        row = cursor.fetchone()
        return dict(row) if row else None

    def add_email(self, email: str, status: str = "active", notes: str = None) -> bool:
        """Добавляет новый адрес. Возвращает True если добавлен, False если уже есть."""
        domain = email.split("@")[1].lower().strip() if "@" in email else ""
        try:
            self._execute(
                """INSERT INTO emails (email, domain, status, notes)
                   VALUES (?, ?, ?, ?)""",
                (email.lower().strip(), domain, status, notes),
            )
            return True
        except sqlite3.IntegrityError:
            return False

    def set_status(self, email: str, status: str, notes: str = None) -> bool:
        """Обновляет статус адреса."""
        if status not in (
            "active",
            "dead",
            "temp_fail",
            "unsubscribed",
            "reputation_issue",
        ):
            raise ValueError(f"Invalid status: {status}")

        email = email.lower().strip()
        existing = self.get_email(email)

        if existing:
            self._execute(
                """UPDATE emails SET status = ?, updated_at = datetime('now'),
                    notes = COALESCE(?, notes) WHERE email = ?""",
                (status, notes, email),
            )
        else:
            self.add_email(email, status, notes)
        return True

    def increment_bounce(self, email: str, is_soft: bool = False) -> Dict[str, Any]:
        """Увеличивает счётчик bounce. Возвращает обновлённую запись."""
        email = email.lower().strip()
        existing = self.get_email(email)

        if not existing:
            domain = email.split("@")[1] if "@" in email else ""
            self._execute(
                """INSERT INTO emails (email, domain, bounce_count, soft_bounce_streak,
                    last_bounce_at, status) VALUES (?, ?, 1, ?, datetime('now'), ?)""",
                (
                    email,
                    domain,
                    1 if is_soft else 0,
                    "temp_fail" if is_soft else "dead",
                ),
            )
            return self.get_email(email)

        if is_soft:
            new_streak = existing["soft_bounce_streak"] + 1
            new_status = "dead" if new_streak >= MAX_SOFT_BOUNCE_STREAK else "temp_fail"
            self._execute(
                """UPDATE emails SET bounce_count = bounce_count + 1,
                    soft_bounce_streak = ?, last_bounce_at = datetime('now'),
                    status = ? WHERE email = ?""",
                (new_streak, new_status, email),
            )
        else:
            self._execute(
                """UPDATE emails SET bounce_count = bounce_count + 1,
                    soft_bounce_streak = 0, status = 'dead',
                    last_bounce_at = datetime('now') WHERE email = ?""",
                (email,),
            )
        return self.get_email(email)

    def increment_sent(self, email: str) -> None:
        """Увеличивает счётчик отправок."""
        email = email.lower().strip()
        existing = self.get_email(email)
        if existing:
            self._execute(
                """UPDATE emails SET sent_count = sent_count + 1,
                    last_sent_at = datetime('now') WHERE email = ?""",
                (email,),
            )
        else:
            domain = email.split("@")[1] if "@" in email else ""
            self.add_email(email, "active")
            self._execute(
                """UPDATE emails SET sent_count = 1,
                    last_sent_at = datetime('now') WHERE email = ?""",
                (email,),
            )

    def is_blacklisted(self, email: str) -> bool:
        """Проверяет, находится ли адрес в blacklist (dead или unsubscribed)."""
        row = self.get_email(email)
        if not row:
            return False
        return row["status"] in ("dead", "unsubscribed")

    def get_emails_by_status(self, status: str) -> List[Dict[str, Any]]:
        """Возвращает все адреса с указанным статусом."""
        cursor = self._execute(
            "SELECT * FROM emails WHERE status = ? ORDER BY updated_at DESC", (status,)
        )
        return [dict(row) for row in cursor.fetchall()]

    def get_stats(self) -> Dict[str, int]:
        """Возвращает общую статистику по адресам."""
        conn = self._get_conn()
        stats = {}
        for status in [
            "active",
            "dead",
            "temp_fail",
            "unsubscribed",
            "reputation_issue",
        ]:
            cursor = conn.execute(
                "SELECT COUNT(*) FROM emails WHERE status = ?", (status,)
            )
            stats[status] = cursor.fetchone()[0]
        cursor = conn.execute("SELECT COUNT(*) FROM emails")
        stats["total"] = cursor.fetchone()[0]
        return stats

    # =========================================================================
    # SEND_LOG — история отправок
    # =========================================================================

    def log_send(
        self,
        email: str,
        status: str,
        template_index: int = None,
        subject: str = None,
        error_code: str = None,
        error_message: str = None,
    ) -> None:
        """Логирует попытку отправки."""
        domain = email.split("@")[1].lower().strip() if "@" in email else ""
        self._execute(
            """INSERT INTO send_log (email, domain, template_index, subject,
                status, error_code, error_message)
                VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (
                email.lower().strip(),
                domain,
                template_index,
                subject,
                status,
                error_code,
                error_message,
            ),
        )

    def get_send_log(self, email: str = None, limit: int = 100) -> List[Dict[str, Any]]:
        """Возвращает историю отправок."""
        if email:
            cursor = self._execute(
                """SELECT * FROM send_log WHERE email = ?
                   ORDER BY sent_at DESC LIMIT ?""",
                (email.lower().strip(), limit),
            )
        else:
            cursor = self._execute(
                "SELECT * FROM send_log ORDER BY sent_at DESC LIMIT ?", (limit,)
            )
        return [dict(row) for row in cursor.fetchall()]

    def cleanup_send_log(self) -> int:
        """Удаляет старые записи send_log. Возвращает количество удалённых."""
        cutoff = (datetime.now() - timedelta(days=SEND_LOG_RETENTION_DAYS)).isoformat()
        cursor = self._execute("DELETE FROM send_log WHERE sent_at < ?", (cutoff,))
        return cursor.rowcount

    # =========================================================================
    # DAILY_SENT — deduplication
    # =========================================================================

    def was_sent_today(self, email: str) -> bool:
        """Проверял, отправляли ли на этот адрес сегодня."""
        cursor = self._execute(
            """SELECT 1 FROM daily_sent
               WHERE email = ? AND sent_date = date('now')""",
            (email.lower().strip(),),
        )
        return cursor.fetchone() is not None

    def mark_sent_today(self, email: str) -> None:
        """Помечает адрес как отправленный сегодня."""
        email = email.lower().strip()
        self._execute(
            """INSERT INTO daily_sent (email, sent_date, sent_count)
               VALUES (?, date('now'), 1)
               ON CONFLICT(email, sent_date) DO UPDATE SET
               sent_count = sent_count + 1""",
            (email,),
        )

    def cleanup_daily_sent(self, keep_days: int = 7) -> int:
        """Удаляет старые записи daily_sent."""
        cutoff = (datetime.now() - timedelta(days=keep_days)).strftime("%Y-%m-%d")
        cursor = self._execute("DELETE FROM daily_sent WHERE sent_date < ?", (cutoff,))
        return cursor.rowcount

    # =========================================================================
    # DOMAIN_STATS — статистика по доменам
    # =========================================================================

    def update_domain_stats(
        self,
        domain: str,
        sent: bool = False,
        bounce: bool = False,
        is_hard: bool = False,
    ) -> None:
        """Обновляет статистику домена."""
        domain = domain.lower().strip()

        if sent:
            self._execute(
                """INSERT INTO domain_stats (domain, total_sent, last_sent_at)
                   VALUES (?, 1, datetime('now'))
                   ON CONFLICT(domain) DO UPDATE SET
                   total_sent = total_sent + 1,
                   last_sent_at = datetime('now'),
                   consecutive_bounces = 0""",
                (domain,),
            )

        if bounce:
            if is_hard:
                self._execute(
                    """INSERT INTO domain_stats (domain, total_bounce, hard_bounce_count,
                        last_bounce_at, consecutive_bounces)
                       VALUES (?, 1, 1, datetime('now'), 1)
                       ON CONFLICT(domain) DO UPDATE SET
                       total_bounce = total_bounce + 1,
                       hard_bounce_count = hard_bounce_count + 1,
                       last_bounce_at = datetime('now'),
                       consecutive_bounces = consecutive_bounces + 1""",
                    (domain,),
                )
            else:
                self._execute(
                    """INSERT INTO domain_stats (domain, total_bounce, soft_bounce_count,
                        last_bounce_at, consecutive_bounces)
                       VALUES (?, 1, 1, datetime('now'), 0)
                       ON CONFLICT(domain) DO UPDATE SET
                       total_bounce = total_bounce + 1,
                       soft_bounce_count = soft_bounce_count + 1,
                       last_bounce_at = datetime('now'),
                       consecutive_bounces = 0""",
                    (domain,),
                )

    def is_domain_blocked(self, domain: str) -> tuple:
        """Проверяет, заблокирован ли домен. Возвращает (blocked: bool, until: str)."""
        domain = domain.lower().strip()
        cursor = self._execute(
            """SELECT is_blocked, blocked_until FROM domain_stats
               WHERE domain = ?""",
            (domain,),
        )
        row = cursor.fetchone()
        if not row or not row["is_blocked"]:
            return False, None
        if row["blocked_until"] and row["blocked_until"] < datetime.now().isoformat():
            # Блокировка истекла, снимаем
            self._execute(
                "UPDATE domain_stats SET is_blocked = 0, blocked_until = NULL WHERE domain = ?",
                (domain,),
            )
            return False, None
        return True, row["blocked_until"]

    def block_domain(self, domain: str, hours: int = 1) -> None:
        """Временно блокирует домен."""
        domain = domain.lower().strip()
        until = (datetime.now() + timedelta(hours=hours)).isoformat()
        self._execute(
            """INSERT INTO domain_stats (domain, is_blocked, blocked_until)
               VALUES (?, 1, ?)
               ON CONFLICT(domain) DO UPDATE SET
               is_blocked = 1, blocked_until = ?""",
            (domain, until, until),
        )

    def get_domain_stats(self, domain: str = None) -> Dict[str, Any]:
        """Возвращает статистику домена(ов)."""
        conn = self._get_conn()
        if domain:
            cursor = conn.execute(
                "SELECT * FROM domain_stats WHERE domain = ?", (domain.lower().strip(),)
            )
            row = cursor.fetchone()
            return dict(row) if row else {}
        else:
            cursor = conn.execute(
                "SELECT * FROM domain_stats ORDER BY total_bounce DESC"
            )
            return [dict(row) for row in cursor.fetchall()]

    # =========================================================================
    # VALIDATION_CACHE — кэш email_validator
    # =========================================================================

    def get_validation_cache(self, email: str) -> Optional[Dict[str, Any]]:
        """Возвращает кэшированный результат валидации или None."""
        email = email.lower().strip()
        cursor = self._execute(
            """SELECT * FROM validation_cache
               WHERE email = ? AND expires_at > datetime('now')""",
            (email,),
        )
        row = cursor.fetchone()
        return dict(row) if row else None

    def set_validation_cache(
        self,
        email: str,
        is_valid: bool,
        is_disposable: bool = False,
        has_mx: bool = True,
    ) -> None:
        """Сохраняет результат валидации в кэш."""
        domain = email.split("@")[1].lower().strip() if "@" in email else ""
        expires = (
            datetime.now() + timedelta(hours=VALIDATION_CACHE_TTL_HOURS)
        ).isoformat()
        self._execute(
            """INSERT INTO validation_cache (email, domain, is_valid, is_disposable,
                has_mx, checked_at, expires_at)
               VALUES (?, ?, ?, ?, ?, datetime('now'), ?)
               ON CONFLICT(email) DO UPDATE SET
               is_valid = ?, is_disposable = ?, has_mx = ?,
               checked_at = datetime('now'), expires_at = ?""",
            (
                email,
                domain,
                int(is_valid),
                int(is_disposable),
                int(has_mx),
                expires,
                int(is_valid),
                int(is_disposable),
                int(has_mx),
                expires,
            ),
        )

    def cleanup_validation_cache(self) -> int:
        """Удаляет просроченные записи кэша."""
        cursor = self._execute(
            "DELETE FROM validation_cache WHERE expires_at < datetime('now')"
        )
        return cursor.rowcount

    # =========================================================================
    # BOUNCE_LOG — история от bounce_processor
    # =========================================================================

    def log_bounce(
        self,
        email: str,
        bounce_type: str,
        smtp_status: str = None,
        diagnostic_code: str = None,
        provider: str = None,
        raw_subject: str = None,
    ) -> None:
        """Логирует bounce от IMAP."""
        domain = email.split("@")[1].lower().strip() if "@" in email else ""
        self._execute(
            """INSERT INTO bounce_log (email, domain, bounce_type, smtp_status,
                diagnostic_code, provider, raw_subject)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (
                email.lower().strip(),
                domain,
                bounce_type,
                smtp_status,
                diagnostic_code,
                provider,
                raw_subject,
            ),
        )

    def get_bounce_log(
        self, email: str = None, limit: int = 100
    ) -> List[Dict[str, Any]]:
        """Возвращает историю bounce."""
        if email:
            cursor = self._execute(
                """SELECT * FROM bounce_log WHERE email = ?
                   ORDER BY processed_at DESC LIMIT ?""",
                (email.lower().strip(), limit),
            )
        else:
            cursor = self._execute(
                "SELECT * FROM bounce_log ORDER BY processed_at DESC LIMIT ?", (limit,)
            )
        return [dict(row) for row in cursor.fetchall()]

    def cleanup_bounce_log(self) -> int:
        """Удаляет старые записи bounce_log."""
        cutoff = (
            datetime.now() - timedelta(days=BOUNCE_LOG_RETENTION_DAYS)
        ).isoformat()
        cursor = self._execute(
            "DELETE FROM bounce_log WHERE processed_at < ?", (cutoff,)
        )
        return cursor.rowcount

    # =========================================================================
    # ОБСЛУЖИВАНИЕ
    # =========================================================================

    def cleanup_all(self) -> Dict[str, int]:
        """Запускает полную очистку старых данных."""
        return {
            "send_log": self.cleanup_send_log(),
            "daily_sent": self.cleanup_daily_sent(),
            "validation_cache": self.cleanup_validation_cache(),
            "bounce_log": self.cleanup_bounce_log(),
        }

    def close(self):
        """Закрывает соединение текущего потока."""
        if hasattr(self._local, "conn") and self._local.conn:
            self._local.conn.close()
            self._local.conn = None


# =============================================================================
# УДОБНЫЕ ФУНКЦИИ (singleton-интерфейс)
# =============================================================================

_db = None
_db_lock = threading.Lock()
_db_path = None


def get_db(db_path: str = None) -> EmailDatabase:
    """Возвращает singleton-экземпляр базы."""
    global _db, _db_path
    if db_path is not None:
        if _db is None or _db_path != db_path:
            with _db_lock:
                if _db is not None and _db_path != db_path:
                    _db.close()
                _db = EmailDatabase(db_path)
                _db_path = db_path
    else:
        if _db is None:
            with _db_lock:
                if _db is None:
                    _db = EmailDatabase()
                    _db_path = DB_PATH
    return _db


def init_db(db_path: str = None) -> EmailDatabase:
    """Инициализирует базу с кастомным путём."""
    global _db
    with _db_lock:
        _db = EmailDatabase(db_path)
    return _db
