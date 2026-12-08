# -*- coding: utf-8 -*-
"""Network & sing-box proxy subsystem (YouTube & YouTube Music, Multi-Profile + Dual-Lane)."""

from .models import (
    ProxyNode,
    ProxyProfile,
    ProxyStatus,
    PRIORITY_COUNTRIES,
    SAFE_REGIONS,
    DEFAULT_PROFILE_ID,
    DEFAULT_PROFILE_NAME,
)
from .proxy_manager import ProxyManager, get_proxy_manager, DEFAULT_SUB_URL

__all__ = [
    "ProxyNode",
    "ProxyProfile",
    "ProxyStatus",
    "PRIORITY_COUNTRIES",
    "SAFE_REGIONS",
    "DEFAULT_PROFILE_ID",
    "DEFAULT_PROFILE_NAME",
    "ProxyManager",
    "get_proxy_manager",
    "DEFAULT_SUB_URL",
]
