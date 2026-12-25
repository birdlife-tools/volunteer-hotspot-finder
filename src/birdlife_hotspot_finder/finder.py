"""Core HotspotFinder implementation."""

from __future__ import annotations

import math
import statistics
import uuid
from datetime import UTC, date, datetime, timedelta
from typing import Any, cast

from shapely.geometry import Point
from shapely.strtree import STRtree

from . import boundaries
from .analyzers.grid import GridAnalyzer, GridCell
from .cache.interface import CacheInterface
from .cache.json_file import JsonFileCache
from .cache.sqlite import SqliteCache
from .clients.ebird import EBirdClient
from .clients.resolution import ResolutionClient
from .config import CacheType, Config
from .models.location import CoverageExtensions, Location, slugify
from .models.result import FinderMeta, FinderResult

# Days without an observation after which a hotspot counts as inactive
ACTIVE_WINDOW_DAYS = 365

# Maximum regions per summary call
MAX_SUMMARY_REGIONS = 8

# Region bounding boxes (approximate), used only when no polygon exists
REGION_BOUNDS: dict[str, tuple[float, float, float, float]] = {
    # (min_lat, max_lat, min_lng, max_lng)
    "RS": (42.2, 46.2, 18.8, 23.0),  # Serbia
    "SE": (55.3, 69.1, 10.9, 24.2),  # Sweden
    "ES": (35.9, 43.8, -9.3, 4.3),  # Spain
    "CH": (45.8, 47.8, 5.9, 10.5),  # Switzerland
    "US-NY": (40.5, 45.0, -79.8, -71.9),  # New York
    "US-CA": (32.5, 42.0, -124.4, -114.1),  # California
    "US-TX": (25.8, 36.5, -106.6, -93.5),  # Texas
}


