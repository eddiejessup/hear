from __future__ import annotations

import math
import time
from dataclasses import dataclass

import httpx

from hear.http_client import ManagedAsyncClient
from hear.logging_utils import EventLogger, get_logger
from hear.models.events import BackendEventType, EventLevel
from hear.models.geo import GeoContext, PlaceSearchResult

_USER_AGENT = "HearWalkingCompanion/0.1 (personal-history-agent)"
_NOMINATIM_FAILURE_BACKOFF_SECONDS = 15.0
_SEARCH_CACHE_TTL_SECONDS = 300.0
_SEARCH_CACHE_MAX_ENTRIES = 32
logger = get_logger(__name__)


class GeoSearchUnavailableError(RuntimeError):
    """Raised when upstream Nominatim place search fails or is in backoff."""


def haversine_meters(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Calculate distance in meters between two (lat, lon) points."""
    r = 6371000.0
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2.0) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2.0) ** 2
    return 2.0 * r * math.atan2(math.sqrt(a), math.sqrt(1.0 - a))


def compass_bearing_label(heading: float | None) -> str | None:
    if heading is None or math.isnan(heading) or heading < 0 or heading > 360:
        return None
    dirs = ["N", "NE", "E", "SE", "S", "SW", "W", "NW"]
    idx = round(heading / 45.0) % 8
    deg = round(heading) % 360
    return f"{dirs[idx]} ({deg}°)"


def bearing_between(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Return initial compass bearing in degrees [0, 360) from point 1 to point 2."""
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    dlambda = math.radians(lon2 - lon1)
    y = math.sin(dlambda) * math.cos(phi2)
    x = math.cos(phi1) * math.sin(phi2) - math.sin(phi1) * math.cos(phi2) * math.cos(dlambda)
    return (math.degrees(math.atan2(y, x)) + 360.0) % 360.0


def angular_diff_degrees(a: float, b: float) -> float:
    """Return shortest angular difference in degrees [0, 180] between two bearings."""
    diff = abs((a - b + 180.0) % 360.0 - 180.0)
    return diff


def project_point(
    lat: float, lon: float, bearing_deg: float, distance_m: float
) -> tuple[float, float]:
    """Project (lat, lon) forward by `distance_m` along `bearing_deg` on a spherical Earth."""
    if distance_m <= 0.0:
        return lat, lon
    r = 6371000.0
    ang = distance_m / r
    brng = math.radians(bearing_deg)
    phi1 = math.radians(lat)
    lam1 = math.radians(lon)
    sin_phi2 = math.sin(phi1) * math.cos(ang) + math.cos(phi1) * math.sin(ang) * math.cos(brng)
    phi2 = math.asin(max(-1.0, min(1.0, sin_phi2)))
    lam2 = lam1 + math.atan2(
        math.sin(brng) * math.sin(ang) * math.cos(phi1),
        math.cos(ang) - math.sin(phi1) * math.sin(phi2),
    )
    lon2 = ((math.degrees(lam2) + 540.0) % 360.0) - 180.0
    return math.degrees(phi2), lon2


@dataclass
class _CacheEntry:
    lat: float
    lon: float
    result: GeoContext
    timestamp: float


class GeoCache:
    def __init__(self, max_entries: int = 16, ttl_seconds: float = 300.0) -> None:
        self.max_entries = max_entries
        self.ttl_seconds = ttl_seconds
        self._entries: list[_CacheEntry] = []

    def _prune(self, now: float) -> None:
        self._entries = [e for e in self._entries if (now - e.timestamp) < self.ttl_seconds]

    def find_close_entry(
        self,
        lat: float,
        lon: float,
        max_dist_m: float = 25.0,
        *,
        now: float | None = None,
    ) -> _CacheEntry | None:
        ts = now if now is not None else time.time()
        self._prune(ts)
        for idx in range(len(self._entries) - 1, -1, -1):
            entry = self._entries[idx]
            if haversine_meters(lat, lon, entry.lat, entry.lon) <= max_dist_m:
                if idx != len(self._entries) - 1:
                    self._entries.pop(idx)
                    self._entries.append(entry)
                return entry
        return None

    def set(
        self,
        lat: float,
        lon: float,
        result: GeoContext,
        max_dist_m: float = 25.0,
    ) -> GeoContext:
        now = time.time()
        existing = self.find_close_entry(lat, lon, max_dist_m=max_dist_m, now=now)
        if existing is not None:
            # Keep existing.lat and existing.lon anchored at the originally geocoded point
            existing.result = result
            existing.timestamp = now
            return result

        self._entries.append(
            _CacheEntry(
                lat=lat,
                lon=lon,
                result=result,
                timestamp=now,
            )
        )
        if len(self._entries) > self.max_entries:
            self._entries.pop(0)
        return result


class GeoService:
    """Stateful reverse-geocoding service with cache, backoff, and HTTP pool."""

    def __init__(
        self,
        *,
        cache: GeoCache | None = None,
        event_logger: EventLogger | None = None,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.cache = cache if cache is not None else GeoCache()
        self._events = event_logger if event_logger is not None else EventLogger(store=None)
        self._http = ManagedAsyncClient(
            http_client=http_client,
            timeout=6.0,
            headers={"User-Agent": _USER_AGENT},
        )
        self._nominatim_backoff_until: float = 0.0
        self._search_cache: dict[tuple[str, int], tuple[float, list[PlaceSearchResult]]] = {}

    def _get_client(self) -> httpx.AsyncClient:
        return self._http.get()

    async def close(self) -> None:
        await self._http.close()

    async def fetch_nominatim(self, lat: float, lon: float) -> tuple[str, str, str, str, str, bool]:
        short_label = f"{lat:.5f}, {lon:.5f}"
        full_address = short_label
        road = ""
        neighborhood = ""
        city = ""
        ok = False

        if time.time() < self._nominatim_backoff_until:
            logger.debug("geo_nominatim_backoff_skipped")
            return short_label, full_address, road, neighborhood, city, False

        client = self._get_client()
        t0 = time.monotonic()
        try:
            resp = await client.get(
                "https://nominatim.openstreetmap.org/reverse",
                params={
                    "format": "jsonv2",
                    "lat": f"{lat:.6f}",
                    "lon": f"{lon:.6f}",
                    "zoom": "18",
                    "addressdetails": "1",
                },
                timeout=6.0,
            )
            latency_ms = int((time.monotonic() - t0) * 1000)
            if resp.status_code == 200:
                data = resp.json()
                ok = True
                full_address = str(data.get("display_name") or full_address)
                addr = data.get("address") or {}
                road = str(
                    addr.get("road")
                    or addr.get("pedestrian")
                    or addr.get("footway")
                    or addr.get("path")
                    or addr.get("square")
                    or data.get("name")
                    or ""
                )
                house_number = str(addr.get("house_number") or "")
                neighborhood = str(
                    addr.get("neighbourhood")
                    or addr.get("quarter")
                    or addr.get("suburb")
                    or addr.get("borough")
                    or addr.get("city_district")
                    or ""
                )
                city = str(
                    addr.get("city")
                    or addr.get("town")
                    or addr.get("village")
                    or addr.get("municipality")
                    or addr.get("county")
                    or ""
                )
                parts: list[str] = []
                if road:
                    parts.append(f"{house_number} {road}".strip())
                if neighborhood and neighborhood != road:
                    parts.append(neighborhood)
                if city and city != neighborhood:
                    parts.append(city)
                if parts:
                    short_label = ", ".join(parts)
                await self._events.log_async(
                    BackendEventType.GEO_NOMINATIM_OK,
                    level=EventLevel.DEBUG,
                    persist=False,
                    latency_ms=latency_ms,
                    short_label=short_label,
                )
            else:
                await self._events.log_async(
                    BackendEventType.GEO_NOMINATIM_ERROR,
                    level=EventLevel.WARN,
                    status_code=resp.status_code,
                    latency_ms=latency_ms,
                    lat=round(lat, 5),
                    lon=round(lon, 5),
                )
        except (httpx.HTTPError, ValueError) as exc:
            latency_ms = int((time.monotonic() - t0) * 1000)
            await self._events.log_async(
                BackendEventType.GEO_NOMINATIM_ERROR,
                level=EventLevel.WARN,
                error=str(exc),
                error_type=type(exc).__name__,
                latency_ms=latency_ms,
                lat=round(lat, 5),
                lon=round(lon, 5),
            )

        if not ok:
            self._nominatim_backoff_until = time.time() + _NOMINATIM_FAILURE_BACKOFF_SECONDS

        return short_label, full_address, road, neighborhood, city, ok

    async def reverse_geocode(self, lat: float, lon: float) -> GeoContext:
        """Resolve (lat, lon) into street and neighborhood names via Nominatim."""
        entry = self.cache.find_close_entry(lat, lon)
        if entry is not None:
            return entry.result

        short_label, full_address, road, neighborhood, city, nom_ok = await self.fetch_nominatim(
            lat, lon
        )
        result = GeoContext(
            lat=lat,
            lon=lon,
            short_label=short_label,
            full_address=full_address,
            road=road,
            neighborhood=neighborhood,
            city=city,
        )
        if nom_ok:
            return self.cache.set(lat, lon, result)
        return result

    async def search_places(self, query: str, *, limit: int = 5) -> list[PlaceSearchResult]:
        """Forward-geocode a place name, street, or postcode via Nominatim."""
        cleaned = query.strip()
        if not cleaned:
            return []

        capped_limit = max(1, min(limit, 8))
        now = time.time()
        cache_key = (cleaned.lower(), capped_limit)
        cached = self._search_cache.get(cache_key)
        if cached is not None:
            cached_ts, cached_results = cached
            if (now - cached_ts) < _SEARCH_CACHE_TTL_SECONDS:
                return list(cached_results)
            self._search_cache.pop(cache_key, None)

        if now < self._nominatim_backoff_until:
            logger.debug("geo_nominatim_search_backoff_skipped")
            raise GeoSearchUnavailableError(
                "Place search is temporarily unavailable; please retry in a moment."
            )

        client = self._get_client()
        t0 = time.monotonic()
        ok = False
        results: list[PlaceSearchResult] = []
        try:
            resp = await client.get(
                "https://nominatim.openstreetmap.org/search",
                params={
                    "format": "jsonv2",
                    "q": cleaned,
                    "limit": str(capped_limit),
                },
                timeout=6.0,
            )
            latency_ms = int((time.monotonic() - t0) * 1000)
            if resp.status_code == 200:
                raw_items = resp.json()
                if isinstance(raw_items, list):
                    ok = True
                    for item in raw_items:
                        if not isinstance(item, dict):
                            continue
                        try:
                            lat = float(item["lat"])
                            lon = float(item["lon"])
                        except KeyError, TypeError, ValueError:
                            continue
                        if not (
                            math.isfinite(lat)
                            and math.isfinite(lon)
                            and -90.0 <= lat <= 90.0
                            and -180.0 <= lon <= 180.0
                        ):
                            continue
                        display_name = str(item.get("display_name") or "").strip()
                        raw_name = str(item.get("name") or "").strip()
                        parts = [p.strip() for p in display_name.split(",") if p.strip()]
                        label = raw_name or (parts[0] if parts else f"{lat:.5f}, {lon:.5f}")
                        if parts and parts[0].lower() == label.lower():
                            detail = ", ".join(parts[1:])
                        else:
                            detail = display_name
                        results.append(
                            PlaceSearchResult(
                                lat=round(lat, 6),
                                lon=round(lon, 6),
                                label=label,
                                detail=detail,
                            )
                        )
                    await self._events.log_async(
                        BackendEventType.GEO_NOMINATIM_OK,
                        level=EventLevel.DEBUG,
                        persist=False,
                        latency_ms=latency_ms,
                        query=cleaned[:120],
                        result_count=len(results),
                    )
                else:
                    await self._events.log_async(
                        BackendEventType.GEO_NOMINATIM_ERROR,
                        level=EventLevel.WARN,
                        error="unexpected_payload",
                        latency_ms=latency_ms,
                        query=cleaned[:120],
                    )
            else:
                await self._events.log_async(
                    BackendEventType.GEO_NOMINATIM_ERROR,
                    level=EventLevel.WARN,
                    status_code=resp.status_code,
                    latency_ms=latency_ms,
                    query=cleaned[:120],
                )
        except (httpx.HTTPError, ValueError) as exc:
            latency_ms = int((time.monotonic() - t0) * 1000)
            await self._events.log_async(
                BackendEventType.GEO_NOMINATIM_ERROR,
                level=EventLevel.WARN,
                error=str(exc),
                error_type=type(exc).__name__,
                latency_ms=latency_ms,
                query=cleaned[:120],
            )

        if not ok:
            self._nominatim_backoff_until = time.time() + _NOMINATIM_FAILURE_BACKOFF_SECONDS
            raise GeoSearchUnavailableError(
                "Place search is temporarily unavailable; please retry in a moment."
            )

        self._search_cache[cache_key] = (time.time(), list(results))
        if len(self._search_cache) > _SEARCH_CACHE_MAX_ENTRIES:
            oldest_key = min(self._search_cache, key=lambda k: self._search_cache[k][0])
            self._search_cache.pop(oldest_key, None)
        return results
