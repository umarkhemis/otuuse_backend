

"""
app/services/dispatch.py
-------------------------
Ride dispatch and lifecycle management.

Database state is authoritative.
Redis is used for temporary dispatch tracking.
Driver acceptance, assignment and completion are database guarded.
Commission settlement is delegated to the idempotent payment service.
"""

import json
import math
from datetime import datetime, timedelta, timezone
from math import atan2, cos, radians, sin, sqrt
from typing import Optional
from uuid import UUID

from geoalchemy2.functions import (
    ST_DWithin,
    ST_Distance,
    ST_MakePoint,
    ST_SetSRID,
)
from geoalchemy2.shape import to_shape
from geoalchemy2.types import Geography
from sqlalchemy import and_, cast, exists, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.logging import get_logger
from app.models.models import (
    DriverAvailability,
    DriverProfile,
    GPSTrailPoint,
    Ride,
    RideStatus,
    User,
)
from app.services.cache import (
    driver_location_store,
    ride_acceptance_tracker,
)
from app.services.routing import routing_service

logger = get_logger(__name__)


class DispatchError(Exception):
    """Raised when a ride dispatch operation cannot be completed."""


class DispatchService:
    """Handles driver matching, dispatch and ride lifecycle."""

    GPS_FRESHNESS_SECONDS = 120
    GPS_MAX_FUTURE_SECONDS = 30
    GPS_MAX_AGE_SECONDS = 600
    GPS_MAX_ACCURACY_METERS = 50
    GPS_MAX_SPEED_KMH = 160
    GPS_MAX_TRAIL_SPEED_KMH = 160

    @staticmethod
    def _now() -> datetime:
        return datetime.now(timezone.utc)

    @staticmethod
    def _as_utc(value: datetime) -> datetime:
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)

    @staticmethod
    def _extract_coordinates(location) -> tuple[float, float]:
        """Return longitude and latitude from a POINT geometry."""
        from geoalchemy2.elements import WKBElement, WKTElement
        from shapely import wkt as shapely_wkt

        if location is None:
            raise DispatchError("Ride location is missing.")

        if isinstance(location, (WKBElement, WKTElement)):
            shape = to_shape(location)
        elif isinstance(location, str):
            try:
                if location.upper().startswith("SRID="):
                    location = location.split(";", 1)[1]
                shape = shapely_wkt.loads(location)
            except Exception as exc:
                raise DispatchError(
                    "Invalid ride location geometry."
                ) from exc
        else:
            try:
                shape = to_shape(location)
            except Exception as exc:
                raise DispatchError(
                    "Unable to read ride location geometry."
                ) from exc

        if not hasattr(shape, "x") or not hasattr(shape, "y"):
            raise DispatchError("Ride location must be a POINT geometry.")

        longitude = float(shape.x)
        latitude = float(shape.y)

        if (
            not math.isfinite(longitude)
            or not math.isfinite(latitude)
            or not -180 <= longitude <= 180
            or not -90 <= latitude <= 90
        ):
            raise DispatchError("Ride location coordinates are invalid.")

        return longitude, latitude

    @staticmethod
    def _haversine_meters(
        lat1: float,
        lon1: float,
        lat2: float,
        lon2: float,
    ) -> float:
        earth_radius = 6_371_000

        dlat = radians(lat2 - lat1)
        dlon = radians(lon2 - lon1)

        a = (
            sin(dlat / 2) ** 2
            + cos(radians(lat1))
            * cos(radians(lat2))
            * sin(dlon / 2) ** 2
        )

        a = min(1.0, max(0.0, a))

        return earth_radius * 2 * atan2(
            sqrt(a),
            sqrt(1 - a),
        )

    def _eligible_driver_conditions(self, now: datetime):
        """Conditions shared by driver discovery and reservation."""
        return and_(
            DriverProfile.availability == DriverAvailability.ONLINE,
            DriverProfile.subscription_active.is_(True),
            DriverProfile.subscription_expires_at > now,
            DriverProfile.current_location.is_not(None),
            DriverProfile.location_updated_at.is_not(None),
            DriverProfile.location_updated_at
            >= now - timedelta(seconds=self.GPS_FRESHNESS_SECONDS),
            User.is_active.is_(True),
            User.wallet_balance_ugx >= settings.DRIVER_MIN_WALLET_UGX,
        )

    async def _set_driver_availability(
        self,
        driver_user_id: UUID,
        db: AsyncSession,
    ) -> None:
        """
        Restore a driver to ONLINE only when they remain eligible.
        Otherwise leave them OFFLINE.
        """
        result = await db.execute(
            select(DriverProfile)
            .where(DriverProfile.user_id == driver_user_id)
            .with_for_update()
        )
        profile = result.scalar_one_or_none()

        if profile is None:
            return

        user_result = await db.execute(
            select(User).where(User.id == driver_user_id)
        )
        user = user_result.scalar_one_or_none()

        eligible = bool(
            user
            and user.is_active
            and user.wallet_balance_ugx
            >= settings.DRIVER_MIN_WALLET_UGX
            and profile.subscription_active
            and profile.subscription_expires_at
            and self._as_utc(profile.subscription_expires_at) > self._now()
        )

        profile.availability = (
            DriverAvailability.ONLINE
            if eligible
            else DriverAvailability.OFFLINE
        )

    # ------------------------------------------------------------------
    # Redis helpers
    # ------------------------------------------------------------------

    async def _get_tried_driver_ids(self, ride_id: UUID) -> list[UUID]:
        from app.services.cache import get_redis

        try:
            redis = await get_redis()
            raw = await redis.get(f"ride_tried_drivers:{ride_id}")

            if not raw:
                return []

            if isinstance(raw, bytes):
                raw = raw.decode("utf-8")

            values = json.loads(raw)

            if not isinstance(values, list):
                return []

            result = []
            for value in values:
                try:
                    result.append(UUID(str(value)))
                except (ValueError, TypeError):
                    continue

            return result

        except Exception:
            logger.exception(
                "tried_driver_lookup_failed",
                ride_id=str(ride_id),
            )
            return []

    async def _record_tried_driver(
        self,
        ride_id: UUID,
        driver_user_id: UUID,
    ) -> None:
        from app.services.cache import get_redis

        try:
            redis = await get_redis()
            key = f"ride_tried_drivers:{ride_id}"
            existing = await self._get_tried_driver_ids(ride_id)

            if driver_user_id not in existing:
                existing.append(driver_user_id)

            await redis.setex(
                key,
                600,
                json.dumps([str(value) for value in existing]),
            )
        except Exception:
            logger.exception(
                "tried_driver_record_failed",
                ride_id=str(ride_id),
                driver_id=str(driver_user_id),
            )

    async def _clear_tried_drivers(self, ride_id: UUID) -> None:
        from app.services.cache import get_redis

        try:
            redis = await get_redis()
            await redis.delete(f"ride_tried_drivers:{ride_id}")
        except Exception:
            logger.exception(
                "tried_driver_cleanup_failed",
                ride_id=str(ride_id),
            )

    # ------------------------------------------------------------------
    # Driver availability and ranking
    # ------------------------------------------------------------------

    async def count_available_drivers(
        self,
        pickup_lat: float,
        pickup_lon: float,
        db: AsyncSession,
    ) -> int:
        radius_meters = (
            settings.DISPATCH_MAX_DRIVER_SEARCH_RADIUS_KM * 1000
        )
        now = self._now()

        pickup_point = cast(
            ST_SetSRID(
                ST_MakePoint(pickup_lon, pickup_lat),
                4326,
            ),
            Geography(srid=4326),
        )

        driver_point = cast(
            DriverProfile.current_location,
            Geography(srid=4326),
        )

        result = await db.execute(
            select(func.count(DriverProfile.id))
            .join(User, User.id == DriverProfile.user_id)
            .where(
                self._eligible_driver_conditions(now),
                ST_DWithin(
                    driver_point,
                    pickup_point,
                    radius_meters,
                ),
            )
        )

        return int(result.scalar_one() or 0)

    async def find_best_driver(
        self,
        pickup_lat: float,
        pickup_lon: float,
        db: AsyncSession,
        exclude_driver_ids: Optional[list[UUID]] = None,
    ) -> Optional[DriverProfile]:
        """
        Rank eligible drivers:
        - Distance: 50%
        - Rating: 30%
        - Workload fairness: 20%

        Exclusion IDs are DriverProfile.user_id values.
        """
        radius_meters = (
            settings.DISPATCH_MAX_DRIVER_SEARCH_RADIUS_KM * 1000
        )
        now = self._now()
        exclude_ids = exclude_driver_ids or []

        pickup_point = cast(
            ST_SetSRID(
                ST_MakePoint(pickup_lon, pickup_lat),
                4326,
            ),
            Geography(srid=4326),
        )

        driver_point = cast(
            DriverProfile.current_location,
            Geography(srid=4326),
        )

        query = (
            select(
                DriverProfile,
                ST_Distance(
                    driver_point,
                    pickup_point,
                ).label("distance_meters"),
            )
            .join(User, User.id == DriverProfile.user_id)
            .where(
                self._eligible_driver_conditions(now),
                ST_DWithin(
                    driver_point,
                    pickup_point,
                    radius_meters,
                ),
            )
        )

        if exclude_ids:
            query = query.where(
                ~DriverProfile.user_id.in_(exclude_ids)
            )

        query = query.order_by("distance_meters").limit(10)

        result = await db.execute(query)
        candidates = result.all()

        if not candidates:
            return None

        def score(driver, distance_meters):
            distance_km = max(
                float(distance_meters or 0) / 1000,
                0.1,
            )
            rating = float(driver.rating or 0)
            total_rides = int(driver.total_rides or 0)

            return (
                (1 / distance_km) * 0.5
                + (rating / 5.0) * 0.3
                + (1 / (total_rides + 1)) * 0.2
            )

        best = max(
            candidates,
            key=lambda row: score(row[0], row[1]),
        )

        return best[0]

    # ------------------------------------------------------------------
    # Ride dispatch
    # ------------------------------------------------------------------

    async def dispatch_ride(
        self,
        ride_id: UUID,
        db: AsyncSession,
        pre_selected_driver_id: Optional[UUID] = None,
    ) -> bool:
        result = await db.execute(
            select(Ride)
            .where(Ride.id == ride_id)
            .with_for_update()
        )
        ride = result.scalar_one_or_none()

        if not ride:
            raise DispatchError(f"Ride {ride_id} not found.")

        if ride.status != RideStatus.REQUESTED:
            raise DispatchError(
                f"Ride {ride_id} is not in REQUESTED state."
            )

        pickup_lon, pickup_lat = self._extract_coordinates(
            ride.pickup_location
        )

        exclude_ids = await self._get_tried_driver_ids(ride_id)
        driver = None
        now = self._now()

        if (
            pre_selected_driver_id
            and pre_selected_driver_id not in exclude_ids
        ):
            result = await db.execute(
                select(DriverProfile)
                .join(User, User.id == DriverProfile.user_id)
                .where(
                    DriverProfile.user_id == pre_selected_driver_id,
                    self._eligible_driver_conditions(now),
                )
                .with_for_update(of=DriverProfile)
            )
            driver = result.scalar_one_or_none()

        if driver is None:
            driver = await self.find_best_driver(
                pickup_lat=pickup_lat,
                pickup_lon=pickup_lon,
                db=db,
                exclude_driver_ids=exclude_ids,
            )

        if driver is None:
            await db.rollback()
            logger.warning(
                "dispatch_no_driver_found",
                ride_id=str(ride_id),
            )
            return False

        # Recheck driver eligibility atomically before reservation.
        active_user = exists(
            select(User.id).where(
                User.id == DriverProfile.user_id,
                User.is_active.is_(True),
                User.wallet_balance_ugx
                >= settings.DRIVER_MIN_WALLET_UGX,
            )
        )

        reserve_result = await db.execute(
            update(DriverProfile)
            .where(
                DriverProfile.id == driver.id,
                DriverProfile.availability == DriverAvailability.ONLINE,
                DriverProfile.subscription_active.is_(True),
                DriverProfile.subscription_expires_at > now,
                DriverProfile.location_updated_at
                >= now - timedelta(seconds=self.GPS_FRESHNESS_SECONDS),
                active_user,
            )
            .values(availability=DriverAvailability.ON_RIDE)
        )

        if reserve_result.rowcount != 1:
            await db.rollback()
            logger.warning(
                "dispatch_driver_reservation_failed",
                ride_id=str(ride_id),
                driver_id=str(driver.user_id),
            )
            return False

        assignment_result = await db.execute(
            update(Ride)
            .where(
                Ride.id == ride_id,
                Ride.status == RideStatus.REQUESTED,
            )
            .values(
                status=RideStatus.MATCHED,
                driver_id=driver.user_id,
                matched_at=now,
            )
        )

        if assignment_result.rowcount != 1:
            await db.rollback()
            return False

        await db.commit()

        await self._record_tried_driver(ride_id, driver.user_id)

        try:
            await ride_acceptance_tracker.set_pending(
                ride_id=str(ride_id),
                driver_id=str(driver.user_id),
            )
        except Exception:
            logger.exception(
                "ride_acceptance_tracker_failed",
                ride_id=str(ride_id),
            )

        try:
            from app.services.notifications import notification_service

            await notification_service.notify_driver_new_ride(
                driver_user_id=driver.user_id,
                ride=ride,
                db=db,
            )
        except Exception:
            logger.exception(
                "driver_ride_notification_failed",
                ride_id=str(ride_id),
                driver_id=str(driver.user_id),
            )

        try:
            from app.tasks.dispatch_tasks import (
                check_driver_acceptance_timeout,
            )

            check_driver_acceptance_timeout.apply_async(
                args=[str(ride_id)],
                countdown=(
                    settings.DISPATCH_DRIVER_ACCEPTANCE_TIMEOUT_SECONDS
                    + 5
                ),
            )
        except Exception:
            logger.exception(
                "driver_acceptance_timeout_schedule_failed",
                ride_id=str(ride_id),
            )

        logger.info(
            "ride_dispatched",
            ride_id=str(ride_id),
            driver_id=str(driver.user_id),
        )
        return True

    # ------------------------------------------------------------------
    # Driver acceptance
    # ------------------------------------------------------------------

    async def handle_driver_acceptance(
        self,
        ride_id: UUID,
        driver_user_id: UUID,
        db: AsyncSession,
    ) -> bool:
        result = await db.execute(
            select(Ride)
            .where(Ride.id == ride_id)
            .with_for_update()
        )
        ride = result.scalar_one_or_none()

        if not ride or ride.status != RideStatus.MATCHED:
            return False

        if ride.driver_id != driver_user_id:
            logger.warning(
                "ride_acceptance_wrong_driver",
                ride_id=str(ride_id),
                driver_id=str(driver_user_id),
            )
            return False

        now = self._now()

        if ride.matched_at:
            matched_at = self._as_utc(ride.matched_at)
            allowed_seconds = (
                settings.DISPATCH_DRIVER_ACCEPTANCE_TIMEOUT_SECONDS + 5
            )
            if (now - matched_at).total_seconds() > allowed_seconds:
                logger.warning(
                    "late_driver_acceptance_rejected",
                    ride_id=str(ride_id),
                    driver_id=str(driver_user_id),
                )
                await db.rollback()
                return False

        result = await db.execute(
            update(Ride)
            .where(
                Ride.id == ride_id,
                Ride.status == RideStatus.MATCHED,
                Ride.driver_id == driver_user_id,
            )
            .values(
                status=RideStatus.ACCEPTED,
                accepted_at=now,
            )
        )

        if result.rowcount != 1:
            await db.rollback()
            return False

        await db.commit()

        try:
            await ride_acceptance_tracker.clear(str(ride_id))
        except Exception:
            logger.exception(
                "acceptance_tracker_cleanup_failed",
                ride_id=str(ride_id),
            )

        try:
            from app.services.notifications import notification_service

            await notification_service.notify_passenger_driver_accepted(
                ride_id=ride_id,
                db=db,
            )
        except Exception:
            logger.exception(
                "passenger_acceptance_notification_failed",
                ride_id=str(ride_id),
            )

        logger.info(
            "driver_accepted_ride",
            ride_id=str(ride_id),
            driver_id=str(driver_user_id),
        )
        return True

    # ------------------------------------------------------------------
    # Driver decline and timeout
    # ------------------------------------------------------------------

    async def handle_driver_decline(
        self,
        ride_id: UUID,
        driver_user_id: UUID,
        db: AsyncSession,
    ) -> None:
        result = await db.execute(
            select(Ride)
            .where(Ride.id == ride_id)
            .with_for_update()
        )
        ride = result.scalar_one_or_none()

        if not ride:
            logger.warning(
                "decline_ride_not_found",
                ride_id=str(ride_id),
            )
            return

        if (
            ride.status != RideStatus.MATCHED
            or ride.driver_id != driver_user_id
        ):
            logger.info(
                "stale_driver_decline_ignored",
                ride_id=str(ride_id),
                driver_id=str(driver_user_id),
            )
            return

        await self._set_driver_availability(driver_user_id, db)

        try:
            await ride_acceptance_tracker.clear(str(ride_id))
        except Exception:
            logger.exception(
                "decline_acceptance_tracker_cleanup_failed",
                ride_id=str(ride_id),
            )

        next_attempt = int(ride.reassignment_count or 0) + 1

        if next_attempt > settings.DISPATCH_MAX_REASSIGNMENT_ATTEMPTS:
            await db.execute(
                update(Ride)
                .where(
                    Ride.id == ride_id,
                    Ride.status == RideStatus.MATCHED,
                    Ride.driver_id == driver_user_id,
                )
                .values(
                    status=RideStatus.CANCELLED,
                    driver_id=None,
                    cancelled_at=self._now(),
                    cancellation_reason=(
                        "No drivers available after maximum "
                        "reassignment attempts."
                    ),
                    reassignment_count=next_attempt,
                )
            )
            await db.commit()

            try:
                from app.services.notifications import notification_service

                await notification_service.notify_passenger_no_driver(
                    ride_id=ride_id,
                    db=db,
                )
            except Exception:
                logger.exception(
                    "no_driver_notification_failed",
                    ride_id=str(ride_id),
                )

            logger.warning(
                "ride_cancelled_no_available_drivers",
                ride_id=str(ride_id),
            )
            return

        await db.execute(
            update(Ride)
            .where(
                Ride.id == ride_id,
                Ride.status == RideStatus.MATCHED,
                Ride.driver_id == driver_user_id,
            )
            .values(
                status=RideStatus.REQUESTED,
                driver_id=None,
                reassignment_count=next_attempt,
            )
        )
        await db.commit()

        logger.info(
            "ride_reassigning",
            ride_id=str(ride_id),
            attempt=next_attempt,
        )

        await self.dispatch_ride(ride_id=ride_id, db=db)

    # ------------------------------------------------------------------
    # GPS location updates
    # ------------------------------------------------------------------

    async def process_driver_location_update(
        self,
        driver_user_id: UUID,
        latitude: float,
        longitude: float,
        speed_kmh: float,
        accuracy_meters: float,
        recorded_at: datetime,
        db: AsyncSession,
    ) -> None:
        values = (latitude, longitude, speed_kmh, accuracy_meters)

        if not all(math.isfinite(float(value)) for value in values):
            raise DispatchError("GPS values must be finite numbers.")

        if not -90 <= latitude <= 90:
            raise DispatchError("Invalid GPS latitude.")

        if not -180 <= longitude <= 180:
            raise DispatchError("Invalid GPS longitude.")

        if speed_kmh < 0 or speed_kmh > self.GPS_MAX_SPEED_KMH:
            raise DispatchError("Invalid GPS speed.")

        if accuracy_meters < 0:
            raise DispatchError("Invalid GPS accuracy.")

        if recorded_at is None:
            raise DispatchError("GPS timestamp is required.")

        recorded_at = self._as_utc(recorded_at)
        now = self._now()

        age_seconds = (now - recorded_at).total_seconds()

        if age_seconds < -self.GPS_MAX_FUTURE_SECONDS:
            raise DispatchError("GPS timestamp is in the future.")

        if age_seconds > self.GPS_MAX_AGE_SECONDS:
            raise DispatchError("GPS update is too old.")

        try:
            await driver_location_store.update(
                driver_id=str(driver_user_id),
                latitude=latitude,
                longitude=longitude,
            )
        except Exception:
            logger.exception(
                "driver_redis_location_update_failed",
                driver_id=str(driver_user_id),
            )

        wkt_point = f"SRID=4326;POINT({longitude} {latitude})"

        await db.execute(
            update(DriverProfile)
            .where(DriverProfile.user_id == driver_user_id)
            .values(
                current_location=wkt_point,
                location_updated_at=now,
            )
        )

        active_ride = await self._get_active_ride_for_driver(
            driver_user_id,
            db,
        )

        if not active_ride:
            await db.commit()
            return

        # Only sufficiently accurate GPS observations enter the fare trail.
        if accuracy_meters <= self.GPS_MAX_ACCURACY_METERS:
            trail_point = GPSTrailPoint(
                ride_id=active_ride.id,
                driver_id=driver_user_id,
                location=wkt_point,
                speed_kmh=speed_kmh,
                accuracy_meters=accuracy_meters,
                recorded_at=recorded_at,
            )
            db.add(trail_point)

        transition = None

        if accuracy_meters <= self.GPS_MAX_ACCURACY_METERS:
            transition = await self._check_geofence_transitions(
                ride=active_ride,
                driver_lat=latitude,
                driver_lon=longitude,
                speed_kmh=speed_kmh,
                db=db,
            )

        await db.commit()

        if transition == "arrived":
            try:
                from app.services.notifications import notification_service

                await notification_service.notify_passenger_driver_arrived(
                    ride_id=active_ride.id,
                    db=db,
                )
            except Exception:
                logger.exception(
                    "driver_arrival_notification_failed",
                    ride_id=str(active_ride.id),
                )

        elif transition == "auto_complete":
            await self._schedule_auto_completion(active_ride.id)

    # ------------------------------------------------------------------
    # Geofence transitions
    # ------------------------------------------------------------------

    async def _check_geofence_transitions(
        self,
        ride: Ride,
        driver_lat: float,
        driver_lon: float,
        speed_kmh: float,
        db: AsyncSession,
    ) -> Optional[str]:
        """
        GPS can record arrival and schedule a completion check.
        GPS must never start a ride automatically. The driver's
        explicit start action remains authoritative.
        """
        pickup_lon, pickup_lat = self._extract_coordinates(
            ride.pickup_location
        )
        dropoff_lon, dropoff_lat = self._extract_coordinates(
            ride.dropoff_location
        )

        dist_to_pickup = self._haversine_meters(
            driver_lat,
            driver_lon,
            pickup_lat,
            pickup_lon,
        )
        dist_to_dropoff = self._haversine_meters(
            driver_lat,
            driver_lon,
            dropoff_lat,
            dropoff_lon,
        )

        now = self._now()
        arrival_radius = settings.DISPATCH_ARRIVAL_GEOFENCE_RADIUS_METERS

        if (
            ride.status == RideStatus.ACCEPTED
            and dist_to_pickup <= arrival_radius
        ):
            result = await db.execute(
                update(Ride)
                .where(
                    Ride.id == ride.id,
                    Ride.status == RideStatus.ACCEPTED,
                )
                .values(
                    status=RideStatus.DRIVER_ARRIVING,
                    driver_arrived_at=now,
                )
            )

            if result.rowcount == 1:
                logger.info(
                    "auto_transition_driver_arriving",
                    ride_id=str(ride.id),
                )
                return "arrived"

        elif (
            ride.status == RideStatus.IN_PROGRESS
            and dist_to_dropoff
            <= settings.DISPATCH_COMPLETION_GEOFENCE_RADIUS_METERS
            and speed_kmh < 2
        ):
            logger.info(
                "ride_stationary_at_destination",
                ride_id=str(ride.id),
            )
            return "auto_complete"

        return None

    async def _schedule_auto_completion(
        self,
        ride_id: UUID,
    ) -> None:
        from app.services.cache import get_redis

        redis_key = f"ride_auto_complete_scheduled:{ride_id}"
        redis = None
        redis_claimed = False

        try:
            redis = await get_redis()
            redis_claimed = bool(
                await redis.set(
                    redis_key,
                    "1",
                    ex=(
                        settings.DISPATCH_AUTO_COMPLETE_STATIONARY_SECONDS
                        + 120
                    ),
                    nx=True,
                )
            )

            if not redis_claimed:
                return

        except Exception:
            logger.exception(
                "auto_complete_redis_deduplication_failed",
                ride_id=str(ride_id),
            )

        try:
            from app.tasks.dispatch_tasks import auto_complete_ride

            auto_complete_ride.apply_async(
                args=[str(ride_id)],
                countdown=(
                    settings.DISPATCH_AUTO_COMPLETE_STATIONARY_SECONDS
                ),
            )

            logger.info(
                "auto_complete_scheduled",
                ride_id=str(ride_id),
            )

        except Exception:
            logger.exception(
                "auto_complete_task_schedule_failed",
                ride_id=str(ride_id),
            )

            if redis_claimed and redis is not None:
                try:
                    await redis.delete(redis_key)
                except Exception:
                    logger.exception(
                        "auto_complete_redis_cleanup_failed",
                        ride_id=str(ride_id),
                    )

    # ------------------------------------------------------------------
    # Fare trail validation
    # ------------------------------------------------------------------

    def _get_valid_trail_coordinates(
        self,
        trail_points: list[GPSTrailPoint],
    ) -> list[tuple[float, float]]:
        """
        Filter inaccurate, invalid and physically implausible GPS
        observations before calculating distance.
        """
        valid = []

        for point in trail_points:
            try:
                accuracy = float(point.accuracy_meters or 0)
                speed = float(point.speed_kmh or 0)
                timestamp = self._as_utc(point.recorded_at)

                if (
                    not math.isfinite(accuracy)
                    or not math.isfinite(speed)
                    or accuracy < 0
                    or accuracy > self.GPS_MAX_ACCURACY_METERS
                    or speed < 0
                    or speed > self.GPS_MAX_SPEED_KMH
                ):
                    continue

                lon, lat = self._extract_coordinates(point.location)
                valid.append((timestamp, lat, lon))

            except (DispatchError, TypeError, ValueError):
                continue

        valid.sort(key=lambda item: item[0])

        filtered = []

        for item in valid:
            if not filtered:
                filtered.append(item)
                continue

            previous = filtered[-1]
            elapsed = (item[0] - previous[0]).total_seconds()

            if elapsed <= 0:
                continue

            distance = self._haversine_meters(
                previous[1],
                previous[2],
                item[1],
                item[2],
            )

            implied_speed = (distance / elapsed) * 3.6

            if implied_speed > self.GPS_MAX_TRAIL_SPEED_KMH:
                continue

            filtered.append(item)

        return [(lat, lon) for _, lat, lon in filtered]

    # ------------------------------------------------------------------
    # Ride completion and commission settlement
    # ------------------------------------------------------------------

    async def complete_ride(
        self,
        ride_id: UUID,
        db: AsyncSession,
    ) -> None:
        result = await db.execute(
            select(Ride)
            .where(Ride.id == ride_id)
            .with_for_update()
        )
        ride = result.scalar_one_or_none()

        if not ride:
            raise DispatchError(f"Ride {ride_id} not found.")

        if ride.status == RideStatus.COMPLETED:
            await self._settle_ride_commission(ride_id, db)
            return

        if ride.status == RideStatus.PAID:
            return

        # A ride must have been explicitly started before completion.
        if ride.status != RideStatus.IN_PROGRESS:
            logger.warning(
                "ride_completion_invalid_status",
                ride_id=str(ride_id),
                status=str(ride.status),
            )
            return

        if not ride.started_at:
            logger.warning(
                "ride_completion_missing_start_time",
                ride_id=str(ride_id),
            )
            return

        now = self._now()
        started_at = self._as_utc(ride.started_at)

        if started_at > now:
            raise DispatchError("Ride start time is invalid.")

        duration_minutes = max(
            0.0,
            (now - started_at).total_seconds() / 60,
        )

        trail_result = await db.execute(
            select(GPSTrailPoint)
            .where(
                GPSTrailPoint.ride_id == ride_id,
                GPSTrailPoint.driver_id == ride.driver_id,
            )
            .order_by(GPSTrailPoint.recorded_at)
        )
        trail_points = trail_result.scalars().all()

        trail_coordinates = self._get_valid_trail_coordinates(
            trail_points
        )

        if len(trail_coordinates) >= 2:
            fare_breakdown = (
                routing_service.calculate_actual_fare_from_trail(
                    trail_points=trail_coordinates,
                    duration_minutes=duration_minutes,
                )
            )
            final_fare = int(fare_breakdown.total_ugx)
            actual_distance = float(fare_breakdown.distance_km)
        else:
            final_fare = int(ride.estimated_fare_ugx or 0)
            actual_distance = float(
                ride.estimated_distance_km or 0
            )

        if final_fare < 0 or actual_distance < 0:
            raise DispatchError("Calculated ride fare is invalid.")

        commission, driver_earnings = (
            routing_service.calculate_commission(final_fare)
        )

        commission = int(commission)
        driver_earnings = int(driver_earnings)

        if commission < 0 or driver_earnings < 0:
            raise DispatchError("Calculated commission is invalid.")

        completion_result = await db.execute(
            update(Ride)
            .where(
                Ride.id == ride_id,
                Ride.status == RideStatus.IN_PROGRESS,
            )
            .values(
                status=RideStatus.COMPLETED,
                completed_at=now,
                final_fare_ugx=final_fare,
                commission_ugx=commission,
                driver_earnings_ugx=driver_earnings,
                actual_distance_km=actual_distance,
                actual_duration_minutes=duration_minutes,
            )
        )

        if completion_result.rowcount != 1:
            await db.rollback()
            return

        if ride.driver_id:
            await self._set_driver_availability(
                ride.driver_id,
                db,
            )

            await db.execute(
                update(DriverProfile)
                .where(DriverProfile.user_id == ride.driver_id)
                .values(
                    total_rides=(
                        func.coalesce(DriverProfile.total_rides, 0) + 1
                    ),
                    total_earnings_ugx=(
                        func.coalesce(
                            DriverProfile.total_earnings_ugx,
                            0,
                        )
                        + driver_earnings
                    ),
                )
            )

        await db.commit()

        logger.info(
            "ride_completed",
            ride_id=str(ride_id),
            final_fare=final_fare,
            commission=commission,
            driver_earnings=driver_earnings,
        )

        await self._settle_ride_commission(ride_id, db)

    async def _settle_ride_commission(
        self,
        ride_id: UUID,
        db: AsyncSession,
    ) -> None:
        from app.services.payment import payment_service

        try:
            await payment_service.process_commission_deduction(
                ride_id=ride_id,
                db=db,
            )

            logger.info(
                "ride_commission_settlement_processed",
                ride_id=str(ride_id),
            )

        except Exception:
            logger.exception(
                "commission_deduction_failed",
                ride_id=str(ride_id),
            )

    # ------------------------------------------------------------------
    # Active ride lookup
    # ------------------------------------------------------------------

    async def _get_active_ride_for_driver(
        self,
        driver_user_id: UUID,
        db: AsyncSession,
    ) -> Optional[Ride]:
        result = await db.execute(
            select(Ride)
            .where(
                and_(
                    Ride.driver_id == driver_user_id,
                    Ride.status.in_([
                        RideStatus.ACCEPTED,
                        RideStatus.DRIVER_ARRIVING,
                        RideStatus.IN_PROGRESS,
                    ]),
                )
            )
            .order_by(Ride.matched_at.desc())
            .limit(1)
        )

        return result.scalars().first()


dispatch_service = DispatchService()
