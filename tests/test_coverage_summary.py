"""Tests for country clipping, priority spread and coverage summary (v0.2.0)."""

import json
import math
import re
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import pytest
from jsonschema import Draft202012Validator

from birdlife_hotspot_finder import boundaries
from birdlife_hotspot_finder.clients.ebird import Hotspot
from birdlife_hotspot_finder.finder import HotspotFinder, _is_active
from birdlife_hotspot_finder.schema_validator import (
    validate_location_avro,
    validate_result_avro,
)
from birdlife_hotspot_finder.serializers import CsvSerializer, GeoJsonSerializer

SCHEMA_FILE = (
    Path(__file__).parent.parent
    / "schemas"
    / "birdlife-schema"
    / "json-schema"
    / "location.json"
)
EXTENSION_KEY = re.compile(r"^[a-z][a-z0-9_]*\.[a-zA-Z][a-zA-Z0-9_]*$")

RECENT = (date.today() - timedelta(days=10)).isoformat() + " 08:00"
STALE = "2019-05-01 07:30"


def _hotspot(loc_id: str, lat: float, lng: float, obs: str | None) -> Hotspot:
    return Hotspot(
        loc_id=loc_id,
        loc_name=loc_id,
        country_code="XX",
        subnational1_code=None,
        lat=lat,
        lng=lng,
        latest_obs_dt=obs,
        num_species_all_time=80,
    )


class FakeEBird:
    """Minimal async eBird client double."""

    def __init__(self, by_region: dict[str, list[Hotspot]]) -> None:
        self.by_region = by_region

    async def get_hotspots_in_region(self, region_code: str) -> list[Hotspot]:
        return self.by_region.get(region_code, [])

    async def get_nearby_hotspots(
        self, lat: float, lng: float, dist: int = 25
    ) -> list[Hotspot]:
        return []

    async def close(self) -> None:
        return None


BA_HOTSPOTS = [
    _hotspot("sarajevo", 43.856, 18.413, RECENT),
    _hotspot("mostar", 43.343, 17.808, STALE),
    _hotspot("bijeljina", 44.757, 19.216, RECENT),
    _hotspot("banja-luka", 44.772, 17.191, RECENT),
]

ME_HOTSPOTS = [
    _hotspot("podgorica", 42.441, 19.263, RECENT),
    _hotspot("skadar", 42.270, 19.150, STALE),
]


def _finder(by_region: dict[str, list[Hotspot]]) -> HotspotFinder:
    return HotspotFinder(ebird=FakeEBird(by_region), grid_size_km=10)  # type: ignore[arg-type]


class TestBoundaries:
    def test_known_border_point_is_serbia_not_bosnia(self) -> None:
        # Returned as a "BA" gap by v0.1.1; it lies east of the Drina.
        assert not boundaries.contains("BA", 44.7316, 19.3106)
        assert boundaries.contains("RS", 44.7316, 19.3106)

    def test_capitals_inside(self) -> None:
        assert boundaries.contains("BA", 43.856, 18.413)
        assert boundaries.contains("RS", 44.817, 20.457)
        assert boundaries.contains("MK", 41.997, 21.428)

    def test_balkan_codes_available(self) -> None:
        for code in ["RS", "BA", "ME", "MK", "AL", "XK", "HR", "SI", "BG", "RO"]:
            assert boundaries.has_polygon(code), code

    def test_subregion_has_no_polygon(self) -> None:
        assert not boundaries.has_polygon("US-NY")

    def test_representative_point_inside(self) -> None:
        lat, lng = boundaries.representative_point("XK")
        assert boundaries.contains("XK", lat, lng)


class TestRegionGapsClipped:
    async def test_all_gaps_inside_country(self) -> None:
        result = await _finder({"BA": BA_HOTSPOTS}).find_gaps(region="BA", limit=100)
        assert result.data
        for loc in result.data:
            assert loc.decimal_latitude is not None
            assert loc.decimal_longitude is not None
            assert boundaries.contains(
                "BA", loc.decimal_latitude, loc.decimal_longitude
            ), loc.name

    async def test_priorities_are_spread(self) -> None:
        result = await _finder({"BA": BA_HOTSPOTS}).find_gaps(region="BA", limit=100)
        scores = {loc.extensions["coverage.priorityScore"] for loc in result.data}
        assert len(scores) > 10

    async def test_no_fake_checklist_count(self) -> None:
        result = await _finder({"BA": BA_HOTSPOTS}).find_gaps(region="BA", limit=5)
        for loc in result.data:
            assert "coverage.checklistCount" not in loc.extensions


