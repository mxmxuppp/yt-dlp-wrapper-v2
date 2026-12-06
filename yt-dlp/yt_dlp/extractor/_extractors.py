# flake8: noqa: F401
"""
Slimmed extractors list for yt-dlp:
Exclusively YouTube and Generic fallback.
"""
from .commonprotocols import (
    RtmpIE,
)
from .generic import (
    GenericIE,
)
from .youtube import (
    YoutubeClipIE,
    YoutubeConsentRedirectIE,
    YoutubeFavouritesIE,
    YoutubeHistoryIE,
    YoutubeIE,
    YoutubeLivestreamEmbedIE,
    YoutubeMusicSearchURLIE,
    YoutubeNotificationsIE,
    YoutubePlaylistIE,
    YoutubeRecommendedIE,
    YoutubeSearchIE,
    YoutubeSearchURLIE,
    YoutubeShortsAudioPivotIE,
    YoutubeSubscriptionsIE,
    YoutubeTabIE,
    YoutubeTruncatedIDIE,
    YoutubeTruncatedURLIE,
    YoutubeWatchLaterIE,
    YoutubeYtBeIE,
    YoutubeYtUserIE,
)
