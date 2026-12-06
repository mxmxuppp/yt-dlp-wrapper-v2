# -*- coding: utf-8 -*-
"""
core/version.py
Single source of truth for application version and GitHub Releases coordinates.
Zero heavy imports (safe for Daemon, UI, and build scripts).
"""

from __future__ import annotations

APP_VERSION: str = "2.0.0"

GITHUB_OWNER: str = "mxmxuppp"
GITHUB_REPO: str = "yt-dlp-wrapper-v2"

PORTABLE_ASSET_NAME: str = "yt-dlp-wrapper-v2-portable.zip"
CHECKSUM_ASSET_NAME: str = "yt-dlp-wrapper-v2-portable.zip.sha256"
