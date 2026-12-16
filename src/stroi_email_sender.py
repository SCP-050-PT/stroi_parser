"""
stroi_email_sender_v2.py — Новый отправщик с интеграцией всех модулей.
Версия: 2026-10-12 (Fixed Return-Path via Separate Auth)

Заменяет stroi_email_sender.py. Использует:
  - email_validator.py — проверка перед отправкой
  - rate_limiter.py — умные задержки
  - email_db.py — SQLite вместо JSON
  - bounce_processor.py — обработка bounce (через cron)

Ключевые изменения:
  - Авторизация в SMTP выполняется под пользователем bounces@acesafety.ru
  - Это гарантирует, что Return-Path (Envelope From) будет bounces@acesafety.ru
  - Видимый адрес отправителя (Header From:) остается stroi@acesafety.ru
  - Валидация перед отправкой (MX, disposable)
  - Rate limiting с автопаузой
  - SQLite вместо JSON-файлов
  - Telegram-отчёты
"""

import os
import re
import json
import time
import random
import smtplib
import logging
import ssl
from datetime import datetime, timedelta
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from email.utils import formatdate, make_msgid

# =============================================================================
# ИМПОРТ МОДУЛЕЙ
# =============================================================================

try:
    from src.utils.email_validator import validate_email
    from src.utils.rate_limiter import check_and_wait, get_limiter
    from src.utils.email_db import get_db

    _modules_ok = True
except ImportError as e:
    _modules_ok = False
    _import_error = str(e)

# =============================================================================
# ОТЛОЖЕННАЯ ЗАГРУЗКА КОНФИГА
# =============================================================================

_config = None


def _load_config():
    """Загружает конфигурацию при первом вызове."""
    global _config
    if _config is not None:
        return _config

    try:
        from dotenv import load_dotenv

        for path in [".env", "../.env", "../../.env", "/opt/zakupki-stroi/.env"]:
            if os.path.exists(path):
                load_dotenv(path)
                break
    except ImportError:
        pass

    required = [
        "SMTP_HOST",
        "SMTP_PORT",
        "SMTP_LOGIN",       # Основной (для fallback или других задач)
        "SMTP_PASSWORD",
        "SMTP_LOGIN_BOUNCE", # НОВОЕ: Логин для авторизации SMTP
        "SMTP_PASSWORD_BOUNCE", # НОВОЕ: Пароль для авторизации SMTP
        "FROM_NAME",
        "FROM_EMAIL",
        "REPLY_TO",
        "UNSUBSCRIBE_EMAIL",
        "BOUNCE_EMAIL",
    ]
    
    missing = [v for v in required if not os.environ.get(v)]
    if missing:
        raise RuntimeError(
            f"Отсутствуют переменные окружения: {', '.join(missing)}. "
            f"Проверь .env файл. Особенно важны SMTP_LOGIN_BOUNCE/PASSWORD для корректной работы бонсов."
        )

    _config = {
        "SMTP_HOST": os.environ["SMTP_HOST"],
        "SMTP_PORT": int(os.environ["SMTP_PORT"]),
        
        # Основные креды (могут использоваться где-то еще, но для отправки берем bounce)
        "SMTP_USER_MAIN": os.environ["SMTP_LOGIN"],
        "SMTP_PASS_MAIN": os.environ["SMTP_PASSWORD"],
        
        # Специальные креды для отправки (чтобы Return-Path совпадал с логином)
        "SMTP_USER_BOUNCE": os.environ["SMTP_LOGIN_BOUNCE"],
        "SMTP_PASS_BOUNCE": os.environ["SMTP_PASSWORD_BOUNCE"],
        
        "FROM_NAME": os.environ["FROM_NAME"],
        "FROM_EMAIL": os.environ["FROM_EMAIL"],
        "REPLY_TO": os.environ["REPLY_TO"],
        "UNSUBSCRIBE_EMAIL": os.environ["UNSUBSCRIBE_EMAIL"],
        "BOUNCE_EMAIL": os.environ["BOUNCE_EMAIL"],
        "TELEGRAM_BOT_TOKEN": os.environ.get("TELEGRAM_BOT_TOKEN", ""),
        "ADMIN_CHAT_ID": os.environ.get("ADMIN_CHAT_ID", ""),
    }
    return _config


