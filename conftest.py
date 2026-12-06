# -*- coding: utf-8 -*-
"""
conftest.py
Shared pytest fixtures for yt-dlp-wrapper v2.
All Registry tests run strictly under an isolated HKCU test root and clean up in finally.
"""

from __future__ import annotations

import os
import sys
import uuid
import pytest

PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from core.paths import ensure_local_ytdlp_in_path
from core.registry_store import RegistryStore, set_registry_root, get_registry_root

ensure_local_ytdlp_in_path()


@pytest.fixture
def isolated_registry():
    """
    Redirects global RegistryStore root to a unique HKCU test subkey
    and guarantees full recursive deletion on teardown.
    Never touches HKCU\\Software\\yt-dlp-wrapper.
    """
    prev_root = get_registry_root()
    test_root = rf"Software\yt-dlp-wrapper-test-{os.getpid()}-{uuid.uuid4().hex[:8]}"
    set_registry_root(test_root)
    store = RegistryStore(test_root)
    try:
        yield store
    finally:
        try:
            store.delete_root_tree()
        finally:
            set_registry_root(prev_root)
