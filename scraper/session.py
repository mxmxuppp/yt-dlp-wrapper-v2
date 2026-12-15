# -*- coding: utf-8 -*-
"""
scraper/session.py
Сетевой транспортный уровень для модуля Scraper.
Управляет HTTP-сессиями, пулом соединений, таймаутами и прозрачной
маршрутизацией через локальный прокси sing-box (127.0.0.1:12211).
"""

from __future__ import annotations

from typing import Optional, Dict, Any, TYPE_CHECKING

if TYPE_CHECKING:
    import requests


class ScraperException(Exception):
    """Базовое исключение подсистемы скрапинга."""
    pass


class ScraperNetworkError(ScraperException):
    """Сетевая ошибка соединения, таймаута или сброса сокета."""
    pass


class GeoBlockError(ScraperException):
    """Контент заблокирован в текущем географическом регионе."""
    pass


class LoginRequiredError(ScraperException):
    """Контент требует обязательной авторизации в аккаунт."""
    pass


class AgeRestrictedError(LoginRequiredError):
    """Контент имеет строгое возрастное ограничение (18+) на уровне платформы."""
    pass


class RateLimitError(ScraperException):
    """Превышен лимит запросов (HTTP 429 / CAPTCHA)."""
    pass


class ContentNotFoundError(ScraperException):
    """Контент удален, скрыт или не существует (HTTP 404)."""
    pass


def create_session(
    proxy_url: Optional[str] = None,
    timeout: float = 6.0,
    headers: Optional[Dict[str, str]] = None,
) -> "requests.Session":
    """
    Создает оптимизированную requests.Session:
    - Пул соединений для быстрого повторного использования TCP-рукопожатий
    - Настройка прокси при передаче proxy_url (например 'http://127.0.0.1:12211')
    """
    import requests
    from requests.adapters import HTTPAdapter
    from urllib3.util.retry import Retry

    session = requests.Session()

    if headers:
        session.headers.update(headers)

    if proxy_url:
        session.proxies = {
            "http": proxy_url,
            "https": proxy_url,
        }

    # Пул соединений с минимальным внутренним retry для устойчивости
    retry_strategy = Retry(
        total=1,
        backoff_factor=0.1,
        status_forcelist=[502, 503, 504],
        raise_on_status=False,
    )
    adapter = HTTPAdapter(
        pool_connections=10,
        pool_maxsize=20,
        max_retries=retry_strategy,
    )
    session.mount("http://", adapter)
    session.mount("https://", adapter)

    return session


def request_json(
    url: str,
    method: str = "GET",
    session: Optional[requests.Session] = None,
    proxy_url: Optional[str] = None,
    headers: Optional[Dict[str, str]] = None,
    json_data: Optional[Any] = None,
    params: Optional[Dict[str, Any]] = None,
    timeout: float = 6.0,
) -> Dict[str, Any]:
    """
    Унифицированное выполнение HTTP-запроса с получением JSON-ответа
    и автоматической трансляцией статус-кодов в типизированные исключения.
    """
    import requests

    close_sess = False
    if session is None:
        sess = create_session(proxy_url=proxy_url, timeout=timeout)
        close_sess = True
    else:
        sess = session

    try:
        try:
            resp = sess.request(
                method=method,
                url=url,
                headers=headers,
                json=json_data,
                params=params,
                timeout=timeout,
            )
        except requests.exceptions.Timeout as e:
            raise ScraperNetworkError(f"Превышен таймаут запроса ({timeout}с): {e}") from e
        except requests.exceptions.ConnectionError as e:
            raise ScraperNetworkError(f"Ошибка сетевого соединения: {e}") from e
        except Exception as e:
            raise ScraperNetworkError(f"Сетевой сбой: {e}") from e

        # Анализ HTTP статус-кодов
        status = resp.status_code
        if status == 404:
            raise ContentNotFoundError("Запрашиваемый ресурс не найден (HTTP 404)")
        elif status == 429:
            raise RateLimitError("Превышен лимит запросов платформы (HTTP 429)")
        elif status in (401, 403):
            # 403 может быть как геоблоком, так и требованием логина
            text_lower = resp.text.lower()
            if "geographic" in text_lower or "country" in text_lower or "region" in text_lower:
                raise GeoBlockError(f"Географическая блокировка (HTTP {status})")
            raise LoginRequiredError(f"Доступ ограничен (HTTP {status})")

        try:
            return resp.json()
        except Exception as e:
            raise ScraperException(f"Ответ сервера не является валидным JSON (статус {status}): {resp.text[:200]}") from e
    finally:
        if close_sess:
            sess.close()


def request_text(
    url: str,
    method: str = "GET",
    session: Optional[requests.Session] = None,
    proxy_url: Optional[str] = None,
    headers: Optional[Dict[str, str]] = None,
    params: Optional[Dict[str, Any]] = None,
    timeout: float = 6.0,
) -> str:
    """
    Унифицированное получение текстового ответа (HTML / Webpage).
    """
    import requests

    close_sess = False
    if session is None:
        sess = create_session(proxy_url=proxy_url, timeout=timeout)
        close_sess = True
    else:
        sess = session

    try:
        try:
            resp = sess.request(
                method=method,
                url=url,
                headers=headers,
                params=params,
                timeout=timeout,
            )
        except requests.exceptions.Timeout as e:
            raise ScraperNetworkError(f"Превышен таймаут запроса ({timeout}с): {e}") from e
        except requests.exceptions.ConnectionError as e:
            raise ScraperNetworkError(f"Ошибка сетевого соединения: {e}") from e
        except Exception as e:
            raise ScraperNetworkError(f"Сетевой сбой: {e}") from e

        status = resp.status_code
        if status == 404:
            raise ContentNotFoundError("Страница не найдена (HTTP 404)")
        elif status == 429:
            raise RateLimitError("Превышен лимит запросов (HTTP 429)")
        elif status in (401, 403):
            text_lower = resp.text.lower()
            if "geographic" in text_lower or "country" in text_lower or "region" in text_lower:
                raise GeoBlockError(f"Географическая блокировка (HTTP {status})")
            raise LoginRequiredError(f"Доступ ограничен (HTTP {status})")

        return resp.text
    finally:
        if close_sess:
            sess.close()
