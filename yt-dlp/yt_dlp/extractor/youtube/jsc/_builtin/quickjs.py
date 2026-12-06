from __future__ import annotations

from yt_dlp.extractor.youtube.jsc._builtin.ejs import EJSBaseJCP
from yt_dlp.extractor.youtube.jsc.provider import (
    JsChallengeProvider,
    JsChallengeProviderError,
    JsChallengeRequest,
    register_preference,
    register_provider,
)
from yt_dlp.extractor.youtube.pot._provider import BuiltinIEContentProvider


@register_provider
class QuickJSJCP(EJSBaseJCP, BuiltinIEContentProvider):
    PROVIDER_NAME = 'quickjs'
    JS_RUNTIME_NAME = 'quickjs'

    def _run_js_runtime(self, stdin: str, /) -> str:
        from yt_dlp.utils._quickjs_embedded import run_js_script

        try:
            embedded = run_js_script(stdin)
        except Exception as exc:
            raise JsChallengeProviderError(f'Embedded QuickJS failed: {exc}') from exc
        if embedded is not None:
            return embedded
        raise JsChallengeProviderError('Embedded QuickJS module is unavailable. External runtimes are disabled.')


@register_preference(QuickJSJCP)
def preference(provider: JsChallengeProvider, requests: list[JsChallengeRequest]) -> int:
    return 950
