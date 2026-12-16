#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
test_v2_modules.py — Тестовый скрипт для проверки новых модулей v3.2.
Версия: 2026-06-29

Проверяет:
  1. email_db.py — SQLite-база
  2. email_validator.py — валидация email
  3. rate_limiter.py — задержки и лимиты
  4. bounce_processor.py — парсинг bounce (без IMAP, на файлах)
  5. stroi_email_sender_v2.py — отправка (с защитой от реальной отправки)

Запуск:
    python test_v2_modules.py

Безопасность:
    - Реальная отправка писем отключена по умолчанию (TEST_MODE=True)
    - Для реальной отправки на тестовую почту: TEST_MODE=False
"""

import sys
import os
import re
import json
import time
import tempfile

# Добавляем путь к проекту
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from loguru import logger

logger.remove()
logger.add(sys.stdout, level="INFO", format="<level>{level: <8}</level> | {message}")

# ═══════════════════════════════════════════════════════════════════════════
# КОНФИГУРАЦИЯ ТЕСТА
# ═══════════════════════════════════════════════════════════════════════════

TEST_MODE = True  # True = фейковая отправка (без SMTP), False = реальная отправка
TEST_EMAIL = "kostyan.babushkin@list.ru"
TEST_EMAIL_INVALID = "invalid.email@nonexistentdomain12345.ru"
TEST_EMAIL_DISPOSABLE = "test@10minutemail.com"
TEST_EMAIL_CORP = "test@sovcombank.ru"

# ═══════════════════════════════════════════════════════════════════════════
# ТЕСТ 1: email_db.py
# ═══════════════════════════════════════════════════════════════════════════


def test_email_db():
    """Тестирует SQLite-базу."""
    logger.info("\n" + "=" * 70)
    logger.info("🧪 ТЕСТ 1: email_db.py — SQLite-база")
    logger.info("=" * 70)

    try:
        from src.utils.email_db import get_db

        # Создаём временную базу для теста
        db_path = os.path.join(tempfile.gettempdir(), "test_email_status.db")
        if os.path.exists(db_path):
            os.remove(db_path)

        db = get_db(db_path)
        logger.info(f"✅ База создана: {db_path}")

        # Тест: добавление email
        db.add_email("test1@mail.ru", status="active")
        db.add_email("test2@yandex.ru", status="active")
        db.add_email("test3@gmail.com", status="dead")
        logger.info("✅ Добавлены 3 тестовых адреса")

        # Тест: получение
        row = db.get_email("test1@mail.ru")
        assert row is not None, "Email не найден"
        assert row["status"] == "active", "Неверный статус"
        logger.info(f"✅ Получение email: {row['email']} = {row['status']}")

        # Тест: обновление статуса
        db.set_status("test1@mail.ru", "dead", notes="Тестовый dead")
        row = db.get_email("test1@mail.ru")
        assert row["status"] == "dead", "Статус не обновился"
        logger.info(f"✅ Обновление статуса: {row['status']}")

        # Тест: blacklist
        assert db.is_blacklisted("test1@mail.ru") == True, "Должен быть в blacklist"
        assert (
            db.is_blacklisted("test2@yandex.ru") == False
        ), "Не должен быть в blacklist"
        logger.info("✅ Проверка blacklist работает")

        # Тест: daily_sent
        assert db.was_sent_today("test2@yandex.ru") == False, "Не должен быть отправлен"
        db.mark_sent_today("test2@yandex.ru")
        assert db.was_sent_today("test2@yandex.ru") == True, "Должен быть отправлен"
        logger.info("✅ Deduplication (daily_sent) работает")

        # Тест: bounce
        db.increment_bounce("test2@yandex.ru", is_soft=True)
        row = db.get_email("test2@yandex.ru")
        assert row["soft_bounce_streak"] == 1, "Soft bounce не записался"
        logger.info(f"✅ Soft bounce: streak={row['soft_bounce_streak']}")

        db.increment_bounce("test2@yandex.ru", is_soft=True)
        db.increment_bounce("test2@yandex.ru", is_soft=True)
        row = db.get_email("test2@yandex.ru")
        assert row["status"] == "dead", "3 soft bounce должны = dead"
        logger.info(f"✅ 3 soft bounce = dead: {row['status']}")

        # Тест: статистика
        stats = db.get_stats()
        logger.info(f"✅ Статистика: {stats}")

        # Тест: domain_stats
        db.update_domain_stats("mail.ru", sent=True)
        db.update_domain_stats("mail.ru", bounce=True, is_hard=True)
        domain_stats = db.get_domain_stats("mail.ru")
        logger.info(f"✅ Domain stats: {domain_stats}")

        # Тест: validation_cache
        db.set_validation_cache("cached@test.ru", is_valid=True, has_mx=True)
        cached = db.get_validation_cache("cached@test.ru")
        assert cached is not None, "Кэш не сохранился"
        assert cached["is_valid"] == 1, "Кэш невалиден"
        logger.info("✅ Validation cache работает")

        # Не удаляем базу — она нужна для следующих тестов
        logger.info("✅ База оставлена для следующих тестов")

        return True, "Все тесты email_db пройдены"

    except Exception as e:
        logger.error(f"❌ Ошибка в email_db: {e}")
        import traceback

        logger.error(traceback.format_exc())
        return False, str(e)


# ═══════════════════════════════════════════════════════════════════════════
# ТЕСТ 2: email_validator.py
# ═══════════════════════════════════════════════════════════════════════════


def test_email_validator():
    """Тестирует валидацию email."""
    logger.info("\n" + "=" * 70)
    logger.info("🧪 ТЕСТ 2: email_validator.py — Валидация email")
    logger.info("=" * 70)

    try:
        from src.utils.email_validator import (
            validate_email,
            filter_valid_emails,
            get_validation_stats,
        )

        # Тест 1: валидный email
        is_valid, reason, details = validate_email("test@mail.ru", use_cache=False)
        assert is_valid == True, f"Должен быть валиден: {reason}"
        logger.info(f"✅ Валидный: test@mail.ru — {reason}")

        # Тест 2: невалидный формат
        is_valid, reason, details = validate_email("invalid-email", use_cache=False)
        assert is_valid == False, "Должен быть невалиден"
        logger.info(f"✅ Невалидный формат: 'invalid-email' — {reason}")

        # Тест 3: несуществующий домен (без MX)
        is_valid, reason, details = validate_email(
            "test@nonexistentdomain12345.ru", use_cache=False
        )
        assert is_valid == False, "Должен быть невалиден (нет MX)"
        logger.info(f"✅ Нет MX: test@nonexistentdomain12345.ru — {reason}")

        # Тест 4: одноразовый email
        is_valid, reason, details = validate_email(
            "test@10minutemail.com", use_cache=False
        )
        assert is_valid == False, "Должен быть невалиден (disposable)"
        assert details["is_disposable"] == True, "Должен быть помечен как disposable"
        logger.info(f"✅ Disposable: test@10minutemail.com — {reason}")

        # Тест 5: кэш
        is_valid1, _, _ = validate_email("cache-test@gmail.com", use_cache=True)
        is_valid2, _, details2 = validate_email("cache-test@gmail.com", use_cache=True)
        assert details2["from_cache"] == True, "Должен быть из кэша"
        logger.info(f"✅ Кэш: второй запрос из кэша = {details2['from_cache']}")

        # Тест 6: пакетная валидация
        emails = [
            "valid1@mail.ru",
            "valid2@yandex.ru",
            "invalid-email",
            "test@10minutemail.com",
            "test@nonexistentdomain12345.ru",
        ]
        results = get_validation_stats(emails, use_cache=False)
        logger.info(f"✅ Пакетная валидация: {results}")
        assert results["valid"] == 2, f"Должно быть 2 валидных, а не {results['valid']}"
        assert (
            results["invalid"] == 3
        ), f"Должно быть 3 невалидных, а не {results['invalid']}"

        # Тест 7: фильтрация
        valid_only = filter_valid_emails(emails, use_cache=False)
        assert len(valid_only) == 2, f"Должно быть 2 валидных, а не {len(valid_only)}"
        logger.info(f"✅ Фильтрация: {valid_only}")

        return True, "Все тесты email_validator пройдены"

    except Exception as e:
        logger.error(f"❌ Ошибка в email_validator: {e}")
        import traceback

        logger.error(traceback.format_exc())
        return False, str(e)


# ═══════════════════════════════════════════════════════════════════════════
# ТЕСТ 3: rate_limiter.py
# ═══════════════════════════════════════════════════════════════════════════


def test_rate_limiter():
    """Тестирует rate limiter."""
    logger.info("\n" + "=" * 70)
    logger.info("🧪 ТЕСТ 3: rate_limiter.py — Rate limiting")
    logger.info("=" * 70)

    try:
        from src.utils.rate_limiter import get_limiter, check_and_wait, get_delay
        from src.utils.email_db import get_db

        # Инициализируем тестовую базу
        db_path = os.path.join(tempfile.gettempdir(), "test_rate_limiter.db")
        if os.path.exists(db_path):
            os.remove(db_path)
        get_db(db_path)

        limiter = get_limiter()
        logger.info("✅ RateLimiter создан")

        # Тест 1: задержка для разных доменов
        delay_corp = get_delay("test@sovcombank.ru")
        delay_gmail = get_delay("test@gmail.com")
        delay_default = get_delay("test@example.com")
        logger.info(
            f"✅ Задержки: corp={delay_corp:.1f}с, gmail={delay_gmail:.1f}с, default={delay_default:.1f}с"
        )
        assert delay_corp >= delay_gmail, "Корп. должен быть медленнее Gmail"

        # Тест 2: глобальный лимит
        can_send, wait = limiter.check_global_limit()
        logger.info(f"✅ Глобальный лимит: can_send={can_send}, wait={wait:.1f}с")

        # Тест 3: запись отправки
        limiter.record_send("test@gmail.com")
        stats = limiter.get_stats()
        logger.info(f"✅ Статистика после отправки: {stats}")
        assert stats["hourly_sent"] >= 1, "Должна быть 1 отправка"

        # Тест 4: rate limit обработка
        pause = limiter.handle_rate_limit("test@gmail.com", "too many messages")
        logger.info(f"✅ Rate limit пауза: {pause:.0f}с")
        assert pause > 0, "Пауза должна быть > 0"

        # Тест 5: проверка блокировки домена
        is_blocked, until = limiter.is_domain_blocked("test@gmail.com")
        logger.info(f"✅ Блокировка gmail: {is_blocked}")
        assert is_blocked == False, "Gmail не должен быть заблокирован"

        # Тест 6: блокировка после bounce
        limiter.handle_bounce("test@bad-domain.ru", is_hard=True)
        limiter.handle_bounce("test@bad-domain.ru", is_hard=True)
        limiter.handle_bounce("test@bad-domain.ru", is_hard=True)
        limiter.handle_bounce("test@bad-domain.ru", is_hard=True)
        limiter.handle_bounce("test@bad-domain.ru", is_hard=True)
        is_blocked, until = limiter.is_domain_blocked("test@bad-domain.ru")
        logger.info(f"✅ Блокировка после 5 bounce: {is_blocked}")
        assert is_blocked == True, "Должен быть заблокирован после 5 bounce"

        # Тест 7: check_and_wait
        can_send, msg = check_and_wait("test@example.com")
        logger.info(f"✅ check_and_wait: {can_send}, {msg}")
        assert can_send == True, "Должно быть можно отправлять"

        return True, "Все тесты rate_limiter пройдены"

    except Exception as e:
        logger.error(f"❌ Ошибка в rate_limiter: {e}")
        import traceback

        logger.error(traceback.format_exc())
        return False, str(e)


# ═══════════════════════════════════════════════════════════════════════════
# ТЕСТ 4: bounce_processor.py (без IMAP, на файлах)
# ═══════════════════════════════════════════════════════════════════════════


def test_bounce_processor():
    """Тестирует парсинг bounce-писем из .eml файлов."""
    logger.info("\n" + "=" * 70)
    logger.info("🧪 ТЕСТ 4: bounce_processor.py — Парсинг bounce")
    logger.info("=" * 70)

    try:
        from src.utils.bounce_processor import BounceProcessor
        from src.utils.email_db import get_db

        # Инициализируем тестовую базу
        db_path = os.path.join(tempfile.gettempdir(), "test_bounce.db")
        if os.path.exists(db_path):
            os.remove(db_path)
        get_db(db_path)

        # Создаём тестовые .eml файлы
        temp_dir = tempfile.mkdtemp(prefix="bounce_test_")
        logger.info(f"📁 Тестовая папка: {temp_dir}")

        # Bounce 1: hard (user terminated, Mail.ru)
        eml1 = os.path.join(temp_dir, "bounce_hard.eml")
        with open(eml1, "w", encoding="utf-8") as f:
            f.write("""From: MAILER-DAEMON@mxs.mail.ru