# =============================================================================
# ЛОГИРОВАНИЕ
# =============================================================================

DATA_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data"
)
os.makedirs(DATA_DIR, exist_ok=True)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.FileHandler(
            os.path.join(DATA_DIR, "stroi_email_v2.log"), encoding="utf-8"
        ),
        logging.StreamHandler(),
    ],
)
logger = logging.getLogger("stroi_sender_v2")


# =============================================================================
# 5 ШАБЛОНОВ ПИСЕМ (без изменений, сокращено для читаемости)
# =============================================================================

EMAIL_SUBJECTS = [
    "Документы по контракту",
    "Документы на объект",
    "Документы после подписания контракта",
    "Оформление документов для работ",
    "Пакет документов",
]

EMAIL_TEMPLATES = [
    """{{org_name}}, добрый день.\n\nКонтракт {{contract_number}} на {{contract_price}} ₽ — серьёзный объём. \nДокументы по охране труда, пожарной безопасности и обучение персонала \nна строительной площадке здесь критичны: штрафы от 30 000 ₽ \nза отсутствие инструкций или просроченные допуски.\n\nРешение за 1–2 дня:\n\nБАЗА — 5 900 ₽: до 3 приказов, до 5 инструкций, 3 журнала, обучение 1 человека.\nОПТИМАЛ — 12 900 ₽: всё из БАЗЫ + 2 наряд-допуска, обучение 2 человек.\nМАКСИМУМ — 24 900 ₽: всё из ОПТИМАЛА + ППР/техкарта, обучение ещё 2 человек.\n\nДополнительно: обучение по программам — 600 ₽/человека, диплом — 5 000 ₽, \nдоп.приказ — 490 ₽. При заказе всех программ обучения — скидка 5%.\n\nФилиалы в 10+ городах, выезд по стране.\n\n89221225564 (Макс, ТГ, WhatsApp)\ncorp@acesafety.ru""",
    """{{org_name}}, добрый день.\n\nОтправлял вам письмо по контракту {{contract_number}} — возможно, утонуло в потоке.\n\nКоротко: закрываем охрану труда, пожарку и обучение на стройплощадке \nот 5 900 ₽ за 1–2 дня.\n\nБАЗА — 5 900 ₽: приказы, инструкции, журналы, обучение 1 человека.\nОПТИМАЛ — 12 900 ₽: + 2 наряд-допуска, обучение 2 человек.\nМАКСИМУМ — 24 900 ₽: + ППР/техкарта, обучение 4 человек.\n\nДополнительно: обучение — 600 ₽/программу, диплом — 5 000 ₽. \nПри полном комплексе обучения — скидка 5%.\n\n89221225564 (Макс, ТГ, WhatsApp)\ncorp@acesafety.ru""",
    """{{org_name}}, привет.\n\nКонтракт {{contract_number}} подписан — дальше понадобятся документы \nпо охране труда, пожарной безопасности и обучению на стройплощадке.\n\nВот что предлагаю:\n\nБАЗА — 5 900 ₽ (1–2 дня): минимальный рабочий комплект.\nОПТИМАЛ — 12 900 ₽ (2–3 дня): с нарядами и обучением 2 человек.\nМАКСИМУМ — 24 900 ₽ (3–4 дня): полный набор с ППР и обучением 4 человек.\n\nНужно отдельно — обучение 600 ₽/человека, диплом 5 000 ₽, \nдоп.приказы и инструкции тоже есть. \nПри заказе всех программ обучения — минус 5%.\n\nЕсли сейчас не готовы — ок, напишите «позже», напомню за неделю до выхода на объект.\n\n89221225564 (Макс, ТГ, WhatsApp)\ncorp@acesafety.ru""",
    """{{org_name}}, добрый день.\n\nПо контракту {{contract_number}} на {{contract_price}} ₽ — серьёзный объём. \nДокументы по охране труда и обучение персонала на стройплощадке критичны: \nштрафы от 30 000 ₽ за отсутствие инструкций или просроченные допуски.\n\nЧтобы было удобно, три готовых решения:\n\n• БАЗА — 5 900 ₽ (1–2 дня): приказы, инструкции, журналы, обучение 1 человека\n• ОПТИМАЛ — 12 900 ₽ (2–3 дня): + 2 наряд-допуска, обучение 2 человек\n• МАКСИМУМ — 24 900 ₽ (3–4 дня): + ППР/техкарта, обучение 4 человек\n\nДополнительно: обучение — 600 ₽/программу, диплом — 5 000 ₽, доп.приказ — 490 ₽. \nПри комплексном обучении — скидка 5%.\n\nФилиалы в 10+ городах, выезд по стране.\n\n89221225564 (Макс, ТГ, WhatsApp)\ncorp@acesafety.ru""",
    """{{org_name}}.\n\nКонтракт {{contract_number}}. Документы для стройплощадки — от 5 900 ₽, 1–2 дня.\n\nБАЗА — 5 900 ₽ | ОПТИМАЛ — 12 900 ₽ | МАКСИМУМ — 24 900 ₽\n\nПриказы, инструкции, журналы, наряды, ППР, обучение. \nДоп. обучение — 600 ₽/программу, диплом — 5 000 ₽. Скидка 5% на полный комплекс.\n\n89221225564 (Макс, ТГ, WhatsApp)\ncorp@acesafety.ru""",
]


