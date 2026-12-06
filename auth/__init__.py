# -*- coding: utf-8 -*-
"""Authentication & cookies subsystem (YouTube / YouTube Music only)."""

from .cookie_manager import (
    CookieManager,
    CookieRecord,
    CookieStatus,
    PlatformCookieInfo,
    get_cookie_manager,
)

__all__ = [
    "CookieManager",
    "CookieRecord",
    "CookieStatus",
    "PlatformCookieInfo",
    "get_cookie_manager",
]
