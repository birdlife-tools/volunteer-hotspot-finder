"""Country boundaries for clipping coverage grids.

Uses Natural Earth 1:50m Admin 0 Countries (public domain), bundled as a
trimmed, gzipped GeoJSON. Countries are keyed by ISO 3166-1 alpha-2 code,
which matches eBird country region codes (including XK for Kosovo).
"""

from __future__ import annotations

import gzip
import json
from functools import lru_cache
from importlib import resources

from shapely import prepare
from shapely.geometry import Point, shape
from shapely.geometry.base import BaseGeometry
from shapely.ops import unary_union

_DATA_FILE = "ne_50m_admin0.geojson.gz"


@lru_cache(maxsize=1)
def _load() -> dict[str, tuple[str, BaseGeometry]]:
    """Load bundled boundaries as {code: (name, geometry)}."""
    raw = resources.files("birdlife_hotspot_finder.data").joinpath(_DATA_FILE)
    with gzip.open(str(raw), "rt", encoding="utf-8") as fh:
        collection = json.load(fh)

    parts: dict[str, list[BaseGeometry]] = {}
    names: dict[str, str] = {}
    for feature in collection["features"]:
        code = feature["properties"]["code"]
        names.setdefault(code, feature["properties"]["name"])
        parts.setdefault(code, []).append(shape(feature["geometry"]))

    result: dict[str, tuple[str, BaseGeometry]] = {}
    for code, geoms in parts.items():
        geom = geoms[0] if len(geoms) == 1 else unary_union(geoms)
        prepare(geom)
        result[code] = (names[code], geom)
    return result


def has_polygon(region_code: str) -> bool:
    """True if a country polygon exists for this eBird region code."""
    return region_code.upper() in _load()


def country_name(region_code: str) -> str:
    """English country name for a region code."""
    return _load()[region_code.upper()][0]


def contains(region_code: str, lat: float, lng: float) -> bool:
    """True if the point lies inside the country polygon."""
    geom = _load()[region_code.upper()][1]
    return bool(geom.contains(Point(lng, lat)))


def bounds(region_code: str) -> tuple[float, float, float, float]:
    """Polygon bounds as (min_lat, max_lat, min_lng, max_lng)."""
    min_lng, min_lat, max_lng, max_lat = _load()[region_code.upper()][1].bounds
    return (min_lat, max_lat, min_lng, max_lng)


def representative_point(region_code: str) -> tuple[float, float]:
    """A point guaranteed inside the country, as (lat, lng)."""
    point = _load()[region_code.upper()][1].representative_point()
    return (round(point.y, 4), round(point.x, 4))
