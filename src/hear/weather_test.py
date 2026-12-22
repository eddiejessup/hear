from __future__ import annotations

import asyncio
from datetime import UTC, datetime

import httpx

from hear.weather import (
    WeatherContext,
    WeatherService,
    describe_wmo_code,
    format_local_context_line,
)


def test_format_local_context_line_with_timezone_weather_and_utc_fallback() -> None:
    # 2026-07-15 14:30:00 UTC -> 15:30 BST in Europe/London, 10:30 EDT in America/New_York
    ts = datetime(2026, 7, 15, 14, 30, tzinfo=UTC).timestamp()

    london = WeatherContext(
        temperature_c=21.6,
        condition="partly cloudy",
        is_day=True,
        timezone_name="Europe/London",
    )
    assert (
        format_local_context_line(london, now=ts)
        == "Context: Wed 15 Jul, 15:30 | 22°C, partly cloudy"
    )

    ny = WeatherContext(
        temperature_c=28.2,
        condition=None,
        is_day=True,
        timezone_name="America/New_York",
    )
    assert format_local_context_line(ny, now=ts) == "Context: Wed 15 Jul, 10:30 | 28°C"

    # Missing weather or invalid timezone falls back cleanly to UTC
    assert format_local_context_line(None, now=ts) == "Context: Wed 15 Jul, 14:30 UTC"
    bad_tz = WeatherContext(temperature_c=9.0, condition="rain", timezone_name="Not/A_Zone")
    assert format_local_context_line(bad_tz, now=ts) == "Context: Wed 15 Jul, 14:30 UTC | 9°C, rain"
    assert describe_wmo_code(61) == "light rain"
    assert describe_wmo_code(999) is None


def test_weather_service_fetches_caches_and_fails_open() -> None:
    calls: list[httpx.Request] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(
            200,
            json={
                "timezone": "Europe/London",
                "current": {
                    "temperature_2m": 7.4,
                    "weather_code": 61,
                    "is_day": 1,
                },
            },
        )

    async def _exercise() -> None:
        client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
        svc = WeatherService(http_client=client, cache_ttl_seconds=1200.0, cache_max_dist_m=5000.0)
        try:
            res1 = await svc.get_weather(51.5470, -0.1910, now=1000.0)
            assert res1 == WeatherContext(
                temperature_c=7.4,
                condition="light rain",
                is_day=True,
                timezone_name="Europe/London",
            )
            assert len(calls) == 1

            # Nearby point within 5km and TTL reuses cache without another HTTP call
            res2 = await svc.get_weather(51.5520, -0.1880, now=1500.0)
            assert res2 == res1
            assert len(calls) == 1

            # Point > 5km away triggers a fresh fetch
            res3 = await svc.get_weather(51.5140, -0.1070, now=1500.0)
            assert res3 is not None
            assert len(calls) == 2
        finally:
            await svc.close()

    asyncio.run(_exercise())


def test_weather_service_backs_off_after_network_error() -> None:
    attempts = 0

    def _failing_handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        raise httpx.ConnectTimeout("timed out", request=request)

    async def _exercise() -> None:
        client = httpx.AsyncClient(transport=httpx.MockTransport(_failing_handler))
        svc = WeatherService(http_client=client)
        try:
            assert await svc.get_weather(51.5470, -0.1910, now=1000.0) is None
            assert attempts == 1
            # During backoff window, no second HTTP attempt is made
            assert await svc.get_weather(51.5470, -0.1910, now=1010.0) is None
            assert attempts == 1
        finally:
            await svc.close()

    asyncio.run(_exercise())
