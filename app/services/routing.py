

"""
app/services/routing.py
------------------------
Road distance and duration calculation using OpenRouteService (ORS).

Features:
- Real road distance and estimated duration through ORS.
- Redis caching with graceful failure handling.
- Haversine fallback when ORS times out.
- Configurable fare calculation.
- Actual GPS trail distance calculation for ride settlement.
"""

import hashlib
import json
import math
from dataclasses import dataclass

import httpx

from app.core.config import settings
from app.core.logging import get_logger
from app.services.cache import get_redis

logger = get_logger(__name__)

ROUTE_CACHE_TTL = 3600
REQUEST_TIMEOUT = 20.0
EARTH_RADIUS_KM = 6371.0
FALLBACK_ROAD_FACTOR = 1.35
FALLBACK_AVERAGE_SPEED_KMH = 20.0


class RoutingError(Exception):
    """Raised when a route cannot be calculated."""


@dataclass
class RouteResult:
    """Result from a routing query."""

    distance_km: float
    duration_minutes: float
    estimated_fare_ugx: int


@dataclass
class FareBreakdown:
    """Detailed fare calculation for transparency."""

    base_fee_ugx: int
    distance_fee_ugx: int
    time_fee_ugx: int
    total_ugx: int
    distance_km: float
    duration_minutes: float


