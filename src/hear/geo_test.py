from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import httpx
import pytest

from hear.geo import (
    GeoCache,
    GeoSearchUnavailableError,
    GeoService,
    angular_diff_degrees,
    bearing_between,
    compass_bearing_label,
    haversine_meters,
    project_point,
)
from hear.testing import make_geo


def test_haversine_meters() -> None:
    assert haversine_meters(51.5, -0.1, 51.5, -0.1) == pytest.approx(0.0)
    dist = haversine_meters(51.5142, -0.0885, 51.5152, -0.0885)
    assert 100.0 < dist < 125.0


def test_compass_bearing() -> None:
    assert compass_bearing_label(None) is None
    assert compass_bearing_label(-5.0) is None
    assert compass_bearing_label(365.0) is None
    assert compass_bearing_label(0.0) == "N (0°)"
    assert compass_bearing_label(359.8) == "N (0°)"
    assert compass_bearing_label(90.0) == "E (90°)"
    assert compass_bearing_label(225.0) == "SW (225°)"


def test_project_point_and_bearing_helpers() -> None:
    lat0, lon0 = 51.5142, -0.0885
    assert project_point(lat0, lon0, 90.0, 0.0) == (lat0, lon0)

    lat_n, lon_n = project_point(lat0, lon0, 0.0, 30.0)
    assert haversine_meters(lat0, lon0, lat_n, lon_n) == pytest.approx(30.0, abs=0.5)
    assert bearing_between(lat0, lon0, lat_n, lon_n) == pytest.approx(0.0, abs=0.5)

    lat_se, lon_se = project_point(lat0, lon0, 140.0, 25.0)
    assert haversine_meters(lat0, lon0, lat_se, lon_se) == pytest.approx(25.0, abs=0.5)
    assert bearing_between(lat0, lon0, lat_se, lon_se) == pytest.approx(140.0, abs=0.5)

    assert angular_diff_degrees(350.0, 10.0) == pytest.approx(20.0)
    assert angular_diff_degrees(10.0, 350.0) == pytest.approx(20.0)
    assert angular_diff_degrees(90.0, 270.0) == pytest.approx(180.0)


def test_geo_cache_anchor_lru_and_ttl() -> None:
    cache = GeoCache(max_entries=2, ttl_seconds=60.0)
    base_ctx = make_geo()
    cache.set(51.5142, -0.0885, base_ctx)

    # Within 25m -> cache hit
    entry = cache.find_close_entry(51.51425, -0.0885)
    assert entry is not None
    assert entry.result.short_label == "Cornhill, City of London"

    # Updating within 25m preserves original geocoded anchor coordinates
    updated_ctx = base_ctx.model_copy(update={"short_label": "1 Cornhill, City of London"})
    cache.set(51.51425, -0.0885, updated_ctx)
    entry = cache.find_close_entry(51.5142, -0.0885)
    assert entry is not None
    assert entry.lat == pytest.approx(51.5142)
    assert entry.result.short_label == "1 Cornhill, City of London"

    # Add a second entry far away, then touch the first entry so it becomes MRU
    other_ctx = base_ctx.model_copy(update={"lat": 51.5200, "short_label": "Moorgate"})
    cache.set(51.5200, -0.0885, other_ctx)
    assert cache.find_close_entry(51.5142, -0.0885) is not None

    # Adding a third entry evicts the LRU (51.5200) and keeps the MRU (51.5142)
    third_ctx = base_ctx.model_copy(update={"lat": 51.5300, "short_label": "Angel"})
    cache.set(51.5300, -0.0885, third_ctx)
    assert cache.find_close_entry(51.5142, -0.0885) is not None
    assert cache.find_close_entry(51.5200, -0.0885) is None


def test_reverse_geocode_caches_nominatim_result() -> None:
    mock_client = AsyncMock(spec=httpx.AsyncClient)
    mock_client.get.return_value = httpx.Response(
        200,
        json={
            "display_name": "3 ter, Rue des Rosiers, Quartier Saint-Gervais, Paris",
            "address": {
                "house_number": "3 ter",
                "road": "Rue des Rosiers",
                "quarter": "Quartier Saint-Gervais",
                "city": "Paris",
            },
        },
    )
    geo = GeoService(http_client=mock_client)

    ctx1 = asyncio.run(geo.reverse_geocode(48.8566, 2.3604))
    assert ctx1.short_label == "3 ter Rue des Rosiers, Quartier Saint-Gervais, Paris"
    assert mock_client.get.call_count == 1

    # Nearby coordinate within 25m reuses cached result without another HTTP call
    ctx2 = asyncio.run(geo.reverse_geocode(48.85665, 2.3604))
    assert ctx2.short_label == ctx1.short_label
    assert mock_client.get.call_count == 1


def test_nominatim_failure_backoff() -> None:
    mock_client = AsyncMock(spec=httpx.AsyncClient)
    mock_client.get.side_effect = httpx.ConnectError("Connection refused")
    geo = GeoService(http_client=mock_client)

    res1 = asyncio.run(geo.fetch_nominatim(51.5142, -0.0885))
    assert not res1[5]
    assert mock_client.get.call_count == 1

    # Immediate second call during 15s backoff window skips HTTP call
    res2 = asyncio.run(geo.fetch_nominatim(51.5142, -0.0885))
    assert not res2[5]
    assert mock_client.get.call_count == 1


def test_search_places_parses_nominatim_results_and_handles_errors() -> None:
    mock_client = AsyncMock(spec=httpx.AsyncClient)
    mock_client.get.return_value = httpx.Response(
        200,
        json=[
            {
                "lat": "51.5141234",
                "lon": "-0.1072345",
                "name": "Fleet Street",
                "display_name": "Fleet Street, Temple, City of London, Greater London, UK",
            },
            {
                "lat": "not-a-number",
                "lon": "0.0",
                "display_name": "Bad row",
            },
            {
                "lat": "95.0",
                "lon": "0.0",
                "display_name": "Out of bounds",
            },
        ],
    )
    geo = GeoService(http_client=mock_client)

    assert asyncio.run(geo.search_places("   ")) == []
    assert mock_client.get.call_count == 0

    results = asyncio.run(geo.search_places("Fleet Street, London", limit=5))
    assert len(results) == 1
    assert results[0].lat == 51.514123
    assert results[0].lon == -0.107234
    assert results[0].label == "Fleet Street"
    assert results[0].detail == "Temple, City of London, Greater London, UK"
    assert mock_client.get.call_count == 1

    # Repeated identical search uses TTL cache without another HTTP call
    cached_results = asyncio.run(geo.search_places("  fleet street, london ", limit=5))
    assert cached_results == results
    assert mock_client.get.call_count == 1

    # Error raises GeoSearchUnavailableError and enters backoff
    mock_client.get.side_effect = httpx.ConnectError("Connection refused")
    with pytest.raises(GeoSearchUnavailableError):
        asyncio.run(geo.search_places("Soho"))
    calls_after_err = mock_client.get.call_count
    with pytest.raises(GeoSearchUnavailableError):
        asyncio.run(geo.search_places("Soho"))
    assert mock_client.get.call_count == calls_after_err

    # Non-list 200 payload is treated as an upstream error
    geo2 = GeoService(http_client=mock_client)
    mock_client.get.side_effect = None
    mock_client.get.return_value = httpx.Response(200, json={"error": "rate limited"})
    with pytest.raises(GeoSearchUnavailableError):
        asyncio.run(geo2.search_places("Camden"))
