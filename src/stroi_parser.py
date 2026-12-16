"""
Парсер победителей строительных тендеров (ОКПД2: 41, F, 42, 81, 43)
Версия 3.1 — только Реестр контрактов (44-ФЗ)

Убрано:
  - Реестр закупок (44-ФЗ + 223-ФЗ)
  - ProtocolParser (парсинг PDF протоколов)
  - TenderFilter (фильтрация закупок)
  - ИИ-агент извлечения победителя из протокола
"""

import asyncio
import concurrent.futures
import time
from typing import Any, Dict, Optional

from loguru import logger

from config.settings import settings
from src.models.data_classes import ContractResult, WinnerInfo
from src.parsers.zakupki_api import ZakupkiAPI
from services.notification_service import NotificationService
from src.stroi_cache import StroiCache
from src.stroi_excel_manager import StroiExcelManager


class StroiParser:
    """
    Оркестратор парсинга строительных тендеров.
    Только Реестр контрактов (44-ФЗ).
    """

    OKPD2_CODES = ["41", "F", "42", "81", "43"]

    def __init__(
        self,
        excel_manager: StroiExcelManager,
        stroi_cache: StroiCache,
        bot: Any = None,
        admin_chat_id: Optional[str] = None,
    ):
        self.excel_manager = excel_manager
        self.stroi_cache = stroi_cache
        self.bot = bot
        self.admin_chat_id = admin_chat_id

        proxy = getattr(settings, "proxy_url", None)
        self.zakupki_api = ZakupkiAPI(proxy_url=proxy)
        self.notification = NotificationService(
            excel_manager=excel_manager,
            bot=bot,
            admin_chat_id=admin_chat_id,
        )

        self.session_processed = 0
        self.session_found = 0
        self.found_winners: list[dict] = []

        logger.info("🔧 StroiParser v3.1 initialized (только Реестр контрактов)")

    # =====================================================================
    # ОБРАБОТКА КОНТРАКТА (Реестр контрактов 44-ФЗ)
    # =====================================================================

    def process_contract(self, contract: ContractResult, force: bool = False) -> int:
        """
        Обрабатывает один контракт из Реестра контрактов.
        Returns: 1 — если найден новый поставщик, 0 — иначе
        """
        reestr_number = contract.reestr_number
        logger.info(f"📋 Обрабатываем контракт {reestr_number} (44-ФЗ)")

        if self.stroi_cache.is_processed(reestr_number) and not force:
            logger.debug(f"   ⏭ Контракт {reestr_number} уже в кэше")
            return 0

        self.session_processed += 1

        # Загружаем карточку контракта
        contract_data = self.zakupki_api.parse_contract_card(contract.contract_url)
        if not contract_data or not contract_data.organization:
            logger.info(f"   ⚠️ Поставщик не найден в контракте {reestr_number}")
            return 0

        # Email из карточки
        email = contract_data.email
        if email and "@" in email:
            logger.info(f"   📧 Email из карточки контракта: {email}")
        else:
            logger.info(f"   ⚠️ Email не найден в карточке контракта {reestr_number}")
            email = ""

        # Отправляем КП
        email_sent, email_status = False, "не отправлено"
        if email:
            email_sent, email_status = self.notification.send_email_and_track(
                email=email,
                org_name=contract_data.organization,
                contract_number=reestr_number,
                contract_price=contract_data.contract_price,
                source="contract",
            )

        # Формируем данные
        winner_data = self.notification.build_winner_data(
            identifier=reestr_number,
            contract_url=contract.contract_url,
            organization=contract_data.organization,
            inn=contract_data.inn,
            email=email,
            phone=contract_data.phone,
            publish_date=contract.publish_date,
            confidence=1.0,
            source="contract_registry",
            law_type="44-ФЗ",
            email_sent=email_sent,
            email_status=email_status,
            address=contract_data.address,
            region=contract_data.address,
            status=contract_data.status,
            contract_price=contract_data.contract_price,
            contract_number=reestr_number,
        )

        # Добавляем в кэш
        is_new = self.stroi_cache.add(
            reestr_number=reestr_number,
            contract_number=reestr_number,
            organization=contract_data.organization,
            email=email,
            publish_date=contract.publish_date,
        )

        if is_new:
            self.session_found += 1
            self.found_winners.append(winner_data)

            logger.info(
                f"   🏆 ПОСТАВЩИК ИЗ КОНТРАКТА: {contract_data.organization[:50]}... | "
                f"Email: {email or 'не найден'} | КП: {'✅' if email_sent else '⏭'} | "
                f"Регион: {contract_data.address or 'не указан'}"
            )

            # Сохраняем в Excel
            self.notification.save_winner_to_excel(winner_data)

            # Уведомление в Telegram
            if email:
                winner_info = WinnerInfo(
                    organization=contract_data.organization,
                    inn=contract_data.inn,
                    email=email,
                    phone=contract_data.phone,
                    confidence=1.0,
                    source="contract_registry",
                )
                self.notification.notify_telegram(
                    contract_number=reestr_number,
                    winner=winner_info,
                    contract_url=contract.contract_url,
                    email_sent=email_sent,
                    email_status=email_status,
                    region=contract_data.address,
                )

            return 1

        return 0

    # =====================================================================
    # ПАРАЛЛЕЛЬНЫЙ ЗАПУСК
    # =====================================================================

    def run_parallel(
        self, max_pages: Optional[int] = None, max_workers: Optional[int] = None
    ) -> Dict[str, Any]:
        """
        Основной метод запуска парсинга.
        Только Реестр контрактов (44-ФЗ).
        """
        max_pages_val = max_pages or getattr(settings, "max_parse_pages_stroi", 50)
        max_workers_val = max_workers or getattr(settings, "max_workers_stroi", 3)
        request_delay = getattr(settings, "request_delay_seconds", 6)

        logger.info("=" * 60)
        logger.info("🏗️  ПАРСИНГ СТРОИТЕЛЬНЫХ ТЕНДЕРОВ v3.1")
        logger.info("   Только Реестр контрактов (44-ФЗ)")
        logger.info("=" * 60)
        logger.info(f"   ОКПД2: {', '.join(self.OKPD2_CODES)}")
        logger.info(f"   Период: {getattr(settings, 'publish_days_stroi', 30)} дней")
        logger.info(f"   Потоков: {max_workers_val}, Страниц: {max_pages_val}")
        logger.info(f"   Задержка запросов: {request_delay}с")
        logger.info(f"   📧 Email: только из карточек контрактов")
        logger.info(
            f"   📧 Email КП: {'ВКЛЮЧЕНО' if settings.email_send_enabled else 'ОТКЛЮЧЕНО'}"
        )
        logger.info("=" * 60)

        self.found_winners = []
        self.session_processed = 0
        self.session_found = 0
        self.notification.session_emails_sent = 0
        self.notification.session_emails_failed = 0

        start_time = time.time()

        # ═══════════════════════════════════════════════════════════════════
        # ЭТАП 1: РЕЕСТР КОНТРАКТОВ
        # ═══════════════════════════════════════════════════════════════════
        logger.info("📋 ЭТАП 1: Поиск в Реестре контрактов (44-ФЗ)")
        logger.info("-" * 60)

        contract_pages = getattr(settings, "max_parse_pages_contracts", 20)
        contracts = self.zakupki_api.search_contracts(max_pages=contract_pages)
        contract_search_time = time.time() - start_time

        contracts_found = 0

        if contracts:
            logger.info(
                f"🔍 Найдено {len(contracts)} контрактов за {contract_search_time:.1f} сек"
            )

            with concurrent.futures.ThreadPoolExecutor(
                max_workers=max_workers_val
            ) as executor:
                futures = {
                    executor.submit(self.process_contract, contract): contract
                    for contract in contracts
                }

                for i, future in enumerate(concurrent.futures.as_completed(futures), 1):
                    try:
                        result = future.result(timeout=120)
                        if result:
                            contracts_found += 1

                        if i % 5 == 0 or i == len(contracts):
                            logger.info(
                                f"   📊 Прогресс: {i}/{len(contracts)} | "
                                f"Найдено: {contracts_found} | "
                                f"КП отправлено: {self.notification.session_emails_sent}"
                            )
                    except Exception as e:
                        failed = futures[future]
                        logger.error(
                            f"   ❌ Ошибка контракта {failed.reestr_number}: {e}"
                        )
        else:
            logger.info("📭 Контракты не найдены")

        logger.info(f"✅ Этап 1: {contracts_found} поставщиков из контрактов")
        logger.info("-" * 60)

        # ═══════════════════════════════════════════════════════════════════
        # СОХРАНЕНИЕ И СТАТИСТИКА
        # ═══════════════════════════════════════════════════════════════════
        public_url = None
        try:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            public_url = loop.run_until_complete(self.excel_manager.force_save())
            loop.close()
            if public_url:
                logger.info(f"🔗 Публичная ссылка: {public_url}")
        except Exception as e:
            logger.error(f"❌ Ошибка сохранения на Яндекс.Диск: {e}")

        total_time = time.time() - start_time
        cache_stats = self.stroi_cache.get_stats()
        email_stats = self.notification.get_email_stats()

        logger.info("=" * 60)
        logger.info("✅ ПАРСИНГ ЗАВЕРШЁН")
        logger.info(f"   Обработано: {self.session_processed}")
        logger.info(f"   Найдено поставщиков: {contracts_found}")
        logger.info(f"   Email отправлено: {email_stats['sent']}")
        logger.info(f"   Ошибок отправки: {email_stats['failed']}")
        logger.info(f"   Всего писем за всё время: {email_stats['total_all_time']}")
        logger.info(f"   Время: {total_time:.1f}с")
        logger.info("=" * 60)

        return {
            "total_found": contracts_found,
            "contracts_found": contracts_found,
            "purchases_found": 0,
            "processed": self.session_processed,
            "errors": 0,
            "new_today": cache_stats.get("today", 0),
            "excel_file": self.excel_manager.get_stats().get("file", "unknown"),
            "excel_url": public_url,
            "total_time_sec": total_time,
            "emails_sent": email_stats["sent"],
            "emails_failed": email_stats["failed"],
            "emails_total_all_time": email_stats["total_all_time"],
        }


# ============================================================================
# ФАБРИЧНАЯ ФУНКЦИЯ
# ============================================================================


def create_stroi_parser(
    excel_manager: StroiExcelManager,
    stroi_cache: StroiCache,
    bot: Any = None,
    admin_chat_id: Optional[str] = None,
):
    """Фабричная функция для создания парсера строительных тендеров"""
    return StroiParser(
        excel_manager=excel_manager,
        stroi_cache=stroi_cache,
        bot=bot,
        admin_chat_id=admin_chat_id,
    )
