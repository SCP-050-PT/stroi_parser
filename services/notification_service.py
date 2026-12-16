"""
Сервис уведомлений: Telegram + Excel-сохранение
Версия 3.1 — добавлено поле "Регион" (полный адрес места нахождения)
"""

import concurrent.futures
from datetime import datetime
from typing import Dict, Any, Optional

from loguru import logger

from src.models.data_classes import WinnerInfo
from src.stroi_email_sender import send_email, get_stats as get_email_stats
from src.stroi_excel_manager import StroiExcelManager


class NotificationService:
    """Сервис для отправки уведомлений и сохранения в Excel"""

    def __init__(
        self,
        excel_manager: StroiExcelManager,
        bot: Any = None,
        admin_chat_id: Optional[str] = None,
    ):
        self.excel_manager = excel_manager
        self.bot = bot
        self.admin_chat_id = admin_chat_id
        self.session_emails_sent = 0
        self.session_emails_failed = 0

    def send_email_and_track(
        self,
        email: str,
        org_name: str,
        contract_number: str = "",  
        contract_price: str = "", 
        source: str = "contract",
    ) -> tuple[bool, str]:
        if not email or "@" not in email:
            return False, "email не указан"

        # Новый send_email возвращает dict
        result = send_email(
            to_email=email,
            org_name=org_name,
            contract_number=contract_number,
            contract_price=contract_price,
            source=source,
        )

        success = result.get("success", False)
        status = result.get("error", result.get("status", "unknown"))

        if success:
            self.session_emails_sent += 1
            logger.info(f"   📧 КП отправлено: {email}")
        else:
            self.session_emails_failed += 1
            logger.warning(f"   ❌ Ошибка отправки КП: {status}")

        return success, status

    def save_winner_to_excel(self, winner_data: Dict[str, Any]):
        """Сохраняет победителя в Excel с колонкой "Регион" """
        try:
            record = {
                "№ п/п": None,
                "Ссылка на закупку": winner_data["contract_url"],
                "Дата размещения": winner_data["publish_date"],
                "Поставщик": winner_data["organization"],
                "Регион": winner_data.get("region", ""),  
                "Почта": winner_data["email"],
                "Отправлено": winner_data.get("email_sent", "нет"),
                "Статус отправки": winner_data.get("email_status", ""),
                "Дата отправки": winner_data.get("email_date", ""),
                "ИНН": winner_data.get("inn", ""),
                "Телефон": winner_data.get("phone", ""),
                "Уверенность": winner_data.get("confidence", 0),
                "Источник": winner_data.get("source", ""),
                "Закон": winner_data.get("law_type", ""),
            }

            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as executor:
                future = executor.submit(self.excel_manager.add_record, record)
                try:
                    future.result(timeout=10)
                except concurrent.futures.TimeoutError:
                    logger.error(f"   ⏱ Таймаут Excel")

        except Exception as e:
            logger.error(f"   ❌ Excel ошибка: {e}")

    def notify_telegram(
        self,
        contract_number: str,
        winner: WinnerInfo,
        contract_url: str,
        email_sent: bool = False,
        email_status: str = "",
        region: str = "",  # ← НОВЫЙ ПАРАМЕТР
    ):
        """Отправляет уведомление в Telegram (только если email найден)"""
        if not self.bot or not self.admin_chat_id:
            return

        if not winner.email:
            logger.info("   ⏭ Уведомление в Telegram пропущено — email не найден")
            return

        try:
            from bot.user_manager import _notification_queue

            _notification_queue.put_nowait(
                {
                    "type": "stroi_winner",
                    "contract_number": contract_number,
                    "organization": winner.organization,
                    "region": region,  # ← НОВОЕ ПОЛЕ
                    "email": winner.email,
                    "phone": winner.phone,
                    "contract_url": contract_url,
                    "email_sent": email_sent,
                    "email_status": email_status,
                    "admin_chat_id": self.admin_chat_id,
                }
            )
            logger.info(f"   📨 Уведомление в очереди: {contract_number}")

        except Exception as e:
            logger.error(f"   ❌ Ошибка добавления в очередь: {e}")

    def build_winner_data(
        self,
        identifier: str,
        contract_url: str,
        organization: str,
        inn: str,
        email: str,
        phone: str,
        publish_date: str,
        confidence: float,
        source: str,
        law_type: str,
        email_sent: bool,
        email_status: str,
        address: str = "",
        status: str = "",
        region: str = "",
        contract_price: str = "",  
        contract_number: str = "", 
    ) -> Dict[str, Any]:
        """Формирует словарь с данными победителя"""
        found_date = datetime.now().strftime("%d.%m.%Y %H:%M")

        return {
            "reestr_number": identifier,
            "contract_number": identifier,
            "contract_url": contract_url,
            "organization": organization,
            "inn": inn,
            "email": email,
            "phone": phone,
            "publish_date": publish_date,
            "found_date": found_date,
            "email_sent": "да" if email_sent else "нет",
            "email_status": email_status,
            "email_date": (
                datetime.now().strftime("%d.%m.%Y %H:%M") if email_sent else ""
            ),
            "confidence": confidence,
            "source": source,
            "law_type": law_type,
            "address": address,
            "region": region,  
            "status": status,
            "contract_price": contract_price,  
            "contract_number": contract_number,
        }

    def get_email_stats(self) -> Dict[str, int]:
        return {
            "sent": self.session_emails_sent,
            "failed": self.session_emails_failed,
            "total_all_time": get_email_stats().get("total_sent", 0),
        }