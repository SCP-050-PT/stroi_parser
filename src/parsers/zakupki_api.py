"""
Поиск закупок и контрактов на zakupki.gov.ru
"""

import re
import time
import random
from datetime import datetime, timedelta
from typing import List, Optional
from urllib.parse import urlencode

from bs4 import BeautifulSoup
from loguru import logger

from config.settings import settings
from src.models.data_classes import PurchaseResult, ContractResult
from src.parsers.base_parser import BaseParser


class ZakupkiAPI(BaseParser):
    """API для поиска закупок и контрактов"""

    BASE_SEARCH_URL = "https://zakupki.gov.ru/epz/order/extendedsearch/results.html"
    BASE_CONTRACT_URL = "https://zakupki.gov.ru/epz/contract/search/results.html"
    OKPD2_CODES = ["41", "F", "42", "81", "43"]
    OKPD2_IDS = ["8873919", "8873866", "8873920", "8873954", "8873921"]

    def __init__(self, proxy_url: Optional[str] = None):
        super().__init__(proxy_url)

    # =====================================================================
    # ПОИСК ЗАКУПОК (Реестр закупок: 44-ФЗ + 223-ФЗ)
    # =====================================================================

    def _build_search_url(self, page: int, records_per_page: str = "_50") -> str:
        """Строит URL реестра закупок с фильтром по ОКПД2"""
        today = datetime.now()
        publish_date_from = (
            today - timedelta(days=getattr(settings, "publish_days_stroi", 30))
        ).strftime("%d.%m.%Y")
        update_date_from = today.strftime("%d.%m.%Y")
        okpd2_codes = ",".join(self.OKPD2_CODES)
        okpd2_ids = ",".join(self.OKPD2_IDS)

        params = {
            "morphology": "on",
            "search-filter": "Дате+размещения",
            "fz44": "on",
            "contractStageList_0": "on",
            "contractStageList": "0",
            "budgetLevelsIdNameHidden": "{}",
            "publishDateFrom": publish_date_from,
            "publishDateTo": update_date_from,
            "priceFrom": "3000000",
            "okpd2IdsWithNested": "on",
            "okpd2Ids": okpd2_ids,
            "okpd2IdsCodes": okpd2_codes,
            "sortBy": "UPDATE_DATE",
            "pageNumber": str(page),
            "sortDirection": "false",
            "recordsPerPage": records_per_page,
            "showLotsInfoHidden": "false",
        }

        url = f"{self.BASE_SEARCH_URL}?{urlencode(params)}"
        logger.info(f"🔗 [SEARCH URL] {url}")
        return url

    def _parse_search_results(self, html: str) -> List[PurchaseResult]:
        """Парсит результаты поиска закупок"""
        soup = BeautifulSoup(html, "html.parser")
        purchases = []

        purchase_cards = soup.find_all("div", class_="search-registry-entry-block")
        logger.debug(f"[HTML] Найдено карточек: {len(purchase_cards)}")

        for card in purchase_cards:
            try:
                number_div = card.find(
                    "div", class_="registry-entry__header-mid__number"
                )
                if not number_div:
                    continue

                link = number_div.find("a")
                if not link:
                    continue

                href = link.get("href", "")
                purchase_number = link.get_text(strip=True).replace("№", "").strip()
                law_type = "223-ФЗ" if "223" in href else "44-ФЗ"

                reg_match = re.search(r"regNumber=(\d+)", href)
                notice_id = reg_match.group(1) if reg_match else purchase_number

                notice_type_match = re.search(r"/epz/order/notice/([^/]+)/view/", href)
                notice_type = notice_type_match.group(1) if notice_type_match else None

                title = ""
                title_div = card.find("div", class_="registry-entry__body-value")
                if title_div:
                    title = title_div.get_text(strip=True)

                publish_date = ""
                data_block = card.find("div", class_="data-block")
                if data_block:
                    labels = data_block.find_all("div", class_="data-block__title")
                    values = data_block.find_all("div", class_="data-block__value")
                    for i, label in enumerate(labels):
                        if "Размещено" in label.get_text():
                            if i < len(values):
                                publish_date = values[i].get_text(strip=True)
                            break

                # Формируем URL документов
                if law_type == "223-ФЗ":
                    documents_url = f"https://zakupki.gov.ru/epz/order/notice/notice223/documents.html?regNumber={notice_id}"
                elif notice_type:
                    documents_url = f"https://zakupki.gov.ru/epz/order/notice/{notice_type}/view/documents.html?regNumber={notice_id}"
                else:
                    documents_url = f"https://zakupki.gov.ru/epz/order/notice/ea44/view/documents.html?regNumber={notice_id}"

                purchases.append(
                    PurchaseResult(
                        notice_id=notice_id,
                        purchase_number=purchase_number,
                        url=(
                            href
                            if href.startswith("http")
                            else f"https://zakupki.gov.ru{href}"
                        ),
                        title=title,
                        publish_date=publish_date,
                        law_type=law_type,
                        documents_url=documents_url,
                        notice_type=notice_type or "",
                    )
                )

            except Exception as e:
                logger.debug(f"Ошибка парсинга карточки: {e}")
                continue

        return purchases

    def search_purchases(self, max_pages: Optional[int] = None) -> List[PurchaseResult]:
        """Поиск закупок в реестре по ОКПД2"""
        max_pages_val = max_pages or getattr(settings, "max_parse_pages_stroi", 50)

        all_purchases: List[PurchaseResult] = []
        seen_ids = set()
        empty_pages = 0

        page = 1
        consecutive_errors = 0
        max_consecutive_errors = 3

        while page <= max_pages_val:
            if consecutive_errors >= max_consecutive_errors:
                logger.error(
                    f"❌ {max_consecutive_errors} ошибок подряд, прерываю поиск"
                )
                break

            url = self._build_search_url(page)
            logger.info(f"🔍 Поиск закупок, страница {page}/{max_pages_val}")

            response = self.make_request(url)

            if response is None:
                consecutive_errors += 1
                page += 1
                continue

            try:
                html_text = response.content.decode("utf-8", errors="replace")

                if "captcha" in html_text.lower():
                    logger.error("🤖 CAPTCHA! Прерываю поиск")
                    return all_purchases

                purchases = self._parse_search_results(html_text)

                new_purchases = [p for p in purchases if p.notice_id not in seen_ids]
                for p in new_purchases:
                    seen_ids.add(p.notice_id)

                if new_purchases:
                    all_purchases.extend(new_purchases)
                    logger.info(
                        f"   ✅ +{len(new_purchases)} новых, всего: {len(all_purchases)}"
                    )
                    consecutive_errors = 0
                    empty_pages = 0
                else:
                    empty_pages += 1
                    logger.info(f"   ⚠️ Пустая страница ({empty_pages}/3)")
                    if empty_pages >= 3:
                        logger.info("   📭 3 пустые страницы, завершаем поиск")
                        break

                time.sleep(random.uniform(1.0, 2.0))
                page += 1

            except Exception as e:
                logger.error(f"   ❌ Ошибка парсинга страницы: {e}")
                consecutive_errors += 1
                page += 1

        logger.info(f"📊 Поиск завершён: {len(all_purchases)} закупок найдено")
        return all_purchases

    # =====================================================================
    # РЕЕСТР КОНТРАКТОВ (44-ФЗ)
    # =====================================================================

    def _build_contract_search_url(
        self, page: int, records_per_page: str = "_50"
    ) -> str:
        """Строит URL Реестра контрактов с фильтром по ОКПД2"""
        today = datetime.now()
        publish_date_from = today.strftime("%d.%m.%Y")
        okpd2_codes = ",".join(self.OKPD2_CODES)
        okpd2_ids = ",".join(self.OKPD2_IDS)

        params = {
            "morphology": "on",
            "search-filter": "Дате+размещения",
            "fz44": "on",
            "contractStageList_0": "on",
            "contractStageList": "0",
            "budgetLevelsIdNameHidden": "{}",
            "publishDateFrom": publish_date_from,
            "okpd2IdsWithNested": "on",
            "okpd2Ids": okpd2_ids,
            "okpd2IdsCodes": okpd2_codes,
            "sortBy": "UPDATE_DATE",
            "pageNumber": str(page),
            "sortDirection": "false",
            "recordsPerPage": records_per_page,
            "showLotsInfoHidden": "false",
        }

        url = f"{self.BASE_CONTRACT_URL}?{urlencode(params)}"
        logger.info(f"🔗 [CONTRACT URL] {url}")
        return url

    def _parse_contract_search_results(self, html: str) -> List[ContractResult]:
        """Парсит результаты поиска в Реестре контрактов"""
        soup = BeautifulSoup(html, "html.parser")
        contracts = []

        cards = soup.find_all("div", class_="search-registry-entry-block")
        logger.debug(f"[CONTRACT HTML] Найдено карточек: {len(cards)}")

        for card in cards:
            try:
                number_div = card.find(
                    "div", class_="registry-entry__header-mid__number"
                )
                if not number_div:
                    continue

                link = number_div.find("a")
                if not link:
                    continue

                href = link.get("href", "")
                reestr_match = re.search(r"reestrNumber=(\d+)", href)
                reestr_number = reestr_match.group(1) if reestr_match else ""

                if not reestr_number:
                    continue

                contract_url = (
                    href if href.startswith("http") else f"https://zakupki.gov.ru{href}"
                )

                publish_date = ""
                data_block = card.find("div", class_="data-block")
                if data_block:
                    labels = data_block.find_all("div", class_="data-block__title")
                    values = data_block.find_all("div", class_="data-block__value")
                    for i, label in enumerate(labels):
                        if "Размещено" in label.get_text():
                            if i < len(values):
                                publish_date = values[i].get_text(strip=True)
                            break

                contracts.append(
                    ContractResult(
                        reestr_number=reestr_number,
                        contract_url=contract_url,
                        publish_date=publish_date,
                        law_type="44-ФЗ",
                    )
                )

            except Exception as e:
                logger.debug(f"Ошибка парсинга карточки контракта: {e}")
                continue

        return contracts

    def parse_contract_card(self, card_url: str) -> Optional[ContractResult]:
        """
        Загружает карточку контракта и парсит:
          - таблицу 'Информация о поставщиках'
          - цену контракта
          - номер контракта (внутренний или reestrNumber из URL)
        """
        logger.info(f"📄 [CONTRACT CARD URL] {card_url}")
        logger.info(f"📄 Открываем карточку контракта: {card_url[:80]}...")

        # Извлекаем reestrNumber из URL — используем как fallback
        reestr_match = re.search(r"reestrNumber=(\d+)", card_url)
        reestr_number = reestr_match.group(1) if reestr_match else ""

        response = self.make_request(card_url)
        if not response:
            logger.warning("   ⚠️ Не удалось загрузить карточку контракта")
            return None

        try:
            html_text = response.content.decode("utf-8", errors="replace")
            soup = BeautifulSoup(html_text, "html.parser")

            # 1. Цена контракта
            contract_price = ""
            price_div = soup.find("div", class_="price")
            if price_div:
                price_span = price_div.find("span", class_="cardMainInfo__content cost")
                if price_span:
                    contract_price = price_span.get_text(strip=True)
                    contract_price = contract_price.replace("\xa0", " ").replace("₽", "").strip()
                    logger.info(f"   💰 Цена контракта: {contract_price}")

            # 2. Номер контракта (внутренний)
            contract_number_internal = ""
            for section in soup.find_all("div", class_="cardMainInfo__section"):
                title = section.find("span", class_="cardMainInfo__title")
                if title and "Контракт" in title.get_text():
                    content = section.find("span", class_="cardMainInfo__content")
                    if content:
                        raw_number = content.get_text(strip=True).replace("№", "").strip()
                        # Проверяем, что номер достаточно длинный (реальные > 10 символов)
                        if len(raw_number) >= 10:
                            contract_number_internal = raw_number
                            logger.info(f"   📋 Номер контракта: {contract_number_internal}")
                            break
                        else:
                            logger.debug(f"   ⚠️ Слишком короткий номер '{raw_number}', пропускаем")

            # Если внутренний номер не найден — используем reestrNumber из URL
            if not contract_number_internal and reestr_number:
                contract_number_internal = reestr_number
                logger.info(f"   📋 Номер контракта (из URL): {contract_number_internal}")

            # 3. Информация о поставщиках (таблица)
            section_title = soup.find(
                "h2",
                class_="blockInfo__title",
                string=re.compile(r"Информация о поставщиках"),
            )
            if not section_title:
                logger.warning("   ⚠️ Раздел 'Информация о поставщиках' не найден")
                return None

            container = section_title.find_parent("div", class_="blockInfo")
            if not container:
                return None

            table = container.find("table", class_="blockInfo__table")
            if not table:
                logger.warning("   ⚠️ Таблица поставщиков не найдена")
                return None

            # Ищем tbody с данными (не thead!)
            tbody = table.find("tbody", class_="tableBlock__body")
            if not tbody:
                logger.warning("   ⚠️ tbody не найден, пробуем любой tbody")
                tbody = table.find("tbody")

            if not tbody:
                logger.warning("   ⚠️ Таблица поставщиков пуста")
                return None

            row = tbody.find("tr", class_="tableBlock__row")
            if not row:
                logger.warning("   ⚠️ Строка поставщика не найдена")
                return None

            # Все td в строке (без th!)
            cols = row.find_all("td", class_="tableBlock__col")
            logger.debug(f"   📊 Найдено колонок: {len(cols)}")

            if len(cols) < 3:
                logger.warning(f"   ⚠️ Мало колонок: {len(cols)}")
                return None

            # --- Организация (cols[0]) ---
            org_html = str(cols[0])
            org_soup = BeautifulSoup(org_html, "html.parser")
            org_text = org_soup.get_text(separator=" ", strip=True)

            organization = ""
            inn = ""
            if "ИНН:" in org_text:
                parts = org_text.split("ИНН:")
                organization = parts[0].strip()
                inn_part = parts[1].strip() if len(parts) > 1 else ""
                inn_match = re.search(r"(\d{10,12})", inn_part)
                inn = inn_match.group(1) if inn_match else ""
            else:
                organization = org_text.strip()

            # --- Адрес места нахождения (cols[2]) ← НОВОЕ ---
            address = ""
            if len(cols) > 2:
                address = cols[2].get_text(strip=True)
                if address:
                    logger.info(f"   📍 Адрес поставщика: {address[:80]}...")
                else:
                    logger.warning("   ⚠️ Адрес места нахождения пустой")

            # --- Почтовый адрес (cols[3]) — опционально ---
            postal_address = ""
            if len(cols) > 3:
                postal_address = cols[3].get_text(strip=True)

            # --- Телефон/Email (cols[4]) ---
            email = ""
            phone = ""
            if len(cols) > 4:
                phone_email_html = str(cols[4])
                phone_email_text = BeautifulSoup(
                    phone_email_html, "html.parser"
                ).get_text(separator=" ", strip=True)

                email_match = re.search(r"[\w.-]+@[\w.-]+\.\w+", phone_email_text)
                if email_match:
                    email = email_match.group(0)

                phone_match = re.search(
                    r"[78]\s?\d{3}\s?\d{3}[\s-]?\d{2}[\s-]?\d{2}", phone_email_text
                )
                if phone_match:
                    phone = phone_match.group(0).replace(" ", "").replace("-", "")

            # --- Статус (cols[5]) ---
            status = ""
            if len(cols) > 5:
                status = cols[5].get_text(strip=True)

            if not organization:
                logger.warning("   ⚠️ Организация не найдена в таблице поставщиков")
                return None

            logger.info(
                f"   ✅ Поставщик из контракта: {organization[:50]}... | "
                f"ИНН: {inn} | Email: {email} | Тел: {phone} | Адрес: {address[:50] if address else 'нет'}..."
            )

            return ContractResult(
                reestr_number="",
                contract_url=card_url,
                organization=organization,
                inn=inn,
                email=email,
                phone=phone,
                address=address,  # ← полный адрес
                status=status,
                contract_price=contract_price,
                contract_number=contract_number_internal,
            )

        except Exception as e:
            logger.error(f"   ❌ Ошибка парсинга карточки контракта: {e}")
            return None

    def search_contracts(self, max_pages: Optional[int] = None) -> List[ContractResult]:
        """Поиск контрактов в Реестре по ОКПД2 (44-ФЗ)"""
        max_pages_val = max_pages or getattr(settings, "max_parse_pages_contracts", 20)

        all_contracts: List[ContractResult] = []
        seen_ids = set()
        empty_pages = 0

        page = 1
        consecutive_errors = 0
        max_consecutive_errors = 3

        while page <= max_pages_val:
            if consecutive_errors >= max_consecutive_errors:
                logger.error(
                    f"❌ {max_consecutive_errors} ошибок подряд, прерываю поиск контрактов"
                )
                break

            url = self._build_contract_search_url(page)
            logger.info(f"🔍 Поиск контрактов, страница {page}/{max_pages_val}")

            response = self.make_request(url)

            if response is None:
                consecutive_errors += 1
                page += 1
                continue

            try:
                html_text = response.content.decode("utf-8", errors="replace")

                if "captcha" in html_text.lower():
                    logger.error("🤖 CAPTCHA! Прерываю поиск контрактов")
                    return all_contracts

                contracts = self._parse_contract_search_results(html_text)

                new_contracts = [
                    c for c in contracts if c.reestr_number not in seen_ids
                ]
                for c in new_contracts:
                    seen_ids.add(c.reestr_number)

                if new_contracts:
                    all_contracts.extend(new_contracts)
                    logger.info(
                        f"   ✅ +{len(new_contracts)} новых контрактов, всего: {len(all_contracts)}"
                    )
                    consecutive_errors = 0
                    empty_pages = 0
                else:
                    empty_pages += 1
                    logger.info(f"   ⚠️ Пустая страница ({empty_pages}/3)")
                    if empty_pages >= 3:
                        logger.info(
                            "   📭 3 пустые страницы, завершаем поиск контрактов"
                        )
                        break

                time.sleep(random.uniform(1.0, 2.0))
                page += 1

            except Exception as e:
                logger.error(f"   ❌ Ошибка парсинга страницы контрактов: {e}")
                consecutive_errors += 1
                page += 1

        logger.info(
            f"📊 Поиск контрактов завершён: {len(all_contracts)} контрактов найдено"
        )
        return all_contracts
