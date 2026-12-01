"""Компактный BitTorrent-клиент «по требованию» (только стандартная библиотека Python)."""

from .client import TorrentError, TorrentSession  # noqa: F401
from .metainfo import Magnet, Metainfo, parse_magnet  # noqa: F401
from .store import PieceStore  # noqa: F401
