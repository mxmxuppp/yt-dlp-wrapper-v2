# -*- coding: utf-8 -*-
"""Network & sing-box proxy subsystem (YouTube & YouTube Music only)."""

from .models import ProxyNode, ProxyStatus, PRIORITY_COUNTRIES, SAFE_REGIONS
from .proxy_manager import ProxyManager, get_proxy_manager, DEFAULT_SUB_URL

__all__ = [
    "ProxyNode",
    "ProxyStatus",
    "PRIORITY_COUNTRIES",
    "SAFE_REGIONS",
    "ProxyManager",
    "get_proxy_manager",
    "DEFAULT_SUB_URL",
]
