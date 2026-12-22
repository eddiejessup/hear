from __future__ import annotations

import math
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx

from hear.geo import haversine_meters
from hear.http_client import ManagedAsyncClient
from hear.logging_utils import get_logger

# Open-Meteo forecast endpoint (no API key required)
_OPEN_METEO_URL = "https://api.open-meteo.com/v1/forecast"
# Short fail-open HTTP timeout so weather never stalls narration
_WEATHER_HTTP_TIMEOUT_SECONDS = 2.0
# Cooldown after a failed Open-Meteo request before retrying
_WEATHER_FAILURE_BACKOFF_SECONDS = 60.0
# Default cache TTL (20 minutes) for weather and timezone lookups
_WEATHER_CACHE_TTL_SECONDS = 1200.0
# Spatial reuse radius (5 km) for cached weather observations
_WEATHER_CACHE_MAX_DIST_METERS = 5000.0
# Max cached weather cells kept in memory
_WEATHER_CACHE_MAX_ENTRIES = 16

# Concise human-readable descriptions for WMO weather interpretation codes
_WMO_WEATHER_DESCRIPTIONS: dict[int, str] = {
    0: "clear",
    1: "mainly clear",
    2: "partly cloudy",
    3: "overcast",
    45: "foggy",
    48: "freezing fog",
    51: "light drizzle",
    53: "drizzle",
    55: "dense drizzle",
    56: "freezing drizzle",
    57: "heavy freezing drizzle",
    61: "light rain",
    63: "rain",
    65: "heavy rain",
    66: "freezing rain",
    67: "heavy freezing rain",
    71: "light snow",
    73: "snow",
    75: "heavy snow",
    77: "snow grains",
    80: "light rain showers",
    81: "rain showers",
    82: "heavy rain showers",
    85: "snow showers",
    86: "heavy snow showers",
    95: "thunderstorm",
    96: "thunderstorm with hail",
    99: "heavy thunderstorm with hail",
}

logger = get_logger(__name__)


@dataclass(frozen=True)
class WeatherContext:
    # Current air temperature in degrees Celsius, if available
    temperature_c: float | None = None
    # Concise human-readable weather description from WMO code, if available
    condition: str | None = None
    # Whether it is currently daylight at this location, if available
    is_day: bool | None = None
    # IANA timezone name (e.g. Europe/London) resolved for these coordinates
    timezone_name: str | None = None


@dataclass
class _WeatherCacheEntry:
    # Anchor latitude where this weather reading was fetched
    lat: float
    # Anchor longitude where this weather reading was fetched
    lon: float
    # Cached weather and timezone payload
    result: WeatherContext
    # Unix timestamp when this entry was recorded
    timestamp: float


def describe_wmo_code(code: int | None) -> str | None:
    """Map an Open-Meteo WMO weather code to a concise spoken-context phrase."""
    if code is None:
        return None
    return _WMO_WEATHER_DESCRIPTIONS.get(code)


def format_local_context_line(
    weather: WeatherContext | None,
    *,
    now: float | None = None,
) -> str:
    """Format local date/time (and optional weather) as a single compact prompt line."""
    ref_ts = now if now is not None else time.time()
    tz_label_suffix = ""
    tz: ZoneInfo | None = None
    if weather is not None and weather.timezone_name:
        try:
            tz = ZoneInfo(weather.timezone_name)
        except ZoneInfoNotFoundError:
            tz = None

    if tz is not None:
        dt = datetime.fromtimestamp(ref_ts, tz=tz)
    else:
        dt = datetime.fromtimestamp(ref_ts, tz=UTC)
        tz_label_suffix = " UTC"

    # Example: "Tue 22 Dec, 10:25"
    day_num = dt.day
    time_str = f"{dt.strftime('%a')} {day_num} {dt.strftime('%b, %H:%M')}{tz_label_suffix}"

    weather_parts: list[str] = []
    if weather is not None:
        if weather.temperature_c is not None and math.isfinite(weather.temperature_c):
            weather_parts.append(f"{round(weather.temperature_c)}°C")
        if weather.condition:
            weather_parts.append(weather.condition)

    if weather_parts:
        return f"Context: {time_str} | {', '.join(weather_parts)}"
    return f"Context: {time_str}"