class RoutingService:
    """
    Calculates road distances through OpenRouteService and computes fares.

    Uses the ORS driving-car profile as the available road-routing
    approximation for motorcycle journeys.
    """

    def __init__(self):
        self.base_url = settings.ORS_BASE_URL.rstrip("/")
        self.api_key = settings.ORS_API_KEY

    # ------------------------------------------------------------------
    # Validation
    # ------------------------------------------------------------------

    @staticmethod
    def _validate_coordinates(
        latitude: float,
        longitude: float,
    ) -> None:
        try:
            latitude = float(latitude)
            longitude = float(longitude)
        except (TypeError, ValueError):
            raise RoutingError("Coordinates must be numeric.")

        if not (
            math.isfinite(latitude)
            and math.isfinite(longitude)
            and -90 <= latitude <= 90
            and -180 <= longitude <= 180
        ):
            raise RoutingError("Invalid GPS coordinates.")

    @staticmethod
    def _validate_route_values(
        distance_km: float,
        duration_minutes: float,
    ) -> None:
        try:
            distance_km = float(distance_km)
            duration_minutes = float(duration_minutes)
        except (TypeError, ValueError):
            raise ValueError(
                "Distance and duration must be numeric."
            )

        if (
            not math.isfinite(distance_km)
            or not math.isfinite(duration_minutes)
            or distance_km < 0
            or duration_minutes < 0
        ):
            raise ValueError(
                "Distance and duration must be finite, non-negative values."
            )

    # ------------------------------------------------------------------
    # Redis caching
    # ------------------------------------------------------------------

    def _cache_key(
        self,
        from_lat: float,
        from_lon: float,
        to_lat: float,
        to_lon: float,
    ) -> str:
        key = (
            f"{from_lat:.5f},{from_lon:.5f}"
            f"->{to_lat:.5f},{to_lon:.5f}"
        )

        digest = hashlib.sha256(key.encode("utf-8")).hexdigest()
        return f"route:{digest}"

    async def _get_cached_route(self, cache_key: str):
        try:
            redis = await get_redis()
            cached = await redis.get(cache_key)

            if not cached:
                return None

            if isinstance(cached, bytes):
                cached = cached.decode("utf-8")

            data = json.loads(cached)

            result = RouteResult(**data)

            self._validate_route_values(
                result.distance_km,
                result.duration_minutes,
            )

            if result.estimated_fare_ugx < 0:
                return None

            return result

        except Exception as exc:
            logger.warning(
                "routing_cache_read_failed",
                error=str(exc),
            )
            return None

    async def _cache_route(
        self,
        cache_key: str,
        result: RouteResult,
    ) -> None:
        try:
            redis = await get_redis()

            await redis.setex(
                cache_key,
                ROUTE_CACHE_TTL,
                json.dumps({
                    "distance_km": result.distance_km,
                    "duration_minutes": result.duration_minutes,
                    "estimated_fare_ugx": result.estimated_fare_ugx,
                }),
            )

        except Exception as exc:
            logger.warning(
                "routing_cache_write_failed",
                error=str(exc),
            )

    # ------------------------------------------------------------------
    # Haversine fallback
    # ------------------------------------------------------------------

    @staticmethod
    def _haversine_distance(
        from_lat: float,
        from_lon: float,
        to_lat: float,
        to_lon: float,
    ) -> float:
        """Calculate straight-line distance between two GPS points."""

        lat1 = math.radians(from_lat)
        lat2 = math.radians(to_lat)

        dlat = math.radians(to_lat - from_lat)
        dlon = math.radians(to_lon - from_lon)

        a = (
            math.sin(dlat / 2) ** 2
            + math.cos(lat1)
            * math.cos(lat2)
            * math.sin(dlon / 2) ** 2
        )

        a = max(0.0, min(1.0, a))

        return (
            EARTH_RADIUS_KM
            * 2
            * math.asin(math.sqrt(a))
        )

    def _fallback_route(
        self,
        from_lat: float,
        from_lon: float,
        to_lat: float,
        to_lon: float,
    ) -> RouteResult:
        """
        Produce an approximate route when ORS times out.

        This is not an actual road route. It uses a road-winding factor
        and an assumed average speed.
        """

        straight_distance = self._haversine_distance(
            from_lat,
            from_lon,
            to_lat,
            to_lon,
        )

        distance_km = round(
            straight_distance * FALLBACK_ROAD_FACTOR,
            2,
        )

        duration_minutes = round(
            distance_km / FALLBACK_AVERAGE_SPEED_KMH * 60,
            1,
        )

        fare = self.calculate_fare(
            distance_km,
            duration_minutes,
        )

        logger.warning(
            "routing_timeout_haversine_fallback",
            straight_distance_km=round(straight_distance, 2),
            estimated_distance_km=distance_km,
            estimated_duration_minutes=duration_minutes,
            fare_ugx=fare.total_ugx,
        )

        return RouteResult(
            distance_km=distance_km,
            duration_minutes=duration_minutes,
            estimated_fare_ugx=fare.total_ugx,
        )

    # ------------------------------------------------------------------
    # Route calculation
    # ------------------------------------------------------------------

    async def get_route(
        self,
        from_lat: float,
        from_lon: float,
        to_lat: float,
        to_lon: float,
    ) -> RouteResult:
        """
        Get road distance and estimated duration between two GPS points.

        Returns a RouteResult with the fare pre-calculated.

        Raises RoutingError if coordinates are invalid, ORS is
        unavailable, or ORS returns an unusable response.
        """

        self._validate_coordinates(from_lat, from_lon)
        self._validate_coordinates(to_lat, to_lon)

        from_lat = float(from_lat)
        from_lon = float(from_lon)
        to_lat = float(to_lat)
        to_lon = float(to_lon)

        cache_key = self._cache_key(
            from_lat,
            from_lon,
            to_lat,
            to_lon,
        )

        # A valid cached route can still be used without contacting ORS.
        cached = await self._get_cached_route(cache_key)

        if cached:
            logger.debug(
                "routing_cache_hit",
                from_lat=from_lat,
                to_lat=to_lat,
            )
            return cached

        if not self.api_key or not self.api_key.strip():
            raise RoutingError(
                "OpenRouteService API key is not configured."
            )

        payload = {
            "coordinates": [
                [from_lon, from_lat],
                [to_lon, to_lat],
            ],
        }

        headers = {
            "Authorization": self.api_key.strip(),
            "Content-Type": "application/json",
        }

        try:
            async with httpx.AsyncClient(
                timeout=REQUEST_TIMEOUT,
            ) as client:

                response = await client.post(
                    f"{self.base_url}/directions/driving-car",
                    json=payload,
                    headers=headers,
                )

                response.raise_for_status()
                data = response.json()

            summary = data["routes"][0]["summary"]

            distance_km = float(summary["distance"]) / 1000
            duration_minutes = float(summary["duration"]) / 60

            self._validate_route_values(
                distance_km,
                duration_minutes,
            )

            fare = self.calculate_fare(
                distance_km,
                duration_minutes,
            )

            result = RouteResult(
                distance_km=round(distance_km, 2),
                duration_minutes=round(duration_minutes, 1),
                estimated_fare_ugx=fare.total_ugx,
            )

            await self._cache_route(cache_key, result)

            logger.info(
                "routing_success",
                distance_km=result.distance_km,
                duration_min=result.duration_minutes,
                fare_ugx=result.estimated_fare_ugx,
            )

            return result

        except httpx.TimeoutException:
            logger.warning(
                "routing_ors_timeout",
                from_lat=from_lat,
                from_lon=from_lon,
                to_lat=to_lat,
                to_lon=to_lon,
            )

            # Do not cache this estimate as an actual ORS road route.
            return self._fallback_route(
                from_lat,
                from_lon,
                to_lat,
                to_lon,
            )

        except httpx.HTTPStatusError as exc:
            logger.error(
                "routing_http_error",
                status=exc.response.status_code,
                error=str(exc),
            )

            raise RoutingError(
                f"Routing service error: {exc.response.status_code}"
            ) from exc

        except httpx.HTTPError as exc:
            logger.error(
                "routing_connection_error",
                error=str(exc),
            )

            raise RoutingError(
                f"Cannot reach routing service: {exc}"
            ) from exc

        except (KeyError, IndexError, TypeError, ValueError) as exc:
            logger.error(
                "routing_parse_error",
                error=str(exc),
            )

            raise RoutingError(
                "Unexpected response from routing service."
            ) from exc

    # ------------------------------------------------------------------
    # Fare calculation
    # ------------------------------------------------------------------

    def calculate_fare(
        self,
        distance_km: float,
        duration_minutes: float,
    ) -> FareBreakdown:
        """
        Calculate fare using the platform pricing formula.

        Fare = Base Fee
             + (Distance x Rate/km)
             + (Duration x Rate/minute)

        The minimum fare is enforced, then the result is rounded
        to the nearest 100 UGX.
        """

        self._validate_route_values(
            distance_km,
            duration_minutes,
        )

        base_fee = int(settings.PRICING_BASE_FEE_UGX)

        distance_fee = int(
            distance_km * settings.PRICING_RATE_PER_KM_UGX
        )

        time_fee = int(
            duration_minutes * settings.PRICING_RATE_PER_MINUTE_UGX
        )

        total = base_fee + distance_fee + time_fee

        total = max(
            total,
            int(settings.PRICING_MINIMUM_FARE_UGX),
        )

        total = round(total / 100) * 100

        return FareBreakdown(
            base_fee_ugx=base_fee,
            distance_fee_ugx=distance_fee,
            time_fee_ugx=time_fee,
            total_ugx=total,
            distance_km=float(distance_km),
            duration_minutes=float(duration_minutes),
        )

    # ------------------------------------------------------------------
    # Commission calculation
    # ------------------------------------------------------------------

    def calculate_commission(
        self,
        fare_ugx: int,
    ) -> tuple[int, int]:
        """
        Split a fare into platform commission and driver earnings.

        Returns:
            (commission_ugx, driver_earnings_ugx)
        """

        if isinstance(fare_ugx, bool) or not isinstance(fare_ugx, int):
            raise ValueError("Fare must be an integer amount in UGX.")

        if fare_ugx < 0:
            raise ValueError("Fare cannot be negative.")

        percentage = float(settings.PRICING_COMMISSION_PERCENT)

        if not math.isfinite(percentage) or not 0 <= percentage <= 100:
            raise ValueError("Invalid platform commission percentage.")

        commission = int(
            fare_ugx * percentage / 100
        )

        driver_earnings = fare_ugx - commission

        return commission, driver_earnings

    # ------------------------------------------------------------------
    # Actual fare from GPS trail
    # ------------------------------------------------------------------

    def calculate_actual_fare_from_trail(
        self,
        trail_points: list,
        duration_minutes: float,
    ) -> FareBreakdown:
        """
        Calculate actual fare using recorded GPS trail points.

        Args:
            trail_points: Ordered list of (latitude, longitude) tuples.
            duration_minutes: Actual ride duration in minutes.
        """

        self._validate_route_values(
            0,
            duration_minutes,
        )

        if not isinstance(trail_points, list):
            raise ValueError("GPS trail points must be a list.")

        total_distance = 0.0

        validated_points = []

        for point in trail_points:
            if not isinstance(point, (tuple, list)) or len(point) != 2:
                raise ValueError(
                    "Each GPS trail point must contain latitude and longitude."
                )

            latitude, longitude = point

            self._validate_coordinates(latitude, longitude)

            validated_points.append((
                float(latitude),
                float(longitude),
            ))

        for index in range(1, len(validated_points)):
            lat1, lon1 = validated_points[index - 1]
            lat2, lon2 = validated_points[index]

            total_distance += self._haversine_distance(
                lat1,
                lon1,
                lat2,
                lon2,
            )

        return self.calculate_fare(
            total_distance,
            duration_minutes,
        )


# ----------------------------------------------------------------------
# Singleton instance
# ----------------------------------------------------------------------

routing_service = RoutingService()
