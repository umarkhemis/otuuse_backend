"""
app/services/geocoding.py
--------------------------
Geocoding and reverse geocoding using Nominatim (OpenStreetMap).

Features:
- Redis caching.
- Kabale-region search preference.
- Nominatim request throttling.
- Graceful Redis failure handling.
- Safe reverse-geocoding fallbacks.
"""

import asyncio
import hashlib
import json
import math
import time
from typing import Optional

import httpx

from app.core.config import settings
from app.core.logging import get_logger
from app.services.cache import get_redis

logger = get_logger(__name__)

# Nominatim viewbox: left, top, right, bottom.
KABALE_BBOX = "29.85,-0.90,30.10,-1.40"

KABALE_CENTER_LAT = -1.2492
KABALE_CENTER_LON = 29.9847

GEOCODE_CACHE_TTL = 86400
REVERSE_GEOCODE_CACHE_TTL = 86400

REQUEST_TIMEOUT = 10.0
MIN_REQUEST_INTERVAL = 1.0


class GeocodingError(Exception):
    """Raised when the geocoding service cannot complete a request."""


class Coordinates:
    """Simple value object representing GPS coordinates."""

    def __init__(
        self,
        latitude: float,
        longitude: float,
        display_name: str = "",
    ):
        self.latitude = float(latitude)
        self.longitude = float(longitude)
        self.display_name = display_name

    def to_wkt(self) -> str:
        return (
            f"SRID=4326;"
            f"POINT({self.longitude} {self.latitude})"
        )

    def to_dict(self) -> dict:
        return {
            "latitude": self.latitude,
            "longitude": self.longitude,
            "display_name": self.display_name,
        }

    def __repr__(self):
        return (
            f"Coordinates(lat={self.latitude}, "
            f"lon={self.longitude})"
        )