class WeatherService:
    """Fail-open Open-Meteo client with spatial + TTL caching for local time and weather."""

    def __init__(
        self,
        *,
        http_client: httpx.AsyncClient | None = None,
        cache_ttl_seconds: float = _WEATHER_CACHE_TTL_SECONDS,
        cache_max_dist_m: float = _WEATHER_CACHE_MAX_DIST_METERS,
        timeout_seconds: float = _WEATHER_HTTP_TIMEOUT_SECONDS,
    ) -> None:
        """Initialize the weather service with optional injected HTTP client and cache bounds."""
        self._http = ManagedAsyncClient(http_client=http_client, timeout=timeout_seconds)
        self._cache_ttl_seconds = cache_ttl_seconds
        self._cache_max_dist_m = cache_max_dist_m
        self._timeout_seconds = timeout_seconds
        self._entries: list[_WeatherCacheEntry] = []
        self._backoff_until: float = 0.0

    async def close(self) -> None:
        await self._http.close()

    def _find_cached(self, lat: float, lon: float, *, now: float) -> WeatherContext | None:
        self._entries = [
            entry for entry in self._entries if (now - entry.timestamp) < self._cache_ttl_seconds
        ]
        for idx in range(len(self._entries) - 1, -1, -1):
            entry = self._entries[idx]
            if haversine_meters(lat, lon, entry.lat, entry.lon) <= self._cache_max_dist_m:
                if idx != len(self._entries) - 1:
                    self._entries.pop(idx)
                    self._entries.append(entry)
                return entry.result
        return None

    def _store_cached(self, lat: float, lon: float, result: WeatherContext, *, now: float) -> None:
        self._entries.append(_WeatherCacheEntry(lat=lat, lon=lon, result=result, timestamp=now))
        if len(self._entries) > _WEATHER_CACHE_MAX_ENTRIES:
            self._entries.pop(0)

    async def get_weather(
        self,
        lat: float,
        lon: float,
        *,
        now: float | None = None,
    ) -> WeatherContext | None:
        """Fetch current weather and local IANA timezone for `(lat, lon)`, failing open to None."""
        ref_ts = now if now is not None else time.time()
        cached = self._find_cached(lat, lon, now=ref_ts)
        if cached is not None:
            return cached

        if ref_ts < self._backoff_until:
            return None

        client = self._http.get()
        try:
            resp = await client.get(
                _OPEN_METEO_URL,
                params={
                    "latitude": f"{lat:.4f}",
                    "longitude": f"{lon:.4f}",
                    "current": "temperature_2m,weather_code,is_day",
                    "timezone": "auto",
                },
                timeout=self._timeout_seconds,
            )
            if resp.status_code != 200:
                logger.debug("weather_fetch_non_200", status_code=resp.status_code)
                self._backoff_until = ref_ts + _WEATHER_FAILURE_BACKOFF_SECONDS
                return None

            payload = resp.json()
            if not isinstance(payload, dict):
                self._backoff_until = ref_ts + _WEATHER_FAILURE_BACKOFF_SECONDS
                return None

            current = payload.get("current")
            current_dict = current if isinstance(current, dict) else {}

            raw_temp = current_dict.get("temperature_2m")
            temp_c = (
                float(raw_temp)
                if isinstance(raw_temp, (int, float)) and not isinstance(raw_temp, bool)
                else None
            )

            raw_code = current_dict.get("weather_code")
            wmo_code = (
                int(raw_code)
                if isinstance(raw_code, (int, float)) and not isinstance(raw_code, bool)
                else None
            )

            raw_is_day = current_dict.get("is_day")
            is_day = bool(raw_is_day) if isinstance(raw_is_day, (int, bool)) else None

            raw_tz = payload.get("timezone")
            tz_name = str(raw_tz).strip() if isinstance(raw_tz, str) and raw_tz.strip() else None

            result = WeatherContext(
                temperature_c=temp_c,
                condition=describe_wmo_code(wmo_code),
                is_day=is_day,
                timezone_name=tz_name,
            )
            self._store_cached(lat, lon, result, now=ref_ts)
            return result
        except (httpx.HTTPError, ValueError) as exc:
            logger.debug(
                "weather_fetch_failed",
                error=str(exc),
                error_type=type(exc).__name__,
            )
            self._backoff_until = ref_ts + _WEATHER_FAILURE_BACKOFF_SECONDS
            return None
