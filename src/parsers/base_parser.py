
"""
Базовый парсер: HTTP-сессия, заголовки, retry, backoff, обработка 429
"""

import random
import time
import hashlib
import json
from urllib.parse import urljoin
from bs4 import BeautifulSoup
from typing import Optional

from loguru import logger

from src.utils.helpers import get_random_user_agent, get_platform_from_ua

# === ИМПОРТ CURL_CFFI ===
try:
    from curl_cffi import requests as curl_requests

    HAS_CURL_CFFI = True
except ImportError:
    import requests as curl_requests

    HAS_CURL_CFFI = False
    logger.warning("curl_cffi не найдена, используем обычный requests")

import urllib3

urllib3.disable_warnings()


class BaseParser:
    """Базовый класс с HTTP-сессией, retry-логикой и обработкой 429"""

    def __init__(self, proxy_url: Optional[str] = None):
        self.proxy_url = proxy_url
        self._consecutive_429 = 0
        self._base_delay = 5
        self.session = self._create_session()

    def _create_session(self):
        """Создает сессию с эмуляцией браузера Chrome 124 и прокси"""
        user_agent = get_random_user_agent()
        platform = get_platform_from_ua(user_agent)

        try:
            if HAS_CURL_CFFI:
                session = curl_requests.Session(
                    impersonate="chrome124", proxy=self.proxy_url
                )
                logger.info(
                    f"🌐 Сессия с impersonate=chrome124, прокси: {self.proxy_url}"
                )
            else:
                session = curl_requests.Session()
                if self.proxy_url:
                    session.proxies = {
                        "http": str(self.proxy_url),
                        "https": str(self.proxy_url),
                    }
                logger.warning("curl_cffi не доступна, используем обычный requests")
        except Exception as e:
            logger.error(f"❌ Ошибка создания сессии: {e}. Пробуем без прокси.")
            session = curl_requests.Session()

        self._update_session_headers(session, user_agent, platform)
        session.verify = False
        return session

    def _update_session_headers(self, session, user_agent: str, platform: str):
        """Обновляет заголовки сессии"""
        sec_ch_ua = '"Chromium";v="124", "Google Chrome";v="124", "Not-A.Brand";v="99"'
        if "Firefox" in user_agent:
            sec_ch_ua = '"Not/A)Brand";v="8", "Firefox";v="125"'

        session.headers.update(
            {
                "User-Agent": user_agent,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8",
                "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7",
                "Accept-Encoding": "gzip, deflate, br",
                "Connection": "keep-alive",
                "Upgrade-Insecure-Requests": "1",
                "Sec-Fetch-Dest": "document",
                "Sec-Fetch-Mode": "navigate",
                "Sec-Fetch-Site": "none",
                "Sec-Fetch-User": "?1",
                "Cache-Control": "max-age=0",
                "Referer": "https://zakupki.gov.ru/",
                "sec-ch-ua": sec_ch_ua,
                "sec-ch-ua-mobile": "?0",
                "sec-ch-ua-platform": f'"{platform}"',
            }
        )

    def _rotate_user_agent(self):
        """Меняет User-Agent в существующей сессии"""
        user_agent = get_random_user_agent()
        platform = get_platform_from_ua(user_agent)
        self._update_session_headers(self.session, user_agent, platform)
        logger.debug(f"🔄 User-Agent изменён: {user_agent[:50]}...")

    def _calculate_delay(self, delay_min: float = 1.0, delay_max: float = 2.0) -> float:
        """Вычисляет задержку с экспоненциальным backoff при 429"""
        if self._consecutive_429 > 0:
            delay = self._base_delay * (2 ** (self._consecutive_429 - 1))
            delay = min(delay, 300)
            logger.warning(
                f"⏳ Экспоненциальный backoff: {delay}с (429 подряд: {self._consecutive_429})"
            )
            return delay
        return random.uniform(delay_min, delay_max)

    def _handle_429(self):
        """Обрабатывает 429 ошибку - увеличивает счётчик и меняет User-Agent"""
        self._consecutive_429 += 1
        self._rotate_user_agent()
        delay = self._calculate_delay()
        logger.warning(f"🚫 Получен 429. Ждём {delay} секунд...")
        time.sleep(delay)

    def _reset_429_counter(self):
        """Сбрасывает счётчик 429 при успешном запросе"""
        if self._consecutive_429 > 0:
            logger.info(f"✅ Сброс счётчика 429 (было: {self._consecutive_429})")
            self._consecutive_429 = 0

    def make_request(
        self,
        url: str,
        timeout: int = 30,
        max_retries: int = 3,
        delay_min: float = 1.0,
        delay_max: float = 2.0,
    ) -> Optional:
        """Выполняет запрос с обработкой 429 и retry"""
        logger.debug(f"[REQUEST] {url}")
        for attempt in range(max_retries):
            delay = self._calculate_delay(delay_min, delay_max)
            if attempt > 0:
                logger.info(f"  🔄 Попытка {attempt + 1}, задержка {delay:.1f}с...")
            time.sleep(delay)

            try:
                if HAS_CURL_CFFI:
                    response = self.session.get(
                        url, timeout=timeout, impersonate="chrome124"
                    )
                else:
                    response = self.session.get(url, timeout=timeout)
                    # Проверяем Anubis
                if response.status_code == 200:
                    try:
                        html_text = response.content.decode("utf-8", errors="replace")
                        if self._is_anubis_challenge(html_text):
                            logger.info("[Anubis] Обнаружен challenge, решаю...")
                            if self._solve_anubis(html_text, url):
                                # Повторяем запрос с новой кукой
                                if HAS_CURL_CFFI:
                                    response = self.session.get(url, timeout=timeout, impersonate="chrome124")
                                else:
                                    response = self.session.get(url, timeout=timeout)
                            else:
                                logger.error("[Anubis] Не удалось пройти challenge")
                                continue
                    except Exception as e:
                        logger.debug(f"[Anubis] Ошибка проверки: {e}")

                if response.status_code == 429:
                    self._handle_429()
                    continue

                if response.status_code == 200:
                    self._reset_429_counter()
                    return response

                logger.warning(f"  ⚠️ Статус {response.status_code}")

            except Exception as e:
                logger.error(f"  ❌ Ошибка запроса: {e}")
                time.sleep(5)

        return None

    def download_file(
        self, url: str, filename: str, timeout: int = 60
    ) -> Optional[bytes]:
        """Скачивает файл по URL"""
        try:
            logger.info(f"   📥 Скачиваем: {filename[:50]}...")
            response = self.session.get(url, timeout=timeout)
            response.raise_for_status()
            content = response.content
            if not content:
                logger.warning(f"   ⚠️ Пустой ответ при скачивании {filename}")
                return None
            logger.info(f"   ✅ Скачано {len(content)} байт")
            return content
        except Exception as e:
            logger.error(f"   ❌ Ошибка скачивания {filename}: {e}")
            return None
        
    def _is_anubis_challenge(self, html: str) -> bool:
        """Проверяет, является ли ответ challenge-страницей Anubis."""
        if not html:
            return False
        return (
            "anubis_challenge" in html
            or "Проверяем, что вы не робот" in html
            or "Не удалось подтвердить, что запрос выполнен пользователем" in html
        )

    def _solve_anubis(self, html: str, original_url: str) -> bool:
        """Решает Anubis challenge и получает auth-куку. Возвращает True при успехе."""
        try:
            soup = BeautifulSoup(html, "html.parser")
            
            challenge_tag = soup.find("script", id="anubis_challenge")
            if not challenge_tag or not challenge_tag.string:
                logger.warning("[Anubis] Нет anubis_challenge в HTML")
                return False
            
            data = json.loads(challenge_tag.string)
            rules = data.get("rules", {})
            ch = data.get("challenge", {})
            
            difficulty = int(rules.get("difficulty", 5))
            random_data = ch.get("randomData", "")
            challenge_id = ch.get("id", "")
            
            base_prefix_tag = soup.find("script", id="anubis_base_prefix")
            base_prefix = ""
            if base_prefix_tag and base_prefix_tag.string:
                try:
                    base_prefix = json.loads(base_prefix_tag.string)
                except Exception:
                    base_prefix = base_prefix_tag.string.strip('"')
            
            logger.info(f"[Anubis] Решаю PoW (difficulty={difficulty})...")
            
            target = "0" * difficulty
            prefix = random_data.encode("utf-8")
            nonce = 0
            started = time.time()
            
            while True:
                h = hashlib.sha256(prefix + str(nonce).encode("utf-8")).hexdigest()
                if h.startswith(target):
                    elapsed = time.time() - started
                    logger.info(f"[Anubis] PoW решён за {elapsed:.2f}с | nonce={nonce}")
                    break
                nonce += 1
                if nonce % 500_000 == 0:
                    logger.debug(f"[Anubis] ...{nonce:,} попыток")
            
            elapsed_ms = int(elapsed * 1000)
            
            pass_url = urljoin(
                "https://zakupki.gov.ru",
                f"{base_prefix.rstrip('/')}/.within.website/x/cmd/anubis/api/pass-challenge",
            )
            
            params = {
                "id": challenge_id,
                "response": h,
                "nonce": str(nonce),
                "redir": "/",
                "elapsedTime": str(elapsed_ms),
                "method": "fast",
            }
            
            headers = {
                "User-Agent": self.session.headers.get("User-Agent", ""),
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7",
                "Referer": "https://zakupki.gov.ru/",
                "Origin": "https://zakupki.gov.ru",
                "Upgrade-Insecure-Requests": "1",
                "Sec-Fetch-Dest": "document",
                "Sec-Fetch-Mode": "navigate",
                "Sec-Fetch-Site": "same-origin",
                "Sec-Fetch-User": "?1",
            }
            
            r = self.session.get(pass_url, params=params, headers=headers, timeout=30, allow_redirects=False)
            
            if r.status_code in (301, 302, 303, 307, 308):
                logger.info("[Anubis] Challenge пройден, auth-кука получена")
                return True
            
            logger.warning(f"[Anubis] Не удалось пройти challenge: HTTP {r.status_code}")
            return False
            
        except Exception as e:
            logger.error(f"[Anubis] Ошибка при решении challenge: {e}")
            return False