class GeocodingService:
    """Nominatim geocoding service with Redis caching."""

    def __init__(self):
        self.base_url = settings.NOMINATIM_BASE_URL.rstrip("/")

        self.headers = {
            "User-Agent": settings.NOMINATIM_USER_AGENT,
            "Accept-Language": "en",
        }

        self._request_lock = asyncio.Lock()
        self._last_request_at = 0.0

    @staticmethod
    def _valid_coordinates(latitude: float, longitude: float) -> bool:
        return (
            math.isfinite(latitude)
            and math.isfinite(longitude)
            and -90 <= latitude <= 90
            and -180 <= longitude <= 180
        )

    @staticmethod
    def _decode_cache_value(value) -> Optional[str]:
        if value is None:
            return None

        if isinstance(value, bytes):
            return value.decode("utf-8")

        return str(value)

    def _cache_key(self, query: str) -> str:
        normalized = " ".join(query.lower().strip().split())
        digest = hashlib.sha256(
            normalized.encode("utf-8")
        ).hexdigest()

        return f"geocode:{digest}"

    async def _get_cached(self, key: str) -> Optional[str]:
        try:
            redis = await get_redis()
            cached = await redis.get(key)
            return self._decode_cache_value(cached)

        except Exception as exc:
            logger.warning(
                "geocode_cache_read_failed",
                key=key,
                error=str(exc),
            )
            return None

    async def _set_cached(
        self,
        key: str,
        value: str,
        ttl: int,
    ) -> None:
        try:
            redis = await get_redis()
            await redis.setex(key, ttl, value)

        except Exception as exc:
            logger.warning(
                "geocode_cache_write_failed",
                key=key,
                error=str(exc),
            )

    async def _throttle_request(self) -> None:
        async with self._request_lock:
            elapsed = time.monotonic() - self._last_request_at
            remaining = MIN_REQUEST_INTERVAL - elapsed

            if remaining > 0:
                await asyncio.sleep(remaining)

            self._last_request_at = time.monotonic()

    async def _request_nominatim(
        self,
        endpoint: str,
        params: dict,
    ):
        await self._throttle_request()

        async with httpx.AsyncClient(
            timeout=REQUEST_TIMEOUT,
            headers=self.headers,
        ) as client:
            response = await client.get(
                f"{self.base_url}/{endpoint}",
                params=params,
            )

            response.raise_for_status()
            return response.json()

    async def geocode(
        self,
        location_name: str,
    ) -> Optional[Coordinates]:
        """
        Convert a location name into GPS coordinates.

        Returns None when no matching location is found.
        Raises GeocodingError when Nominatim is unavailable.
        """

        if not location_name or not location_name.strip():
            return None

        location_name = location_name.strip()
        cache_key = self._cache_key(location_name)

        cached = await self._get_cached(cache_key)

        if cached:
            try:
                data = json.loads(cached)

                latitude = float(data["latitude"])
                longitude = float(data["longitude"])

                if self._valid_coordinates(latitude, longitude):
                    logger.debug(
                        "geocode_cache_hit",
                        query=location_name,
                    )

                    return Coordinates(
                        latitude=latitude,
                        longitude=longitude,
                        display_name=data.get(
                            "display_name",
                            location_name,
                        ),
                    )

            except (
                ValueError,
                TypeError,
                KeyError,
                json.JSONDecodeError,
            ):
                logger.warning(
                    "geocode_invalid_cache_entry",
                    query=location_name,
                )

        params = {
            "q": f"{location_name}, Kabale, Uganda",
            "format": "json",
            "limit": 1,
            "viewbox": KABALE_BBOX,
            "bounded": 0,
            "countrycodes": "ug",
        }

        try:
            results = await self._request_nominatim(
                "search",
                params,
            )

            if not isinstance(results, list):
                raise GeocodingError(
                    "Nominatim returned an unexpected search response."
                )

            if not results:
                logger.warning(
                    "geocode_no_results",
                    query=location_name,
                )
                return None

            result = results[0]

            latitude = float(result["lat"])
            longitude = float(result["lon"])

            if not self._valid_coordinates(latitude, longitude):
                raise GeocodingError(
                    "Nominatim returned invalid coordinates."
                )

            coords = Coordinates(
                latitude=latitude,
                longitude=longitude,
                display_name=result.get(
                    "display_name",
                    location_name,
                ),
            )

            await self._set_cached(
                cache_key,
                json.dumps(coords.to_dict()),
                GEOCODE_CACHE_TTL,
            )

            logger.info(
                "geocode_success",
                query=location_name,
                coords=str(coords),
            )

            return coords

        except httpx.HTTPError as exc:
            logger.error(
                "geocode_http_error",
                query=location_name,
                error=str(exc),
            )

            raise GeocodingError(
                f"Geocoding service unavailable: {exc}"
            ) from exc

        except (ValueError, TypeError, KeyError) as exc:
            logger.error(
                "geocode_invalid_response",
                query=location_name,
                error=str(exc),
            )

            raise GeocodingError(
                "Geocoding service returned an invalid response."
            ) from exc

    async def reverse_geocode(
        self,
        latitude: float,
        longitude: float,
    ) -> Optional[str]:
        """
        Convert GPS coordinates into a human-readable location.
        Returns formatted coordinates when reverse geocoding fails.
        """

        try:
            latitude = float(latitude)
            longitude = float(longitude)

        except (ValueError, TypeError):
            raise ValueError(
                "Latitude and longitude must be numeric."
            )

        if not self._valid_coordinates(latitude, longitude):
            raise ValueError("Invalid latitude or longitude.")

        fallback = f"{latitude:.4f}, {longitude:.4f}"

        cache_key = (
            f"reverse_geocode:{latitude:.5f}:{longitude:.5f}"
        )

        cached = await self._get_cached(cache_key)

        if cached:
            return cached

        params = {
            "lat": latitude,
            "lon": longitude,
            "format": "json",
            "zoom": 17,
            "addressdetails": 1,
        }

        try:
            result = await self._request_nominatim(
                "reverse",
                params,
            )

            if not isinstance(result, dict):
                raise GeocodingError(
                    "Nominatim returned an unexpected reverse response."
                )

            display_name = result.get("display_name") or fallback

            await self._set_cached(
                cache_key,
                display_name,
                REVERSE_GEOCODE_CACHE_TTL,
            )

            return display_name

        except httpx.HTTPError as exc:
            logger.error(
                "reverse_geocode_http_error",
                lat=latitude,
                lon=longitude,
                error=str(exc),
            )
            return fallback

        except (ValueError, TypeError, KeyError, GeocodingError) as exc:
            logger.error(
                "reverse_geocode_error",
                lat=latitude,
                lon=longitude,
                error=str(exc),
            )
            return fallback


# Singleton instance imported by the Agent service.
geocoding_service = GeocodingService()