class HotspotFinder:
    """Find coverage gaps in eBird data for volunteer survey prioritization."""

    def __init__(
        self,
        ebird: EBirdClient,
        cache: CacheInterface | None = None,
        resolution: ResolutionClient | None = None,
        grid_size_km: int = 10,
    ) -> None:
        self._ebird = ebird
        self._cache = cache
        self._resolution = resolution
        self._grid_analyzer = GridAnalyzer(grid_size_km=grid_size_km)
        self._grid_size_km = grid_size_km

    @classmethod
    def from_config(cls, config: Config) -> HotspotFinder:
        """Create finder from Config object."""
        ebird = EBirdClient(api_key=config.ebird_api_key)

        cache: CacheInterface | None = None
        if config.cache_type == CacheType.JSON:
            cache = JsonFileCache(config.cache_dir)
        elif config.cache_type == CacheType.SQLITE:
            cache = SqliteCache(config.cache_dir / "hotspot_cache.db")
        elif config.cache_type == CacheType.POSTGRES:
            if not config.postgres_url:
                raise ValueError("postgres_url required when cache_type=postgres")
            from .cache.postgres import PostgresCache

            cache = PostgresCache(config.postgres_url)

        resolution: ResolutionClient | None = None
        if config.resolution_api_url:
            resolution = ResolutionClient(
                base_url=config.resolution_api_url,
                token=config.resolution_api_token,
            )

        return cls(
            ebird=ebird,
            cache=cache,
            resolution=resolution,
            grid_size_km=config.grid_size_km,
        )

    @classmethod
    def from_env(cls) -> HotspotFinder:
        """Create finder with config from environment variables."""
        config = Config()
        return cls.from_config(config)

    def _get_cache_key(self, prefix: str, region: str) -> str:
        """Generate cache key for a region."""
        return f"{prefix}:{region}"

    async def _get_hotspots_cached(self, region: str) -> list[dict[str, Any]]:
        """Get hotspots with caching."""
        cache_key = self._get_cache_key("hotspots", region)

        if self._cache:
            cached = self._cache.get(cache_key)
            if cached is not None:
                return cast(list[dict[str, Any]], cached)

        hotspots = await self._ebird.get_hotspots_in_region(region)
        result = [
            {
                "loc_id": h.loc_id,
                "loc_name": h.loc_name,
                "country_code": h.country_code,
                "lat": h.lat,
                "lng": h.lng,
                "latest_obs_dt": h.latest_obs_dt,
                "num_species_all_time": h.num_species_all_time,
            }
            for h in hotspots
        ]

        if self._cache:
            self._cache.set(cache_key, result)

        return result

    async def _resolve_location_id(
        self, lat: float, lng: float, name: str
    ) -> tuple[str, str]:
        """Resolve location to canonical ID via Resolution API or local UUID.

        Returns:
            Tuple of (location_id, slug)
        """
        if self._resolution:
            resolved = await self._resolution.resolve_location(lat, lng, name)
            if resolved:
                return resolved.location_id, resolved.slug

        # Fallback: local UUID5 generation
        ns = uuid.NAMESPACE_DNS
        location_id = str(uuid.uuid5(ns, f"grid:{lat}:{lng}:{self._grid_size_km}"))
        slug = f"grid-{lat:.2f}n-{lng:.2f}e".replace(".", "-")
        return location_id, slug

    async def find_gaps(
        self,
        region: str | None = None,
        lat: float | None = None,
        lng: float | None = None,
        radius_km: float = 25,
        bounds: tuple[float, float, float, float] | None = None,
        limit: int = 10,
    ) -> FinderResult:
        """Find coverage gaps in a region or around coordinates.

        Args:
            region: eBird region code (e.g., 'RS', 'US-NY')
            lat, lng: Center coordinates for nearby search
            radius_km: Search radius for nearby mode (default 25km)
            bounds: Custom bounds (min_lat, max_lat, min_lng, max_lng)
            limit: Maximum results to return

        Returns:
            FinderResult with Location entities and coverage extensions
        """
        if bounds:
            return await self._find_gaps_in_bounds(bounds, limit)
        elif region:
            return await self._find_gaps_in_region(region, limit)
        elif lat is not None and lng is not None:
            return await self._find_gaps_nearby(lat, lng, radius_km, limit)
        else:
            raise ValueError("Provide region, lat/lng coordinates, or bounds")

    async def _find_gaps_in_region(self, region: str, limit: int) -> FinderResult:
        """Find gaps in a region using grid analysis."""
        hotspots_data = await self._get_hotspots_cached(region)

        if boundaries.has_polygon(region):
            bounds = boundaries.bounds(region)
        elif region in REGION_BOUNDS:
            bounds = REGION_BOUNDS[region]
        elif hotspots_data:
            # Compute bounds from hotspot locations
            lats = [h["lat"] for h in hotspots_data]
            lngs = [h["lng"] for h in hotspots_data]
            bounds = (min(lats), max(lats), min(lngs), max(lngs))
        else:
            raise ValueError(f"No hotspots found for region: {region}")

        return await self._analyze_bounds(
            bounds=bounds,
            hotspots_data=hotspots_data,
            limit=limit,
            region=region,
            clip_region=region if boundaries.has_polygon(region) else None,
        )

    async def _find_gaps_in_bounds(
        self,
        bounds: tuple[float, float, float, float],
        limit: int,
    ) -> FinderResult:
        """Find gaps in custom bounds."""
        min_lat, max_lat, min_lng, max_lng = bounds

        # Get hotspots via nearby search at center
        center_lat = (min_lat + max_lat) / 2
        center_lng = (min_lng + max_lng) / 2
        radius = max(
            (max_lat - min_lat) * 111 / 2,
            (max_lng - min_lng) * 111 / 2,
        )

        hotspots = await self._ebird.get_nearby_hotspots(
            center_lat, center_lng, dist=min(int(radius), 50)
        )
        hotspots_data = [
            {
                "loc_id": h.loc_id,
                "loc_name": h.loc_name,
                "country_code": h.country_code,
                "lat": h.lat,
                "lng": h.lng,
                "latest_obs_dt": h.latest_obs_dt,
                "num_species_all_time": h.num_species_all_time,
            }
            for h in hotspots
        ]

        return await self._analyze_bounds(
            bounds=bounds,
            hotspots_data=hotspots_data,
            limit=limit,
        )

    async def _find_gaps_nearby(
        self, lat: float, lng: float, radius_km: float, limit: int
    ) -> FinderResult:
        """Find gaps near coordinates."""
        hotspots = await self._ebird.get_nearby_hotspots(lat, lng, dist=int(radius_km))
        hotspots_data = [
            {
                "loc_id": h.loc_id,
                "loc_name": h.loc_name,
                "country_code": h.country_code,
                "lat": h.lat,
                "lng": h.lng,
                "latest_obs_dt": h.latest_obs_dt,
                "num_species_all_time": h.num_species_all_time,
            }
            for h in hotspots
        ]

        lat_offset = radius_km / 111.0
        lng_offset = radius_km / (111.0 * max(math.cos(math.radians(lat)), 0.01))
        bounds = (
            lat - lat_offset,
            lat + lat_offset,
            lng - lng_offset,
            lng + lng_offset,
        )

        return await self._analyze_bounds(
            bounds=bounds,
            hotspots_data=hotspots_data,
            limit=limit,
            lat=lat,
            lng=lng,
            radius_km=radius_km,
        )

    async def _analyze_bounds(
        self,
        bounds: tuple[float, float, float, float],
        hotspots_data: list[dict[str, Any]],
        limit: int,
        region: str | None = None,
        lat: float | None = None,
        lng: float | None = None,
        radius_km: float | None = None,
        clip_region: str | None = None,
    ) -> FinderResult:
        """Core analysis: create grid, find gaps, build result.

        If clip_region has a country polygon, only cells whose centre lies
        inside that country are analysed.
        """
        min_lat, max_lat, min_lng, max_lng = bounds

        # Convert hotspots data to objects for grid analyzer
        hotspots = [
            type(
                "Hotspot",
                (),
                {
                    "loc_id": h["loc_id"],
                    "loc_name": h["loc_name"],
                    "lat": h["lat"],
                    "lng": h["lng"],
                    "num_species_all_time": h.get("num_species_all_time"),
                    "latest_obs_dt": h.get("latest_obs_dt"),
                },
            )()
            for h in hotspots_data
        ]

        # Create grid and analyze
        cells = self._grid_analyzer.create_grid(min_lat, max_lat, min_lng, max_lng)
        if clip_region:
            cells = [c for c in cells if boundaries.contains(clip_region, c.lat, c.lng)]
        self._grid_analyzer.assign_hotspots_to_grid(cells, hotspots)
        gaps = self._grid_analyzer.identify_gaps(cells, hotspots, min_hotspots=1)

        # Calculate priorities with enhanced scoring
        for cell in gaps:
            cell.priority = self._calculate_priority(cell, hotspots_data)

        # Sort by priority (highest first) and limit
        gaps.sort(key=lambda c: c.priority, reverse=True)
        high_threshold = self._high_priority_threshold(gaps)

        # Convert to Location entities (with Resolution API if configured)
        locations: list[Location] = []
        for cell in gaps[:limit]:
            loc = await self._create_location_from_cell(cell, high_threshold)
            locations.append(loc)

        meta = FinderMeta(
            result_type="coverage-gaps",
            query_timestamp=datetime.now(UTC),
            grid_size_km=self._grid_size_km,
            region=region,
            lat=lat,
            lng=lng,
            radius_km=radius_km,
        )

        return FinderResult(data=locations, meta=meta)

    @staticmethod
    def _high_priority_threshold(gaps: list[GridCell]) -> float:
        """80th percentile of gap priorities ("high priority" within this result)."""
        if len(gaps) < 2:
            return 0.8
        return statistics.quantiles([c.priority for c in gaps], n=5)[-1]

    async def _create_location_from_cell(
        self, cell: GridCell, high_threshold: float = 0.8
    ) -> Location:
        """Create Location entity from grid cell, using Resolution API if available."""
        name = f"Grid cell {cell.lat:.2f}N {cell.lng:.2f}E"

        # Resolve via API or generate locally
        location_id, slug = await self._resolve_location_id(cell.lat, cell.lng, name)

        # Build reasoning
        reasoning = self._build_reasoning(cell, high_threshold)

        coverage = CoverageExtensions(
            gap_type="spatial",
            priority_score=round(cell.priority, 2),
            reasoning=reasoning,
            nearest_hotspot_name=(
                cell.nearest_hotspot.loc_name if cell.nearest_hotspot else None
            ),
            nearest_hotspot_distance_km=cell.nearest_hotspot_distance_km,
        )

        return Location(
            location_id=location_id,
            slug=slug,
            name=name,
            geodetic_datum="WGS84",
            decimal_latitude=cell.lat,
            decimal_longitude=cell.lng,
            coordinate_uncertainty_in_meters=self._grid_size_km * 1000 // 2,
            extensions=coverage.to_extensions_dict(),
        )

    def _calculate_priority(
        self, cell: GridCell, hotspots_data: list[dict[str, Any]]
    ) -> float:
        """Calculate a 0-1 priority score from four normalised factors.

        score = 0.4 * access + 0.3 * isolation + 0.2 * biodiversity
                + 0.1 * staleness

        - access: 1 at the nearest hotspot, falling linearly to 0 at 30 km
        - isolation: 1 / (1 + hotspots within 25 km)
        - biodiversity: mean all-time species of hotspots within 30 km / 150
        - staleness: 1 if no hotspot within 20 km was visited in the last
          ACTIVE_WINDOW_DAYS days

        Each factor is in [0, 1] and the weights sum to 1, so scores spread
        across the range instead of saturating at a cap.

        Returns:
            Priority score 0.0-1.0, higher = more urgent
        """
        dist = cell.nearest_hotspot_distance_km
        access = 0.0 if dist is None else max(0.0, 1.0 - dist / 30.0)

        distances = [
            (self._haversine(cell.lat, cell.lng, h["lat"], h["lng"]), h)
            for h in hotspots_data
        ]

        nearby_count = sum(1 for d, _ in distances if d <= 25)
        isolation = 1.0 / (1.0 + nearby_count)

        nearby_species = [
            h["num_species_all_time"]
            for d, h in distances
            if d <= 30 and h.get("num_species_all_time")
        ]
        biodiversity = (
            min(1.0, statistics.fmean(nearby_species) / 150.0)
            if nearby_species
            else 0.0
        )

        has_recent_data = any(
            _is_active(h.get("latest_obs_dt")) for d, h in distances if d <= 20
        )
        staleness = 0.0 if has_recent_data else 1.0

        score = 0.4 * access + 0.3 * isolation + 0.2 * biodiversity + 0.1 * staleness
        return round(min(max(score, 0.0), 1.0), 4)

    def _haversine(self, lat1: float, lng1: float, lat2: float, lng2: float) -> float:
        """Calculate distance in km between two points."""
        import math

        r = 6371
        lat1_r, lat2_r = math.radians(lat1), math.radians(lat2)
        dlat = math.radians(lat2 - lat1)
        dlng = math.radians(lng2 - lng1)

        a = (
            math.sin(dlat / 2) ** 2
            + math.cos(lat1_r) * math.cos(lat2_r) * math.sin(dlng / 2) ** 2
        )
        c = 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))
        return r * c

    def _build_reasoning(self, cell: GridCell, high_threshold: float = 0.8) -> str:
        """Build human-readable reasoning for gap priority."""
        reasons = ["No eBird hotspots in this grid cell"]

        if cell.nearest_hotspot_distance_km:
            dist = cell.nearest_hotspot_distance_km
            if dist <= 10:
                reasons.append(f"accessible ({dist:.1f}km to nearest hotspot)")
            elif dist > 30:
                reasons.append(f"remote area ({dist:.1f}km to nearest hotspot)")

        if cell.priority >= high_threshold:
            reasons.append("high priority for survey")

        return "; ".join(reasons)

    async def summarize_coverage(self, regions: list[str]) -> FinderResult:
        """Summarise eBird hotspot coverage for one or more countries.

        Uses a grid clipped to each country's polygon. The metrics describe
        where birders have created and recently used hotspots. They are not a
        measure of survey effort.

        Args:
            regions: eBird country codes (e.g. ['RS', 'BA']), 1-8 codes

        Returns:
            FinderResult with one Location per country and coverage.*
            extensions, resultType "coverage-summary"

        Raises:
            ValueError: empty or too many regions, or a code without a
                country polygon (subregions are not supported)
        """
        codes = list(dict.fromkeys(r.strip().upper() for r in regions if r.strip()))
        if not codes:
            raise ValueError("Provide at least one country code")
        if len(codes) > MAX_SUMMARY_REGIONS:
            raise ValueError(f"At most {MAX_SUMMARY_REGIONS} regions per request")
        unknown = [c for c in codes if not boundaries.has_polygon(c)]
        if unknown:
            raise ValueError(
                f"No country polygon for: {', '.join(unknown)}. "
                "Coverage summary supports country codes only."
            )

        locations = [await self._summarize_country(code) for code in codes]
        meta = FinderMeta(
            result_type="coverage-summary",
            query_timestamp=datetime.now(UTC),
            grid_size_km=self._grid_size_km,
            regions=codes,
        )
        return FinderResult(data=locations, meta=meta)

    async def _summarize_country(self, code: str) -> Location:
        """Compute coverage metrics for one country."""
        hotspots_data = await self._get_hotspots_cached(code)
        min_lat, max_lat, min_lng, max_lng = boundaries.bounds(code)

        grid = self._grid_analyzer
        cells = [
            c
            for c in grid.create_grid(min_lat, max_lat, min_lng, max_lng)
            if boundaries.contains(code, c.lat, c.lng)
        ]
        lat_step = grid._km_to_deg_lat(self._grid_size_km)
        lng_step = grid._km_to_deg_lng(self._grid_size_km, (min_lat + max_lat) / 2)

        def cell_key(lat: float, lng: float) -> tuple[int, int]:
            return (
                math.floor((lat - min_lat) / lat_step),
                math.floor((lng - min_lng) / lng_step),
            )

        cell_keys = {cell_key(c.lat, c.lng) for c in cells}
        covered: set[tuple[int, int]] = set()
        active_cells: set[tuple[int, int]] = set()
        active_hotspots = 0
        for h in hotspots_data:
            key = cell_key(h["lat"], h["lng"])
            is_active = _is_active(h.get("latest_obs_dt"))
            active_hotspots += is_active
            if key in cell_keys:
                covered.add(key)
                if is_active:
                    active_cells.add(key)

        empty = [c for c in cells if cell_key(c.lat, c.lng) not in covered]
        median_gap_km = self._median_gap_distance(empty, hotspots_data)

        cells_total = len(cells)
        area_km2 = cells_total * self._grid_size_km**2
        hotspot_count = len(hotspots_data)

        def pct(part: int, whole: int) -> str:
            return f"{100 * part / whole:.1f}" if whole else "0.0"

        extensions = {
            "coverage.boundary": "polygon",
            "coverage.gridSizeKm": str(self._grid_size_km),
            "coverage.cellsTotal": str(cells_total),
            "coverage.cellsWithHotspot": str(len(covered)),
            "coverage.cellsCoveredPct": pct(len(covered), cells_total),
            "coverage.cellsActivePct": pct(len(active_cells), cells_total),
            "coverage.hotspotCount": str(hotspot_count),
            "coverage.hotspotsPer1000Km2": (
                f"{1000 * hotspot_count / area_km2:.2f}" if area_km2 else "0.00"
            ),
            "coverage.activeHotspotPct": pct(active_hotspots, hotspot_count),
            "coverage.asOf": date.today().isoformat(),
        }
        if median_gap_km is not None:
            extensions["coverage.medianGapDistanceKm"] = f"{median_gap_km:.1f}"

        name = boundaries.country_name(code)
        lat, lng = boundaries.representative_point(code)
        location_id, slug = await self._resolve_country_id(code, name, lat, lng)
        return Location(
            location_id=location_id,
            slug=slug,
            name=name,
            geodetic_datum="WGS84",
            decimal_latitude=lat,
            decimal_longitude=lng,
            country=name,
            country_code=code,
            extensions=extensions,
        )

    def _median_gap_distance(
        self, empty: list[GridCell], hotspots_data: list[dict[str, Any]]
    ) -> float | None:
        """Median km from an empty cell centre to its nearest hotspot."""
        if not empty or not hotspots_data:
            return None
        points = [Point(h["lng"], h["lat"]) for h in hotspots_data]
        tree = STRtree(points)
        distances = []
        for cell in empty:
            idx = int(tree.nearest(Point(cell.lng, cell.lat)))
            nearest = points[idx]
            distances.append(self._haversine(cell.lat, cell.lng, nearest.y, nearest.x))
        return statistics.median(distances)

    async def _resolve_country_id(
        self, code: str, name: str, lat: float, lng: float
    ) -> tuple[str, str]:
        """Resolve a country to a canonical ID via Resolution API or UUID5."""
        if self._resolution:
            resolved = await self._resolution.resolve_location(lat, lng, name)
            if resolved:
                return resolved.location_id, resolved.slug
        location_id = str(uuid.uuid5(uuid.NAMESPACE_DNS, f"country:{code}"))
        return location_id, slugify(name)

    async def close(self) -> None:
        """Close resources."""
        await self._ebird.close()
        if self._resolution:
            await self._resolution.close()


def _is_active(latest_obs_dt: str | None, today: date | None = None) -> bool:
    """True if the hotspot had an observation within ACTIVE_WINDOW_DAYS."""
    if not latest_obs_dt:
        return False
    try:
        observed = date.fromisoformat(latest_obs_dt[:10])
    except ValueError:
        return False
    today = today or date.today()
    return today - observed <= timedelta(days=ACTIVE_WINDOW_DAYS)