# =============================================================================
# РОТАЦИЯ ШАБЛОНОВ
# =============================================================================

TEMPLATE_STATE_FILE = os.path.join(DATA_DIR, "template_rotation_v2.json")


def load_template_state() -> int:
    if os.path.exists(TEMPLATE_STATE_FILE):
        try:
            with open(TEMPLATE_STATE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                return data.get("last_index", -1)
        except Exception:
            pass
    return -1


def save_template_state(index: int):
    with open(TEMPLATE_STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(
            {"last_index": index, "updated": datetime.now().isoformat()},
            f,
            ensure_ascii=False,
            indent=2,
        )


def get_next_template() -> tuple:
    last_index = load_template_state()
    next_index = (last_index + 1) % len(EMAIL_TEMPLATES)
    save_template_state(next_index)
    return EMAIL_SUBJECTS[next_index], EMAIL_TEMPLATES[next_index]


# =============================================================================
# ПЕРСОНАЛИЗАЦИЯ
# =============================================================================


def render_template(
    template: str,
    org_name: str = "",
    contract_number: str = "",
    contract_price: str = "",
) -> str:
    return (
        template.replace("{{org_name}}", org_name or "Организация")
        .replace("{{contract_number}}", contract_number or "")
        .replace("{{contract_price}}", contract_price or "")
    )


# =============================================================================
# СОЗДАНИЕ ПИСЬМА
# =============================================================================


def create_email(
    cfg, to_email: str, subject: str, body_text: str, body_html: str = None
):
    msg = MIMEMultipart("alternative")
    clean_subject = re.sub(
        r"[\U0001F600-\U0001F64F\U0001F300-\U0001F5FF\U0001F680-\U0001F6FF"
        r"\U0001F1E0-\U0001F1FF\U00002702-\U000027B0\U000024C2-\U0001F251]+",
        "",
        subject,
    )
    msg["Subject"] = clean_subject.strip()
    # ВИДИМЫЙ ОТПРАВИТЕЛЬ: stroi@acesafety.ru
    msg["From"] = f"{cfg['FROM_NAME']} <{cfg['FROM_EMAIL']}>"
    msg["To"] = to_email.strip().lower()
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain="acesafety.ru")
    msg["Reply-To"] = cfg["REPLY_TO"]  # ← ответы от поставщиков
    msg["List-Unsubscribe"] = f"<mailto:{cfg['UNSUBSCRIBE_EMAIL']}>"
    msg["Precedence"] = "bulk"
    msg["Feedback-ID"] = "stroi:campaign1:acesafety"
    # ТЕХНИЧЕСКИЙ АДРЕС (RETURN-PATH): bounces@acesafety.ru
    # Этот заголовок часто игнорируется серверами, если Envelope From другой.
    # Поэтому мы будем менять логику ниже в sendmail().
    msg["Return-Path"] = cfg["BOUNCE_EMAIL"] 
    
    msg.attach(MIMEText(body_text, "plain", "utf-8"))
    if body_html:
        msg.attach(MIMEText(body_html, "html", "utf-8"))
    return msg


# =============================================================================
# TELEGRAM УВЕДОМЛЕНИЯ
# =============================================================================


def send_telegram_notification(message: str, cfg: dict = None):
    """Отправляет уведомление в Telegram."""
    if not cfg:
        try:
            cfg = _load_config()
        except Exception:
            return

    token = cfg.get("TELEGRAM_BOT_TOKEN")
    chat_id = cfg.get("ADMIN_CHAT_ID")
    if not token or not chat_id:
        return

    try:
        import requests

        url = f"https://api.telegram.org/bot{token}/sendMessage"
        payload = {
            "chat_id": chat_id,
            "text": message,
            "parse_mode": "HTML",
        }
        requests.post(url, json=payload, timeout=10)
    except Exception as e:
        logger.warning(f"⚠️ Не удалось отправить в Telegram: {e}")


# =============================================================================
# ОСНОВНАЯ ФУНКЦИЯ ОТПРАВКИ
# =============================================================================


def send_email(
    to_email: str,
    subject: str = None,
    body_text: str = None,
    body_html: str = None,
    org_name: str = None,
    contract_number: str = None,
    contract_price: str = None,
    template_index: int = None,
    source: str = None,
) -> dict:
    """
    Отправить одно письмо с полной валидацией и rate limiting.
    Возвращает: {"success": bool, "error": str, "status": str, ...}
    """
    result = {
        "success": False,
        "error": None,
        "status": "pending",
        "email": to_email,
        "template_index": template_index,
    }
    to_email = to_email.lower().strip()

    # -------------------------------------------------------------------------
    # 1. Проверка модулей
    # -------------------------------------------------------------------------
    if not _modules_ok:
        result["error"] = f"Модули не загружены: {_import_error}"
        result["status"] = "error_modules"
        logger.error(result["error"])
        return result

    # -------------------------------------------------------------------------
    # 2. Загрузка конфига
    # -------------------------------------------------------------------------
    try:
        cfg = _load_config()
    except RuntimeError as e:
        result["error"] = str(e)
        result["status"] = "error_config"
        logger.error(f"❌ {e}")
        return result

    db = get_db()

    # -------------------------------------------------------------------------
    # 3. Валидация email
    # -------------------------------------------------------------------------
    is_valid, reason, val_details = validate_email(to_email, use_cache=True)
    if not is_valid:
        result["error"] = f"Валидация не пройдена: {reason}"
        result["status"] = "invalid"
        logger.info(f"❌ Пропущен (валидация): {to_email} — {reason}")
        db.log_send(to_email, "invalid", template_index=template_index, subject=subject)
        return result

    # -------------------------------------------------------------------------
    # 4. Проверка blacklist / deduplication
    # -------------------------------------------------------------------------
    if db.is_blacklisted(to_email):
        result["error"] = "Email в blacklist (dead или unsubscribed)"
        result["status"] = "blacklist"
        logger.info(f"🚫 Пропущен (blacklist): {to_email}")
        db.log_send(
            to_email,
            "skipped_blacklist",
            template_index=template_index,
            subject=subject,
        )
        return result

    if db.was_sent_today(to_email):
        result["error"] = "Уже отправлено сегодня"
        result["status"] = "duplicate"
        logger.info(f"🔁 Пропущен (duplicate): {to_email}")
        db.log_send(
            to_email,
            "skipped_duplicate",
            template_index=template_index,
            subject=subject,
        )
        return result

    # -------------------------------------------------------------------------
    # 5. Rate limiting
    # -------------------------------------------------------------------------
    can_send, msg = check_and_wait(to_email)
    if not can_send:
        result["error"] = f"Rate limit: {msg}"
        result["status"] = "rate_limited"
        logger.warning(f"⏳ {msg}")
        db.log_send(
            to_email,
            "bounce_rate_limit",
            template_index=template_index,
            subject=subject,
        )
        return result

    # -------------------------------------------------------------------------
    # 6. Автовыбор шаблона
    # -------------------------------------------------------------------------
    if subject is None or body_text is None:
        subject, template = get_next_template()
        body_text = render_template(
            template,
            org_name=org_name or "",
            contract_number=contract_number or "",
            contract_price=contract_price or "",
        )
        template_index = load_template_state()
        result["template_index"] = template_index
        logger.info(f"📋 Шаблон #{template_index + 1}: {subject}")

    # -------------------------------------------------------------------------
    # 7. Формирование письма
    # -------------------------------------------------------------------------
    msg_obj = create_email(cfg, to_email, subject, body_text, body_html)

    # -------------------------------------------------------------------------
    # 8. Отправка через SMTP (ИСПРАВЛЕННАЯ ЛОГИКА АВТОРИЗАЦИИ)
    # -------------------------------------------------------------------------
    try:
        if cfg["SMTP_PORT"] == 465:
            context = ssl.create_default_context()
            server = smtplib.SMTP_SSL(
                cfg["SMTP_HOST"], cfg["SMTP_PORT"], context=context, timeout=30
            )
        else:
            server = smtplib.SMTP(cfg["SMTP_HOST"], cfg["SMTP_PORT"], timeout=30)
            server.starttls()

        # *** КЛЮЧЕВОЕ ИЗМЕНЕНИЕ ***
        # Мы авторизуемся под пользователем bounces@acesafety.ru
        # Это заставляет сервер BeGet принять наш Envelope From как bounces@...
        auth_user = cfg["SMTP_USER_BOUNCE"]
        auth_pass = cfg["SMTP_PASS_BOUNCE"]

        logger.debug(f"🔐 Attempting SMTP login as: {auth_user}")
        server.login(auth_user, auth_pass)

        # *** КЛЮЧЕВОЕ ИЗМЕНЕНИЕ ***
        # Первый аргумент sendmail (from_addr) ДОЛЖЕН совпадать с логином выше.
        # Тогда Return-Path будет правильным.
        server.sendmail(
            from_addr=auth_user,      # <-- bounces@acesafety.ru (Technical Sender)
            to_addrs=[to_email],      
            msg=msg_obj.as_string()   # <-- Внутри письма From: stroi@acesafety.ru
        )

        server.quit()

        # Успех!
        logger.info(f"✅ Отправлено: {to_email} (via {auth_user})")
        db.log_send(to_email, "sent", template_index=template_index, subject=subject)
        db.mark_sent_today(to_email)
        db.increment_sent(to_email)
        db.update_domain_stats(to_email.split("@")[1], sent=True)
        get_limiter().record_send(to_email)
        get_limiter().reset_rate_limit(to_email)

        result["success"] = True
        result["status"] = "sent"

    except smtplib.SMTPRecipientsRefused as e:
        # Обработка bounce на этапе SMTP
        has_soft = False
        has_rate_limit = False
        has_hard = False
        details = []

        for recipient, (code, msg_err) in e.recipients.items():
            details.append(f"{recipient}: {code} {msg_err}")
            err_lower = msg_err.lower()
            if code == 421 or "rate" in err_lower or "too many" in err_lower:
                has_rate_limit = True
            elif "full" in err_lower or "quota" in err_lower or code == 422:
                has_soft = True
            else:
                has_hard = True

        detail_str = "; ".join(details)

        if has_rate_limit:
            pause = get_limiter().handle_rate_limit(to_email, detail_str)
            result["error"] = f"Rate limit: {detail_str}"
            result["status"] = "bounce_rate_limit"
            db.log_send(
                to_email,
                "bounce_rate_limit",
                template_index=template_index,
                subject=subject,
                error_code=str(code),
                error_message=detail_str,
            )
            logger.warning(f"⏳ Rate limit: {to_email} — пауза {pause:.0f}с")

        elif has_soft:
            db.increment_bounce(to_email, is_soft=True)
            db.update_domain_stats(to_email.split("@")[1], bounce=True, is_hard=False)
            result["error"] = f"Soft bounce: {detail_str}"
            result["status"] = "bounce_soft"
            db.log_send(
                to_email,
                "bounce_soft",
                template_index=template_index,
                subject=subject,
                error_code=str(code),
                error_message=detail_str,
            )
            logger.warning(f"⚠️ Soft bounce: {to_email} — {detail_str}")

        else:
            db.set_status(to_email, "dead", notes=f"Hard bounce SMTP: {detail_str}")
            db.increment_bounce(to_email, is_soft=False)
            db.update_domain_stats(to_email.split("@")[1], bounce=True, is_hard=True)
            result["error"] = f"Hard bounce: {detail_str}"
            result["status"] = "bounce_hard"
            db.log_send(
                to_email,
                "bounce_hard",
                template_index=template_index,
                subject=subject,
                error_code=str(code),
                error_message=detail_str,
            )
            logger.error(f"🚫 Hard bounce: {to_email} — {detail_str}")

    except smtplib.SMTPResponseException as e:
        code = getattr(e, "smtp_code", 0)
        msg_err = str(e)

        if code == 535:
            result["error"] = f"Auth error: {msg_err}. Check SMTP_PASSWORD_BOUNCE!"
            result["status"] = "auth_error"
            db.log_send(
                to_email,
                "error",
                template_index=template_index,
                subject=subject,
                error_code=str(code),
                error_message=msg_err,
            )
            logger.error(f"❌ Auth error ({code}): {to_email}")
        elif code == 421 or "rate" in msg_err.lower():
            pause = get_limiter().handle_rate_limit(to_email, msg_err)
            result["error"] = f"Rate limit: {msg_err}"
            result["status"] = "bounce_rate_limit"
            db.log_send(
                to_email,
                "bounce_rate_limit",
                template_index=template_index,
                subject=subject,
                error_code=str(code),
                error_message=msg_err,
            )
            logger.warning(f"⏳ Rate limit ({code}): {to_email} — пауза {pause:.0f}с")
        else:
            result["error"] = f"SMTP error {code}: {msg_err}"
            result["status"] = "error"
            db.log_send(
                to_email,
                "error",
                template_index=template_index,
                subject=subject,
                error_code=str(code),
                error_message=msg_err,
            )
            logger.error(f"❌ SMTP error ({code}): {to_email} — {msg_err}")

    except Exception as e:
        msg_err = str(e).lower()
        network_patterns = [
            "timeout",
            "connection",
            "dns",
            "network",
            "unreachable",
            "refused",
        ]
        if any(p in msg_err for p in network_patterns):
            result["error"] = f"Network error: {str(e)}"
            result["status"] = "bounce_soft_network"
            db.log_send(
                to_email,
                "bounce_soft_network",
                template_index=template_index,
                subject=subject,
                error_message=str(e),
            )
            logger.warning(f"⚠️ Network error: {to_email} — {e}")
        else:
            result["error"] = str(e)
            result["status"] = "error"
            db.log_send(
                to_email,
                "error",
                template_index=template_index,
                subject=subject,
                error_message=str(e),
            )
            logger.error(f"❌ Error: {to_email} — {e}")

    return result


# =============================================================================
# МАССОВАЯ ОТПРАВКА
# =============================================================================


def send_batch(
    recipients: list,
    subject: str = None,
    body_text: str = None,
    body_html: str = None,
) -> dict:
    """
    Массовая рассылка с полной статистикой.
    Возвращает: {"total": N, "sent": N, "invalid": N, ...}
    """
    stats = {
        "total": len(recipients),
        "sent": 0,
        "invalid": 0,
        "blacklist": 0,
        "duplicate": 0,
        "rate_limited": 0,
        "bounce_hard": 0,
        "bounce_soft": 0,
        "bounce_rate_limit": 0,
        "error": 0,
    }

    for email in recipients:
        res = send_email(
            email, subject=subject, body_text=body_text, body_html=body_html
        )
        status = res.get("status", "error")
        if status in stats:
            stats[status] = stats.get(status, 0) + 1
        else:
            stats["error"] += 1

    # Telegram-отчёт
    report = (
        f"📊 <b>Рассылка завершена</b>\n\n"
        f"Всего: {stats['total']}\n"
        f"✅ Отправлено: {stats['sent']}\n"
        f"❌ Невалидно: {stats['invalid']}\n"
        f"🚫 Blacklist: {stats['blacklist']}\n"
        f"🔁 Дубликаты: {stats['duplicate']}\n"
        f"⏳ Rate limit: {stats['rate_limited']}\n"
        f"🚫 Hard bounce: {stats['bounce_hard']}\n"
        f"⚠️ Soft bounce: {stats['bounce_soft']}\n"
        f"⏳ Bounce rate limit: {stats['bounce_rate_limit']}\n"
        f"❌ Ошибки: {stats['error']}"
    )
    send_telegram_notification(report)
    logger.info(f"📊 Итоги рассылки: {stats}")

    return stats


# =============================================================================
# СТАТИСТИКА
# =============================================================================


def get_stats() -> dict:
    """Возвращает полную статистику из базы."""
    db = get_db()
    email_stats = db.get_stats()
    limiter = get_limiter()

    return {
        "emails": email_stats,
        "rate_limiter": limiter.get_stats(),
        "domains": db.get_domain_stats(),
    }


def get_daily_report() -> str:
    """Формирует текстовый отчёт за сегодня."""
    db = get_db()
    today = datetime.now().strftime("%Y-%m-%d")

    conn = db._get_conn()
    cursor = conn.execute(
        """SELECT status, COUNT(*) FROM send_log
           WHERE date(sent_at) = ? GROUP BY status""",
        (today,),
    )
    today_stats = {row[0]: row[1] for row in cursor.fetchall()}

    total = sum(today_stats.values())
    sent = today_stats.get("sent", 0)
    bounced = sum(v for k, v in today_stats.items() if k.startswith("bounce"))

    return (
        f"📊 Отчёт за {today}\n"
        f"Всего попыток: {total}\n"
        f"✅ Отправлено: {sent}\n"
        f"🚫 Bounce: {bounced}\n"
        f"📈 Успешность: {sent/total*100:.1f}%"
        if total > 0
        else "Нет данных"
    )


# =============================================================================
# ОБРАТНАЯ СОВМЕСТИМОСТЬ (для старых вызовов)
# =============================================================================

# Алиасы для совместимости со старым кодом
get_email_stats = get_stats


def send_email_compat(
    to_email: str,
    subject: str = None,
    body_text: str = None,
    body_html: str = None,
    org_name: str = None,
    contract_number: str = None,
    contract_price: str = None,
) -> tuple:
    """
    Обратносовместимый интерфейс (возвращает bool, str).
    Для замены старых вызовов без переписывания.
    """
    res = send_email(
        to_email=to_email,
        subject=subject,
        body_text=body_text,
        body_html=body_html,
        org_name=org_name,
        contract_number=contract_number,
        contract_price=contract_price,
    )
    if res["success"]:
        return True, "Успешно отправлено"
    return False, res.get("error", "Unknown error")
