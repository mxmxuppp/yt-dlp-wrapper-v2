# -*- coding: utf-8 -*-
"""
scraper/youtube.py
Высокоскоростной объединенный скрапер для YouTube и YouTube Music.
Использует InnerTube API (клиентские профили VISIONOS и WEB_REMIX),
поддерживает авторизацию SAPISIDHASH через CookieManager, извлечение прямых потоков
без JS-дешифровки сигнатур, а также имеет заложенную масштабируемость для плейлистов.
"""

from __future__ import annotations

import re
import time
import threading
from urllib.parse import urlparse, parse_qs
from typing import Optional, Dict, Any, List, TYPE_CHECKING

if TYPE_CHECKING:
    import requests

from .models import (
    MediaMetadata,
    StreamFormat,
    PlaylistEntry,
    Platform,
    MediaType,
    Chapter,
    SubtitleTrack,
    AudioTrack,
    clean_ytm_author,
)
from .session import (
    request_json,
    ScraperException,
    GeoBlockError,
    LoginRequiredError,
    AgeRestrictedError,
    RateLimitError,
    ContentNotFoundError,
)

try:
    from auth.cookie_manager import get_cookie_manager
except ImportError:
    get_cookie_manager = None


class YouTubeScraper:
    """
    Скрапер YouTube и YouTube Music.
    - Обычный YouTube: профиль VISIONOS (прямые потоки 4K/1080p/Audio без cipher)
    - YouTube Music: профиль WEB_REMIX с авторизацией SAPISIDHASH
    - Плейлисты: поддержка InnerTube Browse API (VL-идентификаторы)
    """

    WEB_CLIENT = {
        "clientName": "WEB",
        "clientVersion": "2.20260708.00.00",
        "hl": "en",
        "gl": "US",
    }

    VISIONOS_CLIENT = {
        "clientName": "VISIONOS",
        "clientVersion": "1.02",
        "deviceMake": "Apple",
        "deviceModel": "RealityDevice17,1",
        "userAgent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 15_7_3) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/26.0 Safari/605.1.15",
        "osName": "visionOS",
        "osVersion": "26.5.23O471",
        "hl": "en",
        "gl": "US",
    }

    MUSIC_CLIENT = {
        "clientName": "WEB_REMIX",
        "clientVersion": "1.20260707.12.00",
        "hl": "en",
        "gl": "US",
    }

    WEB_EMBEDDED_CLIENT = {
        "clientName": "WEB_EMBEDDED_PLAYER",
        "clientVersion": "2.20260708.00.00",
        "hl": "en",
        "gl": "US",
    }

    ANDROID_CLIENT = {
        "clientName": "ANDROID",
        "clientVersion": "21.26.364",
        "androidSdkVersion": 30,
        "osName": "Android",
        "osVersion": "12",
        "platform": "MOBILE",
        "hl": "en",
        "gl": "US",
    }

    def __init__(self, cookie_manager: Optional[Any] = None):
        if cookie_manager is not None:
            self.cookie_manager = cookie_manager
        elif get_cookie_manager is not None:
            try:
                self.cookie_manager = get_cookie_manager()
            except Exception:
                self.cookie_manager = None
        else:
            self.cookie_manager = None

        self._visitor_lock = threading.Lock()
        self._visitor_data: Optional[str] = None
        self._visitor_data_ts: float = 0.0

    def invalidate_visitor_data(self) -> None:
        """Clears cached visitorData (call on proxy rotation or VISIONOS rejection)."""
        with self._visitor_lock:
            self._visitor_data = None
            self._visitor_data_ts = 0.0

    def get_visitor_data(self, session: Optional[requests.Session] = None, proxy_url: Optional[str] = None) -> Optional[str]:
        """
        Динамически запрашивает и кэширует токен visitorData через endpoint /youtubei/v1/visitor_id.
        Критически необходим клиенту VISIONOS для отдачи прямых незашифрованных CDN потоков.
        При ошибке возвращает None (не использует устаревшие жестко закодированные токены).
        """
        now = time.time()
        with self._visitor_lock:
            if self._visitor_data and (now - self._visitor_data_ts) < 86400:
                return self._visitor_data

        try:
            res = request_json(
                url="https://www.youtube.com/youtubei/v1/visitor_id",
                method="POST",
                session=session,
                proxy_url=proxy_url,
                headers={"Origin": "https://www.youtube.com", "Content-Type": "application/json"},
                json_data={"context": {"client": {"clientName": "WEB", "clientVersion": "2.20260708.00.00"}}},
                timeout=2.0,
            )
            v = res.get("responseContext", {}).get("visitorData")
            if v and isinstance(v, str):
                with self._visitor_lock:
                    self._visitor_data = v
                    self._visitor_data_ts = now
                return v
        except Exception:
            pass

        with self._visitor_lock:
            return self._visitor_data


    # ==========================================
    # 1. Анализ и парсинг URL
    # ==========================================
    @staticmethod
    def parse_url(url: str) -> Dict[str, Any]:
        """
        Извлекает video_id, playlist_id и флаг is_music из ссылки YouTube/YTM.
        """
        u = url.strip()
        if not re.match(r"^[a-zA-Z]+://", u):
            u = "https://" + u

        parsed = urlparse(u)
        netloc = parsed.netloc.lower()
        path = parsed.path
        query = parse_qs(parsed.query)

        is_music = "music.youtube.com" in netloc
        video_id: Optional[str] = None
        playlist_id: Optional[str] = None

        # 1. Проверка query: v=...
        if "v" in query:
            cand = query["v"][0].strip()
            if re.match(r"^[a-zA-Z0-9_-]{11}$", cand):
                video_id = cand

        # 2. Проверка query: list=...
        if "list" in query:
            cand = query["list"][0].strip()
            if len(cand) >= 12:
                playlist_id = cand

        # 3. youtu.be/ID
        if "youtu.be" in netloc:
            parts = [p for p in path.split("/") if p]
            if parts and re.match(r"^[a-zA-Z0-9_-]{11}$", parts[0]):
                video_id = parts[0]

        # 4. /shorts/ID, /live/ID, /embed/ID
        match_path = re.search(r"/(?:shorts|live|embed)/([a-zA-Z0-9_-]{11})", path)
        if match_path:
            video_id = match_path.group(1)

        # 5. Прямой 11-значный ID
        if not video_id and re.match(r"^[a-zA-Z0-9_-]{11}$", u.strip()):
            video_id = u.strip()

        # Тип медиа
        media_type = MediaType.VIDEO
        if is_music:
            media_type = MediaType.AUDIO
        elif "/shorts/" in path:
            media_type = MediaType.SHORT
        elif playlist_id and not video_id:
            media_type = MediaType.PLAYLIST

        return {
            "video_id": video_id,
            "playlist_id": playlist_id,
            "is_music": is_music,
            "media_type": media_type,
            "platform": Platform.YOUTUBE_MUSIC if is_music else Platform.YOUTUBE,
        }

    # ==========================================
    # 2. Главный метод скрапинга
    # ==========================================
    def scrape(
        self,
        url: str,
        session: Optional[requests.Session] = None,
        proxy_url: Optional[str] = None,
        timeout: float = 6.0,
        client_profile: Optional[str] = None,
    ) -> MediaMetadata:
        """
        Универсальный скрапинг YouTube/YTM ссылки (видео, трек или плейлист).
        """
        info = self.parse_url(url)
        video_id = info["video_id"]
        playlist_id = info["playlist_id"]
        is_music = info["is_music"]

        # Если передан чистый URL плейлиста без video_id
        if not video_id and playlist_id:
            return self.scrape_playlist(
                playlist_id=playlist_id,
                is_music=is_music,
                session=session,
                proxy_url=proxy_url,
                timeout=timeout,
            )

        if not video_id:
            raise ContentNotFoundError(f"Не удалось извлечь YouTube Video ID из URL: {url}")

        # Скрапинг одиночного видео/трека
        metadata = self.scrape_video(
            video_id=video_id,
            is_music=is_music,
            session=session,
            proxy_url=proxy_url,
            timeout=timeout,
            client_profile=client_profile,
        )

        # Если в ссылке также присутствовал playlist_id — обогащаем метаданные
        if playlist_id:
            metadata.playlist_id = playlist_id
            try:
                # Фоновое получение элементов плейлиста для масштабируемости
                pl_meta = self.scrape_playlist(
                    playlist_id=playlist_id,
                    is_music=is_music,
                    session=session,
                    proxy_url=proxy_url,
                    timeout=min(timeout, 4.0),
                )
                metadata.is_playlist = True
                metadata.playlist_title = pl_meta.playlist_title or pl_meta.title
                metadata.playlist_count = pl_meta.playlist_count or len(pl_meta.entries)
                metadata.entries = pl_meta.entries
            except Exception:
                pass

        return metadata

    # ==========================================
    # 3. Скрапинг видео / трека (InnerTube Player API)
    # ==========================================
    def scrape_video(
        self,
        video_id: str,
        is_music: bool = False,
        session: Optional[requests.Session] = None,
        proxy_url: Optional[str] = None,
        timeout: float = 4.0,
        client_profile: Optional[str] = None,
    ) -> MediaMetadata:
        """
        Извлекает метаданные и прямые потоки видео или трека через InnerTube Player API.
        """
        t0 = time.time()

        # Выбор профиля клиента InnerTube
        if client_profile == "WEB_EMBEDDED":
            endpoint = "https://www.youtube.com/youtubei/v1/player?prettyPrint=false"
            client_ctx = dict(self.WEB_EMBEDDED_CLIENT)
            origin = "https://www.youtube.com"
            headers = {
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36",
                "Referer": f"https://www.youtube.com/embed/{video_id}",
                "Origin": origin,
                "Content-Type": "application/json",
            }
        elif client_profile == "ANDROID":
            endpoint = "https://www.youtube.com/youtubei/v1/player?prettyPrint=false"
            client_ctx = dict(self.ANDROID_CLIENT)
            origin = "https://www.youtube.com"
            headers = {
                "User-Agent": "com.google.android.youtube/21.26.364 (Linux; U; Android 12; en_US; Pixel 6)",
                "Origin": origin,
                "Content-Type": "application/json",
            }
        elif client_profile == "WEB_REMIX" or (is_music and not client_profile):
            endpoint = "https://music.youtube.com/youtubei/v1/player?prettyPrint=false"
            client_ctx = dict(self.MUSIC_CLIENT)
            origin = "https://music.youtube.com"
            headers = {
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36",
                "Referer": "https://music.youtube.com/",
                "Origin": origin,
                "Content-Type": "application/json",
            }
            if self.cookie_manager:
                auth_headers = self.cookie_manager.get_youtube_auth_headers(origin=origin, include_cookies=True)
                headers.update(auth_headers)
        elif client_profile == "VISIONOS":
            endpoint = "https://www.youtube.com/youtubei/v1/player?prettyPrint=false"
            client_ctx = dict(self.VISIONOS_CLIENT)
            v_data = self.get_visitor_data(session=session, proxy_url=proxy_url)
            if v_data:
                client_ctx["visitorData"] = v_data
            origin = "https://www.youtube.com"
            headers = {
                "User-Agent": client_ctx["userAgent"],
                "X-YouTube-Client-Name": "101",
                "X-YouTube-Client-Version": client_ctx["clientVersion"],
                "Origin": origin,
                "Content-Type": "application/json",
            }
        else:
            # Десктопный клиент WEB (основной стандартный клиент с поддержкой всех кук и обхода 18+)
            endpoint = "https://www.youtube.com/youtubei/v1/player?prettyPrint=false"
            client_ctx = dict(self.WEB_CLIENT)
            origin = "https://www.youtube.com"
            headers = {
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36",
                "Referer": "https://www.youtube.com/",
                "Origin": origin,
                "Content-Type": "application/json",
            }
            if self.cookie_manager:
                auth_headers = self.cookie_manager.get_youtube_auth_headers(origin=origin, include_cookies=True)
                headers.update(auth_headers)

        payload = {
            "context": {
                "client": client_ctx,
            },
            "videoId": video_id,
            "contentCheckOk": True,
            "racyCheckOk": True,
        }
        if client_profile == "VISIONOS":
            # Динамический signatureTimestamp (число дней от Unix-эпохи)
            sts = int(time.time() / 86400)
            payload["playbackContext"] = {
                "contentPlaybackContext": {
                    "html5Preference": "HTML5_PREF_WANTS",
                    "signatureTimestamp": sts if sts > 20000 else 20724,
                }
            }

        data = request_json(
            url=endpoint,
            method="POST",
            session=session,
            proxy_url=proxy_url,
            headers=headers,
            json_data=payload,
            timeout=timeout,
        )

        elapsed = round((time.time() - t0) * 1000)

        # Проверка статуса воспроизводимости (playabilityStatus)
        playability = data.get("playabilityStatus", {})
        status = playability.get("status", "UNKNOWN").upper()

        # Быстрый фоллбек при bot-check или unplayable (включая YouTube Music) с жестким бюджетом времени:
        fallback_deadline = t0 + max(float(timeout) * 1.8, 6.0)
        if status != "OK":
            # 1. Если был вызван не WEB-клиент, пробуем десктопный WEB с куками
            rem = fallback_deadline - time.time()
            if client_profile != "WEB" and rem >= 0.8:
                try:
                    web_payload = {
                        "context": {"client": dict(self.WEB_CLIENT)},
                        "videoId": video_id,
                        "contentCheckOk": True,
                        "racyCheckOk": True,
                    }
                    web_headers = {
                        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36",
                        "Referer": "https://www.youtube.com/",
                        "Origin": "https://www.youtube.com",
                        "Content-Type": "application/json",
                    }
                    if self.cookie_manager:
                        auth_headers = self.cookie_manager.get_youtube_auth_headers(origin="https://www.youtube.com", include_cookies=True)
                        web_headers.update(auth_headers)
                    web_data = request_json(
                        url="https://www.youtube.com/youtubei/v1/player?prettyPrint=false",
                        method="POST",
                        session=session,
                        proxy_url=proxy_url,
                        headers=web_headers,
                        json_data=web_payload,
                        timeout=min(timeout, rem),
                    )
                    web_status = web_data.get("playabilityStatus", {}).get("status", "").upper()
                    web_sd = web_data.get("streamingData", {})
                    web_direct = [f for f in (web_sd.get("formats", []) + web_sd.get("adaptiveFormats", [])) if "url" in f]
                    web_has_rich = len(web_direct) >= 5 or any(
                        "audio" in str(f.get("mimeType", "")) and "video" not in str(f.get("mimeType", ""))
                        for f in web_direct
                    )
                    if web_status == "OK" and web_has_rich:
                        data = web_data
                        status = "OK"
                except Exception:
                    pass

            # 2. Быстрый фоллбек на WEB_EMBEDDED при bot-check или unplayable
            rem = fallback_deadline - time.time()
            if status != "OK" and rem >= 0.8:
                try:
                    emb_payload = {
                        "context": {"client": dict(self.WEB_EMBEDDED_CLIENT)},
                        "videoId": video_id,
                        "contentCheckOk": True,
                        "racyCheckOk": True,
                    }
                    emb_headers = {
                        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36",
                        "Referer": f"https://www.youtube.com/embed/{video_id}",
                        "Origin": "https://www.youtube.com",
                        "Content-Type": "application/json",
                    }
                    emb_data = request_json(
                        url="https://www.youtube.com/youtubei/v1/player?prettyPrint=false",
                        method="POST",
                        session=session,
                        proxy_url=proxy_url,
                        headers=emb_headers,
                        json_data=emb_payload,
                        timeout=min(timeout, rem),
                    )
                    emb_status = emb_data.get("playabilityStatus", {}).get("status", "").upper()
                    emb_sd = emb_data.get("streamingData", {})
                    emb_direct = [f for f in (emb_sd.get("formats", []) + emb_sd.get("adaptiveFormats", [])) if "url" in f]
                    emb_has_rich = len(emb_direct) >= 5 or any(
                        "audio" in str(f.get("mimeType", "")) and "video" not in str(f.get("mimeType", ""))
                        for f in emb_direct
                    )
                    if emb_status == "OK" and emb_has_rich:
                        data = emb_data
                        status = "OK"
                except Exception:
                    pass

            # 3. Быстрый фоллбек на VISIONOS при bot-check или unplayable
            rem = fallback_deadline - time.time()
            if status != "OK" and client_profile != "VISIONOS" and rem >= 0.8:
                try:
                    vis_ctx = dict(self.VISIONOS_CLIENT)
                    v_data = self.get_visitor_data(session=session, proxy_url=proxy_url)
                    if v_data:
                        vis_ctx["visitorData"] = v_data
                    sts = int(time.time() / 86400)
                    vis_payload = {
                        "context": {"client": vis_ctx},
                        "videoId": video_id,
                        "contentCheckOk": True,
                        "racyCheckOk": True,
                        "playbackContext": {
                            "contentPlaybackContext": {
                                "html5Preference": "HTML5_PREF_WANTS",
                                "signatureTimestamp": sts if sts > 20000 else 20724,
                            }
                        },
                    }
                    vis_headers = {
                        "User-Agent": vis_ctx["userAgent"],
                        "X-YouTube-Client-Name": "101",
                        "X-YouTube-Client-Version": vis_ctx["clientVersion"],
                        "Origin": "https://www.youtube.com",
                        "Content-Type": "application/json",
                    }
                    vis_data = request_json(
                        url="https://www.youtube.com/youtubei/v1/player?prettyPrint=false",
                        method="POST",
                        session=session,
                        proxy_url=proxy_url,
                        headers=vis_headers,
                        json_data=vis_payload,
                        timeout=min(timeout, rem),
                    )
                    vis_status = vis_data.get("playabilityStatus", {}).get("status", "").upper()
                    if vis_status == "OK" and vis_data.get("streamingData"):
                        data = vis_data
                        status = "OK"
                except Exception:
                    pass

        if status != "OK":
            if client_profile == "VISIONOS":
                # Drop cached visitorData whenever VISIONOS is rejected (bot-check, IP mismatch, UNPLAYABLE).
                self.invalidate_visitor_data()

            reason = playability.get("reason", "Видео недоступно")
            subreason = ""
            error_screen = playability.get("errorScreen", {}).get("playerErrorMessageRenderer", {})
            subruns = error_screen.get("subreason", {}).get("runs", [])
            if subruns:
                subreason = " ".join(r.get("text", "") for r in subruns)

            full_msg = f"{reason}. {subreason}".strip()
            msg_lower = full_msg.lower()

            # 1. Истинное возрастное ограничение (только при явных маркерах)
            is_explicit_age = (
                status == "AGE_CHECK_REQUIRED"
                or "inappropriate for some users" in msg_lower
                or "confirm your age" in msg_lower
                or "подтвердите свой возраст" in msg_lower
            )
            if is_explicit_age:
                raise AgeRestrictedError(f"Возрастное ограничение YouTube (18+): {full_msg}")

            # 2. Региональная блокировка
            is_geo = (
                "unavailable in your country" in msg_lower
                or "country domain" in msg_lower
                or "not available in your region" in msg_lower
                or "gema" in msg_lower
                or "juschg" in msg_lower
                or "geoblock" in msg_lower
                or ("unavailable" in msg_lower and "country" in msg_lower)
            )
            if is_geo:
                raise GeoBlockError(f"Контент заблокирован в данном регионе: {full_msg}")

            # 3. Бот-чек / капча / rate-limit
            is_bot = (
                "bot" in msg_lower
                or "unusual traffic" in msg_lower
                or "captcha" in msg_lower
            )
            if is_bot:
                raise RateLimitError(f"YouTube требует подтверждение (бот-чек): {full_msg}")

            # 4. Требование входа в аккаунт vs недоступность (UNPLAYABLE)
            is_login_required = (
                status == "LOGIN_REQUIRED"
                or any(
                    tok in msg_lower
                    for tok in ("sign in", "log in", "login", "private", "members-only", "membership", "premium", "войдите")
                )
            )
            if is_login_required:
                raise LoginRequiredError(f"Требуется авторизация в YouTube: {full_msg}")
            elif status == "UNPLAYABLE":
                raise ContentNotFoundError(f"Видео недоступно: {full_msg}")
            elif status == "LIVE_STREAM_OFFLINE":
                raise ContentNotFoundError(f"Прямой эфир завершен или еще не начался: {full_msg}")
            else:
                raise ScraperException(f"YouTube вернул ошибку [{status}]: {full_msg}")

        # Извлечение информации о видео
        video_details = data.get("videoDetails", {})
        title = video_details.get("title", f"YouTube Video {video_id}")
        author = video_details.get("author", "YouTube")
        if is_music:
            author = clean_ytm_author(author) or author
        channel_id = video_details.get("channelId")
        duration = int(video_details.get("lengthSeconds") or 0)
        description = video_details.get("shortDescription", "")

        # Обложка
        thumbnails_raw = video_details.get("thumbnail", {}).get("thumbnails", [])
        best_thumb = f"https://i.ytimg.com/vi/{video_id}/maxresdefault.jpg"
        if thumbnails_raw:
            # Сортируем по ширине
            sorted_thumbs = sorted(thumbnails_raw, key=lambda t: t.get("width", 0), reverse=True)
            best_thumb = sorted_thumbs[0].get("url", best_thumb)

        # Потоки (streamingData)
        streaming_data = data.get("streamingData", {})
        raw_formats = streaming_data.get("formats", []) + streaming_data.get("adaptiveFormats", [])
        parsed_formats = self._parse_formats(raw_formats)

        # Субтитры (Captions & Translation Languages)
        def _ensure_vtt_url(raw_url: str) -> str:
            if not raw_url:
                return raw_url
            if re.search(r"([?&])fmt=[^&]*", raw_url):
                return re.sub(r"([?&])fmt=[^&]*", r"\1fmt=vtt", raw_url)
            sep = "&" if "?" in raw_url else "?"
            return f"{raw_url}{sep}fmt=vtt"

        subtitles: List[SubtitleTrack] = []
        captions_renderer = data.get("captions", {}).get("playerCaptionsTracklistRenderer", {})
        raw_captions = captions_renderer.get("captionTracks", [])
        base_trans_url = None
        native_langs = set()

        for ct in raw_captions:
            lang = ct.get("languageCode") or "unknown"
            name_obj = ct.get("name") or {}
            c_name = name_obj.get("simpleText") or (name_obj.get("runs", [{}])[0].get("text") if isinstance(name_obj.get("runs"), list) else lang)
            base_url = ct.get("baseUrl")
            if base_url:
                vtt_url = _ensure_vtt_url(base_url)
                is_auto = ct.get("kind") == "asr" or "auto" in str(c_name).lower()
                native_langs.add(lang)
                subtitles.append(SubtitleTrack(
                    language=lang,
                    name=str(c_name or lang),
                    url=vtt_url,
                    is_auto=is_auto,
                    ext="vtt",
                    is_translation=False,
                ))
                if not base_trans_url or (not is_auto and ct.get("isTranslatable", True)):
                    base_trans_url = vtt_url

        # Языки автоперевода (translationLanguages) - виртуальные потоки перевода
        if base_trans_url:
            trans_langs = captions_renderer.get("translationLanguages", [])
            for tl in trans_langs:
                t_code = tl.get("languageCode")
                if not t_code or t_code in native_langs:
                    continue
                t_name_obj = tl.get("languageName") or {}
                t_name = t_name_obj.get("simpleText") or (t_name_obj.get("runs", [{}])[0].get("text") if isinstance(t_name_obj.get("runs"), list) else t_code)
                t_url = f"{base_trans_url}&tlang={t_code}"
                subtitles.append(SubtitleTrack(
                    language=t_code,
                    name=f"{t_name} (auto)",
                    url=t_url,
                    is_auto=True,
                    ext="vtt",
                    is_translation=True,
                ))

        # Группировка звуковых дорожек (AudioTracks)
        audio_tracks_map: Dict[str, AudioTrack] = {}
        for fmt in parsed_formats:
            if not fmt.has_audio or fmt.has_video:
                continue
            tid = fmt.audio_track_id or (fmt.language or "default")
            tname = fmt.audio_track_name or ("Оригинал" if fmt.is_default_audio else (fmt.language or "Аудио"))
            tlang = fmt.language or "und"
            if tid not in audio_tracks_map:
                audio_tracks_map[tid] = AudioTrack(
                    id=tid,
                    name=tname,
                    language=tlang,
                    is_default=fmt.is_default_audio,
                    formats=[],
                )
            audio_tracks_map[tid].formats.append(fmt)

        audio_tracks = list(audio_tracks_map.values())
        audio_tracks.sort(key=lambda t: (0 if t.is_default else 1, t.name))

        # Главы / Части (Chapters)
        chapters: List[Chapter] = self._extract_chapters(data, description, duration)

        platform = Platform.YOUTUBE_MUSIC if is_music else Platform.YOUTUBE
        media_type = MediaType.AUDIO if is_music else MediaType.VIDEO

        metadata = MediaMetadata(
            id=video_id,
            title=title,
            author=author,
            author_id=channel_id,
            duration=duration,
            thumbnail_url=best_thumb,
            thumbnails=thumbnails_raw,
            platform=platform,
            media_type=media_type,
            description=description,
            formats=parsed_formats,
            chapters=chapters,
            subtitles=subtitles,
            audio_tracks=audio_tracks,
            source="innertube",
            used_proxy=bool(proxy_url),
            elapsed_ms=elapsed,
            raw_data={"playabilityStatus": playability},
        )
        metadata.auto_select_best_formats()
        return metadata

    # ==========================================
    # 4. Скрапинг плейлистов (Browse API)
    # ==========================================
    def scrape_playlist(
        self,
        playlist_id: str,
        is_music: bool = False,
        session: Optional[requests.Session] = None,
        proxy_url: Optional[str] = None,
        timeout: float = 6.0,
    ) -> MediaMetadata:
        """
        Масштабируемый скрапинг плейлиста через InnerTube Browse API.
        Возвращает MediaMetadata со списком entries (PlaylistEntry).
        """
        t0 = time.time()

        browse_id = playlist_id if playlist_id.startswith("VL") else f"VL{playlist_id}"
        endpoint = "https://www.youtube.com/youtubei/v1/browse?prettyPrint=false"

        client_ctx = dict(self.VISIONOS_CLIENT)
        headers = {
            "User-Agent": client_ctx["userAgent"],
            "X-YouTube-Client-Name": "101",
            "X-YouTube-Client-Version": client_ctx["clientVersion"],
            "Origin": "https://www.youtube.com",
            "Content-Type": "application/json",
        }

        payload = {
            "context": {"client": client_ctx},
            "browseId": browse_id,
        }

        data = request_json(
            url=endpoint,
            method="POST",
            session=session,
            proxy_url=proxy_url,
            headers=headers,
            json_data=payload,
            timeout=timeout,
        )
        elapsed = round((time.time() - t0) * 1000)

        # Парсинг заголовка и информации плейлиста
        pl_header = data.get("header", {}).get("playlistHeaderRenderer") or data.get("header", {}).get("pageHeaderRenderer") or {}
        
        # Название плейлиста
        title = f"Playlist {playlist_id}"
        if "title" in pl_header:
            t_obj = pl_header["title"]
            if isinstance(t_obj, dict):
                if "runs" in t_obj and t_obj["runs"]:
                    title = t_obj["runs"][0].get("text", title)
                elif "simpleText" in t_obj:
                    title = t_obj["simpleText"]

        # Автор
        author = "YouTube"
        owner_obj = pl_header.get("ownerText") or pl_header.get("author") or {}
        if isinstance(owner_obj, dict) and "runs" in owner_obj and owner_obj["runs"]:
            author = owner_obj["runs"][0].get("text", author)
        if is_music:
            author = clean_ytm_author(author) or author

        # Описание
        desc_obj = pl_header.get("descriptionText") or {}
        description = ""
        if isinstance(desc_obj, dict) and "runs" in desc_obj and desc_obj["runs"]:
            description = desc_obj["runs"][0].get("text", "")

        # Количество видео
        total_count = None
        num_videos_obj = pl_header.get("numVideosText") or {}
        if isinstance(num_videos_obj, dict) and "runs" in num_videos_obj and num_videos_obj["runs"]:
            count_str = num_videos_obj["runs"][0].get("text", "").replace(",", "").replace(" ", "").strip()
            if count_str.isdigit():
                total_count = int(count_str)

        # Обложка
        thumb_candidates = pl_header.get("playlistHeaderBanner", {}).get("heroSuperImage", {}).get("thumbnails", [])
        thumbnail_url = thumb_candidates[-1].get("url", "") if thumb_candidates else ""

        # Извлечение видео из структуры browse
        entries: List[PlaylistEntry] = []
        contents_root = data.get("contents", {})
        
        # Поддержка singleColumnBrowseResultsRenderer и twoColumnBrowseResultsRenderer
        tabs = (
            contents_root.get("singleColumnBrowseResultsRenderer", {}).get("tabs", [])
            or contents_root.get("twoColumnBrowseResultsRenderer", {}).get("tabs", [])
        )

        for tab in tabs:
            tab_content = tab.get("tabRenderer", {}).get("content", {})
            sec_list = tab_content.get("sectionListRenderer", {}).get("contents", [])
            for sec in sec_list:
                sec_content = sec.get("itemSectionRenderer", {}).get("contents", [])
                if not sec_content and "playlistVideoListRenderer" in sec:
                    sec_content = [sec]
                for it in sec_content:
                    pl_renderer = it.get("playlistVideoListRenderer") or it.get("musicPlaylistShelfRenderer") or {}
                    pl_items = pl_renderer.get("contents", [])
                    for idx, vitem in enumerate(pl_items, start=1):
                        renderer = vitem.get("playlistVideoRenderer") or vitem.get("musicResponsiveListItemRenderer")
                        if not renderer:
                            continue
                        vid = renderer.get("videoId")
                        
                        # Извлечение названия
                        vtitle = f"Video {idx}"
                        t_runs = renderer.get("title", {}).get("runs", [])
                        if t_runs:
                            vtitle = t_runs[0].get("text", vtitle)
                        elif "simpleText" in renderer.get("title", {}):
                            vtitle = renderer["title"]["simpleText"]

                        # Извлечение автора
                        vauthor = author
                        byline_runs = renderer.get("shortBylineText", {}).get("runs", [])
                        if byline_runs:
                            vauthor = byline_runs[0].get("text", vauthor)
                        if is_music:
                            vauthor = clean_ytm_author(vauthor) or vauthor

                        # Извлечение длительности
                        vlen = int(renderer.get("lengthSeconds") or 0)

                        # Превью
                        vthumbs = renderer.get("thumbnail", {}).get("thumbnails", [])
                        vthumb = vthumbs[-1].get("url", "") if vthumbs else (f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg" if vid else "")

                        if not thumbnail_url and vthumb:
                            thumbnail_url = vthumb

                        if vid:
                            entries.append(
                                PlaylistEntry(
                                    id=str(vid),
                                    title=str(vtitle),
                                    url=f"https://www.youtube.com/watch?v={vid}&list={playlist_id}",
                                    index=idx,
                                    duration=vlen,
                                    author=str(vauthor),
                                    thumbnail_url=str(vthumb),
                                )
                            )

        return MediaMetadata(
            id=playlist_id,
            title=title,
            author=author,
            duration=sum(e.duration for e in entries),
            thumbnail_url=thumbnail_url,
            platform=Platform.YOUTUBE_MUSIC if is_music else Platform.YOUTUBE,
            media_type=MediaType.PLAYLIST,
            description=description,
            is_playlist=True,
            playlist_id=playlist_id,
            playlist_title=title,
            playlist_count=total_count or len(entries),
            entries=entries,
            source="innertube",
            used_proxy=bool(proxy_url),
            elapsed_ms=elapsed,
        )

    # ==========================================
    # 5. Парсинг глав / частей (Chapters)
    # ==========================================
    @staticmethod
    def _extract_chapters(data: Dict[str, Any], description: str, duration: int) -> List[Chapter]:
        """
        Извлекает главы видео из маркеров InnerTube (markersMap / macroMarkersListItemRenderer)
        или путем парсинга таймкодов из описания ролика (HH:MM:SS Название).
        """
        chapters: List[Chapter] = []

        def _parse_time(t_str: str) -> Optional[float]:
            parts = str(t_str).strip().split(":")
            try:
                if len(parts) == 3:
                    return int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2])
                elif len(parts) == 2:
                    return int(parts[0]) * 60 + float(parts[1])
                elif len(parts) == 1 and parts[0].isdigit():
                    return float(parts[0])
            except Exception:
                pass
            return None

        # 1. Поиск структурированных маркеров в playerOverlays / markersMap
        try:
            markers = []
            overlays = data.get("playerOverlays", {}).get("playerOverlayRenderer", {})
            panels = overlays.get("decoratedPlayerBarRenderer", {}).get("decoratedPlayerBarRenderer", {}).get("playerBar", {}).get("multiMarkersPlayerBarRenderer", {}).get("markersMap", [])
            for m in panels:
                if m.get("key") in ("AUTO_CHAPTERS", "DESCRIPTION_CHAPTERS"):
                    markers = m.get("value", {}).get("chapters", [])
                    break

            for m in markers:
                chap_r = m.get("chapterRenderer") or {}
                c_title = chap_r.get("title", {}).get("simpleText") or chap_r.get("title", {}).get("runs", [{}])[0].get("text", "")
                t_ms = chap_r.get("timeRangeStartMillis", 0)
                if c_title and t_ms is not None:
                    start_sec = t_ms / 1000.0
                    chapters.append(Chapter(title=c_title.strip(), start_time=start_sec, end_time=float(duration)))

            if len(chapters) >= 2:
                for i in range(len(chapters) - 1):
                    chapters[i].end_time = chapters[i + 1].start_time
                if duration > 0:
                    chapters[-1].end_time = float(duration)
                return chapters
        except Exception:
            pass

        # 2. Поиск таймкодов в описании ролика
        if description and duration > 0:
            raw_parsed = []
            # Шаблон 1: ^00:00 Intro или 00:00:00 Intro
            p1 = re.compile(r"^\s*((?:\d+:)?\d{1,2}:\d{2})\b[\s\-\:\.\)]+\s*(.+?)\s*$", re.MULTILINE)
            for m in p1.finditer(description):
                t_sec = _parse_time(m.group(1))
                t_title = m.group(2).strip(" -:.")
                if t_sec is not None and t_title:
                    raw_parsed.append((t_sec, t_title))

            # Шаблон 2: ^Intro (00:00) или Intro - 00:00
            if not raw_parsed:
                p2 = re.compile(r"^\s*(.+?)\s*[\(\[\-\s]+((?:\d+:)?\d{1,2}:\d{2})[\)\]\s]*$", re.MULTILINE)
                for m in p2.finditer(description):
                    t_title = m.group(1).strip(" -:.")
                    t_sec = _parse_time(m.group(2))
                    if t_sec is not None and t_title:
                        raw_parsed.append((t_sec, t_title))

            if len(raw_parsed) >= 2:
                raw_parsed.sort(key=lambda x: x[0])
                valid = []
                for s, title in raw_parsed:
                    if s <= duration and (not valid or s > valid[-1][0]):
                        valid.append((s, title))

                for i, (start_sec, title) in enumerate(valid):
                    end_sec = valid[i + 1][0] if i + 1 < len(valid) else float(duration)
                    chapters.append(Chapter(title=title, start_time=start_sec, end_time=end_sec))

        return chapters

    # ==========================================
    # 6. Парсинг форматов (StreamFormat)
    # ==========================================
    def _parse_formats(self, raw_formats: List[Dict[str, Any]]) -> List[StreamFormat]:
        """
        Преобразует сырые форматы streamingData в список типизированных StreamFormat.
        Отбирает только потоки с прямыми рабочими ссылками (url).
        Корректно извлекает аудиодорожки для видео с дубляжом/многоязычным аудио (multi-audio).
        """
        parsed: List[StreamFormat] = []
        seen_keys = set()
        seen_format_ids = set()

        # Определение дефолтной звуковой дорожки и наличия нескольких дорожек
        default_track_id = None
        unique_audio_tracks = set()
        for rf in raw_formats:
            at = rf.get("audioTrack")
            if at:
                tid = at.get("id")
                if tid:
                    unique_audio_tracks.add(tid)
                if at.get("audioIsDefault"):
                    default_track_id = tid

        has_multiple_tracks = len(unique_audio_tracks) > 1

        for rf in raw_formats:
            url = rf.get("url")
            # Если прямой URL отсутствует (требуется cipher) — пропускаем (yt-dlp fallback сделает)
            if not url:
                continue

            itag = str(rf.get("itag", ""))
            if not itag:
                continue

            mime_type = rf.get("mimeType", "")
            has_video = "video" in mime_type
            has_audio = "audio" in mime_type or "audioQuality" in rf or "audioChannels" in rf

            # Извлечение метаданных звуковой дорожки (audioTrack)
            at = rf.get("audioTrack")
            track_id = at.get("id") if at else None
            track_name = at.get("displayName") if at else None
            is_def_track = False
            lang = None

            if has_audio and not has_video:
                if at:
                    is_def_track = bool(at.get("audioIsDefault", False)) or (track_id == default_track_id)
                    lang = track_id.split(".")[0] if track_id else None
                else:
                    is_def_track = True

                # Ключ дедупликации потоков (itag, track_id)
                dedup_key = (itag, track_id or "default")
                if dedup_key in seen_keys:
                    continue
                seen_keys.add(dedup_key)

                # Формирование уникального format_id
                if has_multiple_tracks:
                    if is_def_track and itag not in seen_format_ids:
                        fmt_id = itag
                    else:
                        suffix = lang or track_id or "dub"
                        candidate = f"{itag}-{suffix}"
                        if candidate in seen_format_ids:
                            candidate = f"{itag}-{track_id}" if track_id else f"{candidate}_{len(parsed)}"
                        fmt_id = candidate
                else:
                    fmt_id = itag
            else:
                dedup_key = itag
                if dedup_key in seen_keys:
                    continue
                seen_keys.add(dedup_key)
                fmt_id = itag

            seen_format_ids.add(fmt_id)

            ext = "mp4"
            if "webm" in mime_type:
                ext = "webm"
            elif "mp4" in mime_type or "m4a" in mime_type:
                ext = "m4a" if has_audio and not has_video else "mp4"

            # Кодеки: codecs="avc1.640028, mp4a.40.2"
            vcodec = None
            acodec = None
            match_codecs = re.search(r'codecs="([^"]+)"', mime_type)
            if match_codecs:
                codec_str = match_codecs.group(1)
                parts = [p.strip() for p in codec_str.split(",")]
                if has_video and parts:
                    vcodec = parts[0]
                    if len(parts) > 1 and has_audio:
                        acodec = parts[1]
                elif has_audio and parts:
                    acodec = parts[0]

            quality_label = rf.get("qualityLabel") or rf.get("quality")
            abr = rf.get("audioBitrate") or (rf.get("bitrate", 0) // 1000 if has_audio and not has_video else None)
            vbr = (rf.get("bitrate", 0) // 1000) if has_video else None
            filesize = int(rf.get("contentLength") or 0) or None

            init_range = None
            raw_init = rf.get("initRange")
            if isinstance(raw_init, dict) and "start" in raw_init and "end" in raw_init:
                try:
                    rs, re_ = int(raw_init["start"]), int(raw_init["end"])
                    if rs >= 0 and re_ >= rs:
                        init_range = (rs, re_)
                except (ValueError, TypeError):
                    pass

            index_range = None
            raw_idx = rf.get("indexRange")
            if isinstance(raw_idx, dict) and "start" in raw_idx and "end" in raw_idx:
                try:
                    rs, re_ = int(raw_idx["start"]), int(raw_idx["end"])
                    if rs >= 0 and re_ >= rs:
                        index_range = (rs, re_)
                except (ValueError, TypeError):
                    pass

            fmt = StreamFormat(
                format_id=fmt_id,
                url=url,
                ext=ext,
                resolution=quality_label if has_video else None,
                width=rf.get("width"),
                height=rf.get("height"),
                fps=rf.get("fps"),
                vcodec=vcodec,
                acodec=acodec,
                abr=abr,
                vbr=vbr,
                filesize=filesize,
                has_video=has_video,
                has_audio=has_audio,
                quality_label=quality_label or (f"{abr}kbps" if abr else None),
                language=lang,
                audio_track_id=track_id,
                audio_track_name=track_name,
                is_default_audio=is_def_track,
                init_range=init_range,
                index_range=index_range,
            )
            parsed.append(fmt)

        return parsed
