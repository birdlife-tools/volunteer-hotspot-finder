"""Volunteer Hotspot Finder - identify data gaps for citizen science coverage."""

__version__ = "0.2.0"

from .config import Config
from .finder import HotspotFinder

__all__ = ["Config", "HotspotFinder", "__version__"]