class TestNearbyBounds:
    async def test_longitude_span_uses_cosine(self) -> None:
        lat, radius = 44.0, 25.0
        result = await _finder({}).find_gaps(
            lat=lat, lng=20.0, radius_km=radius, limit=1000
        )
        lngs = [loc.decimal_longitude for loc in result.data]
        assert all(v is not None for v in lngs)
        span = max(lngs) - min(lngs)  # type: ignore[type-var,operator]
        expected = 2 * radius / (111.0 * math.cos(math.radians(lat)))
        # Cell centres sit half a cell inside the edges
        assert expected * 0.8 < span <= expected


class TestIsActive:
    def test_recent_and_stale(self) -> None:
        today = date(2026, 12, 25)
        assert _is_active("2026-06-01 08:00", today)
        assert not _is_active("2025-12-01 08:00", today)
        assert not _is_active(None, today)
        assert not _is_active("garbage", today)


class TestCoverageSummary:
    async def test_metrics(self) -> None:
        result = await _finder({"ME": ME_HOTSPOTS}).summarize_coverage(["me"])
        assert result.meta.result_type == "coverage-summary"
        assert result.meta.regions == ["ME"]
        (loc,) = result.data
        ext = loc.extensions
        assert loc.country_code == "ME"
        assert loc.name == "Montenegro"
        # Montenegro is about 13,800 km2, so roughly 140 cells of 100 km2
        assert 110 <= int(ext["coverage.cellsTotal"]) <= 170
        assert ext["coverage.hotspotCount"] == "2"
        assert ext["coverage.activeHotspotPct"] == "50.0"
        assert 1 <= int(ext["coverage.cellsWithHotspot"]) <= 2
        assert float(ext["coverage.cellsActivePct"]) <= float(
            ext["coverage.cellsCoveredPct"]
        )
        assert float(ext["coverage.medianGapDistanceKm"]) > 0
        assert ext["coverage.boundary"] == "polygon"

    async def test_extension_keys_and_values(self) -> None:
        result = await _finder({"ME": ME_HOTSPOTS}).summarize_coverage(["ME"])
        for key, value in result.data[0].extensions.items():
            assert EXTENSION_KEY.match(key), key
            assert isinstance(value, str)

    async def test_json_schema_and_avro(self) -> None:
        if not SCHEMA_FILE.exists():
            pytest.skip("birdlife-schema submodule not initialized")
        validator = Draft202012Validator(json.loads(SCHEMA_FILE.read_text()))
        result = await _finder({"ME": ME_HOTSPOTS}).summarize_coverage(["ME"])
        loc = result.data[0]
        errors = list(validator.iter_errors(loc.to_schema_dict()))
        assert errors == []
        assert validate_location_avro(loc) == []
        assert validate_result_avro(result) == []

    async def test_no_hotspots(self) -> None:
        result = await _finder({}).summarize_coverage(["ME"])
        ext = result.data[0].extensions
        assert ext["coverage.cellsCoveredPct"] == "0.0"
        assert ext["coverage.activeHotspotPct"] == "0.0"
        assert "coverage.medianGapDistanceKm" not in ext

    async def test_serializers(self) -> None:
        result = await _finder({"ME": ME_HOTSPOTS}).summarize_coverage(["ME"])
        csv_lines = CsvSerializer().serialize(result).strip().splitlines()
        assert csv_lines[0].startswith("countryCode,name,cellsTotal")
        assert csv_lines[1].startswith("ME,Montenegro,")
        geo: dict[str, Any] = json.loads(GeoJsonSerializer().serialize(result))
        props = geo["features"][0]["properties"]
        assert props["countryCode"] == "ME"
        assert isinstance(props["cellsTotal"], float)

    @pytest.mark.parametrize(
        "regions, message",
        [
            ([], "at least one"),
            (["US-NY"], "No country polygon"),
            ([f"R{i}" for i in range(9)], "At most 8"),
        ],
    )
    async def test_invalid_regions(self, regions: list[str], message: str) -> None:
        with pytest.raises(ValueError, match=message):
            await _finder({}).summarize_coverage(regions)