To: bounces@acesafety.ru
Subject: Недоставленная почта
Content-Type: text/plain; charset=utf-8

Пользователь mxs.mail.ru отклонил ваше сообщение.

mikasy@mail.ru (mikasy@mail.ru)

Final-Recipient: rfc822;mikasy@mail.ru
Action: failed
Status: 5.0.0
Diagnostic-Code: smtp;550 Message was not accepted -- invalid mailbox. Local mailbox mikasy@mail.ru is unavailable: user is terminated
""")

        # Bounce 2: soft (mailbox full, Outlook)
        eml2 = os.path.join(temp_dir, "bounce_soft.eml")
        with open(eml2, "w", encoding="utf-8") as f:
            f.write("""From: postmaster@outlook.com
To: bounces@acesafety.ru
Subject: Delivery has failed
Content-Type: text/plain; charset=utf-8

Delivery has failed to these recipients:

dyachenkomv@sovcombank.ru
The recipient's mailbox is full.

Final-Recipient: rfc822;dyachenkomv@sovcombank.ru
Action: failed
Status: 5.2.2
Diagnostic-Code: smtp;554 5.2.2 mailbox full; QuotaExceededException
""")

        # Bounce 3: reputation (spam)
        eml3 = os.path.join(temp_dir, "bounce_reputation.eml")
        with open(eml3, "w", encoding="utf-8") as f:
            f.write("""From: MAILER-DAEMON@mxs.mail.ru
