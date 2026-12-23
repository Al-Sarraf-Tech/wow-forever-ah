from .base import BaseParser, register, load_all, detect, PRIVATE_FILES  # noqa: F401

# Import parser modules so they self-register (order = detection priority for content sniffing).
from . import forever_ah, goonberg_share, auctionator, tsm  # noqa: E402,F401
