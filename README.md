# Volunteer Hotspot Finder

[![PyPI](https://img.shields.io/pypi/v/birdlife-hotspot-finder)](https://pypi.org/project/birdlife-hotspot-finder/)
[![License](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

Find data gaps in eBird coverage and propose survey missions to volunteers.

## Status

✅ **Released** — v0.1.1

## Problem

Birdwatchers typically visit popular, already well-surveyed locations. This creates massive "blind spots" — areas with low observation coverage despite high biodiversity potential.

## Solution

Grid-based analysis that identifies geographic cells with low eBird coverage, ranks them by priority, and outputs actionable survey recommendations.

## Installation

```bash
pip install birdlife-hotspot-finder
```

With PostgreSQL cache support:

```bash
pip install birdlife-hotspot-finder[postgres]
```

## Usage

```python
from birdlife_hotspot_finder import HotspotFinder

finder = HotspotFinder.from_env()  # Reads EBIRD_API_KEY

# Find gaps in any eBird region (country, state, county)
gaps = await finder.find_gaps(region="RS", limit=10)
gaps = await finder.find_gaps(region="US-NY", limit=10)
gaps = await finder.find_gaps(region="SE-BD", limit=10)  # Swedish county

# Find gaps near coordinates
gaps = await finder.find_gaps(lat=44.8, lng=20.4, radius_km=25, limit=10)

# Compare hotspot coverage across countries (1-8 country codes)
summary = await finder.summarize_coverage(["RS", "BA", "HR", "SI"])

# Clean up
await finder.close()
```

## Output Formats

```python
from birdlife_hotspot_finder.serializers import JsonSerializer, CsvSerializer, GeoJsonSerializer

# JSON (API response envelope)
json_output = JsonSerializer().serialize(gaps)

# CSV (spreadsheet import)
csv_output = CsvSerializer().serialize(gaps)

# GeoJSON (maps — Leaflet, QGIS)
geojson_output = GeoJsonSerializer().serialize(gaps)
```

## How It Works

- **Grid:** the region is divided into 10 km cells. For countries, the grid is
  clipped to the country border (Natural Earth 1:50m), so gaps never fall in a
  neighbouring country. Subregions (e.g. `US-NY`) use a bounding box.
- **Gap priority** (0-1): `0.4 x access + 0.3 x isolation + 0.2 x biodiversity + 0.1 x staleness`
  - access: 1 next to a hotspot, 0 at 30 km or more
  - isolation: `1 / (1 + hotspots within 25 km)`
  - biodiversity: mean all-time species of hotspots within 30 km, divided by 150
  - staleness: 1 if no hotspot within 20 km had an observation in the last 365 days
- **Coverage summary** (countries only): one Location per country with
  `coverage.cellsTotal`, `cellsWithHotspot`, `cellsCoveredPct`,
  `cellsActivePct` (cells with a hotspot visited in the last 365 days),
  `hotspotCount`, `hotspotsPer1000Km2`, `activeHotspotPct`,
  `medianGapDistanceKm`, `boundary`, `asOf`.

These numbers describe where birders have created and recently used eBird
hotspots. They do **not** measure survey effort or structured monitoring.

## API Response Convention

Follows [BirdLife API Response Convention](https://github.com/birdlife-tools/birdlife-schema):

```json
{
  "data": [
    {
      "locationID": "...",
      "name": "Grid cell 44.8N 20.4E",
      "decimalLatitude": 44.8,
      "decimalLongitude": 20.4,
      "extensions": {
        "coverage.gapType": "spatial",
        "coverage.priorityScore": "0.65",
        "coverage.nearestHotspotDistanceKm": "7.2"
      }
    }
  ],
  "meta": {
    "resultType": "coverage-gaps",
    "gridSizeKm": 10
  }
}
```

## Live API

Try it without installing: https://birdlife.tech/services/hotspots

## Community

[![Matrix](https://img.shields.io/badge/Matrix-Chat-black?logo=matrix)](https://matrix.to/#/#birdlife-tools:matrix.org)

## License

MIT — see [LICENSE](LICENSE)

Country boundaries: [Natural Earth](https://www.naturalearthdata.com/) 1:50m
Admin 0 Countries, public domain. Boundaries are de facto and generalised.