To: bounces@acesafety.ru
Subject: Недоставленная почта
Content-Type: text/plain; charset=utf-8

spam message rejected. Please visit https://help.mail.ru/...

Final-Recipient: rfc822;spammer@mail.ru
Action: failed
Status: 5.0.0
Diagnostic-Code: smtp;550 spam message rejected
""")

        # Auto-reply (не bounce!)
        eml4 = os.path.join(temp_dir, "auto_reply.eml")
        with open(eml4, "w", encoding="utf-8") as f:
            f.write("""From: info@sport-print.ru
To: bounces@acesafety.ru
Subject: Auto-reply: Документы
Content-Type: text/plain; charset=utf-8

Ваше сообщение получено. Менеджер обязательно Вам ответит.

Я в отпуске до 15 июля.

Original-Recipient: rfc822;auto@example.com
""")

        # База уже инициализирована через get_db(db_path)

        # Обрабатываем файлы
        processor = BounceProcessor()
        stats = processor.process_directory(temp_dir)
        logger.info(f"✅ Обработка .eml: {stats}")

        # Проверяем результаты
        assert stats["hard"] >= 1, "Должен быть 1 hard bounce"
        assert stats["soft"] >= 1, "Должен быть 1 soft bounce"
        assert stats["reputation"] >= 1, "Должен быть 1 reputation"
        assert stats["auto_reply"] >= 1, "Должен быть 1 auto_reply"
        logger.info(
            f"✅ Классификация: hard={stats['hard']}, soft={stats['soft']}, reputation={stats['reputation']}, auto_reply={stats['auto_reply']}"
        )

        # Проверяем статусы в базе
        from src.utils.email_db import get_db

        db = get_db()

        email1 = db.get_email("mikasy@mail.ru")
        assert email1 is not None, "mikasy@mail.ru должен быть в базе"
        assert email1["status"] == "dead", f"Должен быть dead, а не {email1['status']}"
        logger.info(f"✅ Hard bounce → dead: {email1['email']} = {email1['status']}")

        email2 = db.get_email("dyachenkomv@sovcombank.ru")
        assert email2 is not None, "dyachenkomv должен быть в базе"
        assert (
            email2["status"] == "temp_fail"
        ), f"Должен быть temp_fail, а не {email2['status']}"
        logger.info(
            f"✅ Soft bounce → temp_fail: {email2['email']} = {email2['status']}"
        )

        email3 = db.get_email("spammer@mail.ru")
        assert email3 is not None, "spammer@mail.ru должен быть в базе"
        assert (
            email3["status"] == "reputation_issue"
        ), f"Должен быть reputation_issue, а не {email3['status']}"
        logger.info(
            f"✅ Reputation → reputation_issue: {email3['email']} = {email3['status']}"
        )

        # Очистка
        db.cleanup_all()  # очищаем таблицы в базе
        db.close()
        import shutil

        shutil.rmtree(temp_dir)
        logger.info("✅ Тестовые файлы удалены")

        return True, "Все тесты bounce_processor пройдены"

    except Exception as e:
        logger.error(f"❌ Ошибка в bounce_processor: {e}")
        import traceback

        logger.error(traceback.format_exc())
        return False, str(e)


# ═══════════════════════════════════════════════════════════════════════════
# ТЕСТ 5: stroi_email_sender_v2.py (без реальной отправки)
# ═══════════════════════════════════════════════════════════════════════════


def test_email_sender_v2():
    """Тестирует новый отправщик (без реальной SMTP-отправки)."""
    logger.info("\n" + "=" * 70)
    logger.info("🧪 ТЕСТ 5: stroi_email_sender_v2.py — Отправщик v2")
    logger.info("=" * 70)

    if TEST_MODE:
        logger.info("⚠️  TEST_MODE=True — реальная отправка отключена")
        logger.info("   Для реальной отправки: TEST_MODE=False")

    try:
        from src.utils.email_db import get_db
        from src.stroi_email_sender import send_email, get_stats

        # Инициализируем тестовую базу
        db_path = os.path.join(tempfile.gettempdir(), "test_sender_v2.db")
        if os.path.exists(db_path):
            os.remove(db_path)
        get_db(db_path)

        # Тест 1: валидация отсекает невалидный email
        result = send_email("invalid-email", org_name="Test")
        assert result["success"] == False, "Должен быть неуспешен"
        assert (
            result["status"] == "invalid"
        ), f"Должен быть invalid, а не {result['status']}"
        logger.info(f"✅ Валидация отсекла: {result['status']} — {result['error']}")

        # Тест 2: disposable email блокируется
        result = send_email("test@10minutemail.com", org_name="Test")
        assert result["success"] == False, "Должен быть неуспешен"
        assert (
            result["status"] == "invalid"
        ), f"Должен быть invalid, а не {result['status']}"
        logger.info(f"✅ Disposable отсекло: {result['status']}")

        # Тест 3: duplicate (дважды на один адрес)
        if not TEST_MODE:
            # Реальная отправка
            result1 = send_email(TEST_EMAIL, org_name="Test Org 1")
            logger.info(f"📧 Отправка 1: {result1['status']}")

            result2 = send_email(TEST_EMAIL, org_name="Test Org 2")
            assert result2["success"] == False, "Должен быть неуспешен (duplicate)"
            assert (
                result2["status"] == "duplicate"
            ), f"Должен быть duplicate, а не {result2['status']}"
            logger.info(f"✅ Duplicate отсекло: {result2['status']}")
        else:
            # Фейковая отправка — проверяем только логику
            logger.info("⚠️  Реальная отправка пропущена (TEST_MODE=True)")
            logger.info("   Чтобы протестировать реальную отправку:")
            logger.info(f"   1. Установите TEST_MODE=False")
            logger.info(f"   2. Убедитесь, что .env настроен на stroi@acesafety.ru")
            logger.info(f"   3. Запустите: python test_v2_modules.py")

        # Тест 4: статистика
        stats = get_stats()
        logger.info(
            f"✅ Статистика: {json.dumps(stats, indent=2, ensure_ascii=False, default=str)}"
        )

        # Очистка
        from src.utils.email_db import get_db

        db = get_db()
        db.close()

        # Удаляем все тестовые базы
        for f in [
            db_path,
            os.path.join(tempfile.gettempdir(), "test_email_status.db"),
            os.path.join(tempfile.gettempdir(), "test_rate_limiter.db"),
            os.path.join(tempfile.gettempdir(), "test_bounce.db"),
        ]:
            if os.path.exists(f):
                os.remove(f)
                logger.info(f"🧹 Удалена тестовая база: {f}")

        return True, "Все тесты email_sender_v2 пройдены"

    except Exception as e:
        logger.error(f"❌ Ошибка в email_sender_v2: {e}")
        import traceback

        logger.error(traceback.format_exc())
        return False, str(e)


# ═══════════════════════════════════════════════════════════════════════════
# ОБЩИЙ ЗАПУСК
# ═══════════════════════════════════════════════════════════════════════════


def run_all_tests():
    """Запускает все тесты."""
    logger.info("\n" + "=" * 70)
    logger.info("🚀 ЗАПУСК ТЕСТОВ НОВЫХ МОДУЛЕЙ v3.2")
    logger.info("=" * 70)
    logger.info(f"📅 Дата: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    logger.info(f"🧪 TEST_MODE: {TEST_MODE}")
    logger.info("=" * 70)

    results = {}

    # Тест 1
    ok, msg = test_email_db()
    results["email_db"] = (ok, msg)

    # Тест 2
    ok, msg = test_email_validator()
    results["email_validator"] = (ok, msg)

    # Тест 3
    ok, msg = test_rate_limiter()
    results["rate_limiter"] = (ok, msg)

    # Тест 4
    ok, msg = test_bounce_processor()
    results["bounce_processor"] = (ok, msg)

    # Тест 5
    ok, msg = test_email_sender_v2()
    results["email_sender_v2"] = (ok, msg)

    # Итоги
    logger.info("\n" + "=" * 70)
    logger.info("📊 ИТОГИ ТЕСТИРОВАНИЯ")
    logger.info("=" * 70)

    passed = 0
    failed = 0
    for name, (ok, msg) in results.items():
        icon = "✅" if ok else "❌"
        logger.info(f"{icon} {name}: {msg}")
        if ok:
            passed += 1
        else:
            failed += 1

    logger.info("=" * 70)
    logger.info(f"Всего: {passed} пройдено, {failed} не пройдено из {len(results)}")
    logger.info("=" * 70)

    if failed == 0:
        logger.info("🎉 ВСЕ ТЕСТЫ ПРОЙДЕНЫ! Модули готовы к использованию.")
    else:
        logger.warning("⚠️  Некоторые тесты не пройдены. Проверьте ошибки выше.")

    return results


if __name__ == "__main__":
    from datetime import datetime

    run_all_tests()
