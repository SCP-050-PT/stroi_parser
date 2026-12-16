"""
Парсинг протоколов: поиск файлов, скачивание, извлечение текста, ИИ-агент
"""

import re
from typing import List, Dict, Optional

from bs4 import BeautifulSoup
from loguru import logger

from src.models.data_classes import WinnerInfo
from src.parsers.base_parser import BaseParser


class ProtocolParser(BaseParser):
    """Парсинг протоколов закупок"""

    def __init__(self, proxy_url: Optional[str] = None):
        super().__init__(proxy_url)

    def find_protocol_files(
        self, documents_url: str, law_type: str = "44-ФЗ", notice_type: str = ""
    ) -> List[Dict[str, str]]:
        """
        Ищет файлы протоколов на странице документов.
        Поддерживает две структуры:
          • 44-ФЗ: блок «Протоколы работы комиссии» → прикреплённые файлы
          • 223-ФЗ: блок «Протокол» в card-attachments__block
        """
        protocols = []

        logger.info(f"📄 Открываем документы: {documents_url[:80]}...")

        response = self.make_request(documents_url)
        if not response:
            logger.warning("   ⚠️ Не удалось загрузить страницу документов")
            return protocols

        try:
            html_text = response.content.decode("utf-8", errors="replace")
            soup = BeautifulSoup(html_text, "html.parser")

            # ─── 44-ФЗ: ищем «Протоколы работы комиссии» ───
            section_title = soup.find(
                "h2",
                class_="blockInfo__title",
                string=re.compile(r"Протоколы работы комиссии"),
            )
            if section_title:
                logger.info("   🔍 Найден блок 'Протоколы работы комиссии' (44-ФЗ)")
                container = section_title.find_parent("div", class_="blockInfo")
                if container:
                    for doc_row in container.find_all("div", class_="notice-documents"):
                        proto_link = doc_row.find("a", href=re.compile(r"/protocol/"))
                        proto_name = (
                            proto_link.get_text(strip=True) if proto_link else ""
                        )

                        attachments = doc_row.find("div", class_="blockFilesTabDocs")
                        if not attachments:
                            continue

                        for file_link in attachments.find_all("a", href=True):
                            href = file_link.get("href", "")
                            if not href:
                                continue

                            filename = file_link.get("title", "").strip()
                            if not filename:
                                filename = file_link.get_text(strip=True)
                            if not filename:
                                tooltip = file_link.get("data-tooltip", "")
                                filename = re.sub(r"<[^>]+>", "", tooltip).strip()

                            file_type = self._detect_file_type(filename)

                            if not href.startswith("http"):
                                href = f"https://zakupki.gov.ru{href}"

                            protocols.append(
                                {
                                    "url": href,
                                    "filename": filename or proto_name or "document",
                                    "file_type": file_type,
                                    "protocol_name": proto_name,
                                }
                            )
                            logger.info(
                                f"   📎 Найден файл: {(filename or proto_name)[:60]}... [{file_type}]"
                            )

            # ─── 223-ФЗ: старая структура ───
            if not protocols:
                logger.info("   🔍 Ищем блок 'Протокол' (223-ФЗ)...")
                for div in soup.find_all("div", class_="card-attachments__block"):
                    title = div.find("div", class_="title")
                    if title and "Протокол" in title.get_text():
                        file_links = div.find_all(
                            "a", href=re.compile(r"download/download\.html\?id=\d+")
                        )
                        for link in file_links:
                            href = link.get("href", "")
                            if not href:
                                continue

                            filename = link.get_text(strip=True)
                            if not filename:
                                tooltip = link.get("data-tooltip", "")
                                filename = re.sub(r"<[^>]+>", "", tooltip).strip()

                            file_type = self._detect_file_type(filename)

                            if not href.startswith("http"):
                                href = f"https://zakupki.gov.ru{href}"

                            protocols.append(
                                {
                                    "url": href,
                                    "filename": filename or "document",
                                    "file_type": file_type,
                                    "protocol_name": "",
                                }
                            )
                            logger.info(
                                f"   📎 Найден файл: {filename[:60]}... [{file_type}]"
                            )
                        break

            if not protocols:
                logger.warning("   ⚠️ Файлы протоколов не найдены")
                return protocols

            # Сортировка по приоритету
            protocols.sort(key=self._sort_key)
            logger.info(f"   📦 Всего файлов протоколов: {len(protocols)}")

        except Exception as e:
            logger.error(f"   ❌ Ошибка парсинга документов: {e}")

        return protocols

    def _detect_file_type(self, filename: str) -> str:
        """Определяет тип файла по расширению"""
        fname_lower = filename.lower()
        if ".pdf" in fname_lower:
            return "pdf"
        elif ".docx" in fname_lower:
            return "docx"
        elif ".doc" in fname_lower:
            return "doc"
        elif ".rtf" in fname_lower:
            return "rtf"
        elif ".txt" in fname_lower:
            return "txt"
        elif ".xml" in fname_lower:
            return "xml"
        elif ".zip" in fname_lower:
            return "zip"
        elif ".html" in fname_lower or ".htm" in fname_lower:
            return "html"
        return "other"

    def _sort_key(self, p: Dict[str, str]) -> int:
        """Ключ сортировки протоколов по приоритету"""
        fname = p["filename"].upper()
        ftype = p.get("file_type", "")
        priority = {
            "txt": 0,
            "xml": 0,
            "html": 1,
            "pdf": 2,
            "docx": 3,
            "doc": 4,
            "rtf": 5,
            "zip": 6,
            "other": 7,
        }.get(ftype, 7)
        if "ПП_" in fname or "ПОБЕДИТЕЛ" in fname or "ИТОГ" in fname:
            priority -= 10
        elif "ПРС_" in fname or "РАССМОТРЕНИЕ" in fname:
            priority -= 5
        return priority

    def extract_text_from_bytes(self, file_bytes: bytes, filename: str) -> str:
        """
        Извлекает текст из файла (PDF, DOCX, TXT и др.).
        Заглушка — реальная реализация зависит от библиотек проекта.
        """
        # TODO: подключить реальные экстракторы (pdfplumber, python-docx и т.д.)
        # Пока возвращаем пустую строку — в оригинале это был импорт извне
        logger.warning(f"   ⚠️ extract_text_from_bytes не реализован для {filename}")
        return ""

    def extract_winner_from_protocol(self, protocol_text: str) -> WinnerInfo:
        """
        Извлекает победителя из текста протокола через ИИ-агент.
        Заглушка — реальная реализация зависит от ИИ-агента проекта.
        """
        # TODO: подключить реальный ИИ-агент
        logger.warning("   ⚠️ ИИ-агент не подключен, возвращаем пустой WinnerInfo")
        return WinnerInfo()

    def find_email_for_winner(self, winner: WinnerInfo) -> str:
        """
        Проверяет email от агента (только из протокола).
        Внешний поиск убран — email берётся только из документов.
        """
        if winner.email and "@" in winner.email:
            logger.info(f"   📧 Email из протокола: {winner.email}")
            winner.source = "protocol"
            return winner.email

        logger.info("   ⚠️ Email не найден в протоколе")
        return ""
