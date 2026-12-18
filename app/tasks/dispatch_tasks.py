

"""
app/tasks/dispatch_tasks.py
----------------------------
Celery background tasks for the Otuuse transport platform.

Existing task names and arguments are preserved.
Database state remains authoritative.
"""

import asyncio
import math
import ssl
from datetime import datetime, timedelta, timezone
from uuid import UUID

from celery import Celery
from celery.exceptions import MaxRetriesExceededError, Retry

from app.core.config import settings
from app.core.logging import get_logger
from app.db.session import get_db_context
from app.services.cache import get_redis

logger = get_logger(__name__)


# ---------------------------------------------------------------------
# Celery configuration
# ---------------------------------------------------------------------

def _celery_url(url: str) -> str:
    """Require TLS certificate verification for Redis TLS connections."""
    if url.startswith("rediss://") and "ssl_cert_reqs" not in url:
        separator = "&" if "?" in url else "?"
        return f"{url}{separator}ssl_cert_reqs=CERT_REQUIRED"
    return url


redis_url = _celery_url(settings.REDIS_URL)

celery_app = Celery(
    "kabale_transport",
    broker=redis_url,
    backend=redis_url,
)

celery_app.conf.update(
    task_serializer="json",
    accept_content=["json"],
    result_serializer="json",
    timezone="Africa/Kampala",
    enable_utc=True,
    task_track_started=True,
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    worker_prefetch_multiplier=1,
)


# ---------------------------------------------------------------------
# Celery Beat
# ---------------------------------------------------------------------

celery_app.conf.beat_schedule = {
    "check-subscription-expiry-daily": {
        "task": "app.tasks.dispatch_tasks.check_subscription_expiry",
        "schedule": 86400.0,
    },
    "recover-stale-matched-rides": {
        "task": "app.tasks.dispatch_tasks.recover_stale_matched_rides",
        "schedule": 30.0,
    },
}


# ---------------------------------------------------------------------
# Async helper
# ---------------------------------------------------------------------

def run_async(coro):
    """Run an async function from a synchronous Celery task."""
    loop = asyncio.new_event_loop()

    try:
        asyncio.set_event_loop(loop)
        return loop.run_until_complete(coro)
    finally:
        try:
            loop.run_until_complete(loop.shutdown_asyncgens())
        except Exception:
            logger.exception(
                "celery_async_generator_shutdown_failed"
            )

        asyncio.set_event_loop(None)
        loop.close()


def _utc(value: datetime) -> datetime:
    """Normalize a datetime to UTC."""
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


# ---------------------------------------------------------------------
# 1. Driver acceptance timeout
# ---------------------------------------------------------------------

@celery_app.task(
    name="app.tasks.dispatch_tasks.check_driver_acceptance_timeout",
    bind=True,
    max_retries=3,
    default_retry_delay=10,
)
def check_driver_acceptance_timeout(self, ride_id_str: str):
    """
    Reassign a ride when its assigned driver does not accept in time.

    A no-show strike is issued only when this timeout actually causes
    the original driver to lose the assignment.
    """

    async def _run():
        from sqlalchemy import select

        from app.models.models import Ride, RideStatus
        from app.services.dispatch import dispatch_service

        ride_id = UUID(ride_id_str)

        async with get_db_context() as db:
            result = await db.execute(
                select(Ride)
                .where(Ride.id == ride_id)
                .with_for_update()
            )
            ride = result.scalar_one_or_none()

            if not ride:
                logger.warning(
                    "acceptance_timeout_ride_not_found",
                    ride_id=ride_id_str,
                )
                return None

            if ride.status != RideStatus.MATCHED:
                logger.info(
                    "acceptance_timeout_not_needed",
                    ride_id=ride_id_str,
                    status=str(ride.status),
                )
                return None

            if not ride.driver_id or not ride.matched_at:
                logger.warning(
                    "acceptance_timeout_missing_assignment_data",
                    ride_id=ride_id_str,
                )
                return None

            driver_user_id = ride.driver_id
            matched_at = _utc(ride.matched_at)
            now = datetime.now(timezone.utc)

            elapsed = (now - matched_at).total_seconds()
            timeout_seconds = (
                settings.DISPATCH_DRIVER_ACCEPTANCE_TIMEOUT_SECONDS
            )

            if elapsed < timeout_seconds:
                remaining = max(
                    2,
                    int(timeout_seconds - elapsed) + 2,
                )
                logger.info(
                    "acceptance_timeout_rescheduled",
                    ride_id=ride_id_str,
                    remaining_seconds=remaining,
                )
                return remaining

            previous_reassignment_count = int(
                ride.reassignment_count or 0
            )

            # Redis is diagnostic only. Database assignment is authoritative.
            try:
                from app.services.cache import ride_acceptance_tracker

                pending_driver = (
                    await ride_acceptance_tracker.get_pending_driver(
                        ride_id_str
                    )
                )

                if (
                    pending_driver
                    and pending_driver != str(driver_user_id)
                ):
                    logger.warning(
                        "acceptance_timeout_redis_driver_mismatch",
                        ride_id=ride_id_str,
                        database_driver=str(driver_user_id),
                        redis_driver=pending_driver,
                    )
            except Exception:
                logger.exception(
                    "acceptance_timeout_redis_check_failed",
                    ride_id=ride_id_str,
                )

            logger.warning(
                "driver_acceptance_timeout",
                ride_id=ride_id_str,
                driver_id=str(driver_user_id),
            )

            await dispatch_service.handle_driver_decline(
                ride_id=ride_id,
                driver_user_id=driver_user_id,
                db=db,
            )

        # Check the outcome after the dispatch transaction has completed.
        async with get_db_context() as db:
            result = await db.execute(
                select(Ride).where(Ride.id == ride_id)
            )
            updated_ride = result.scalar_one_or_none()

            if not updated_ride:
                return None

            reassignment_count = int(
                updated_ride.reassignment_count or 0
            )

            timeout_caused_reassignment = (
                reassignment_count > previous_reassignment_count
            )

            if not timeout_caused_reassignment:
                return None

            # A reassignment or timeout cancellation must have removed
            # the original driver's assignment.
            if updated_ride.driver_id == driver_user_id:
                return None

            from app.services import crud

            await crud.issue_driver_strike(
                db=db,
                driver_user_id=driver_user_id,
                reason="no_show",
                notes=(
                    f"No response to ride {ride_id_str} "
                    "within the acceptance window."
                ),
            )

            logger.info(
                "driver_timeout_strike_issued",
                ride_id=ride_id_str,
                driver_id=str(driver_user_id),
            )

        return None

    try:
        result = run_async(_run())

        if isinstance(result, int) and result > 0:
            self.retry(countdown=result)

    except (Retry, MaxRetriesExceededError):
        raise

    except Exception as exc:
        logger.exception(
            "acceptance_timeout_task_failed",
            ride_id=ride_id_str,
            error=str(exc),
        )
        self.retry(exc=exc)


# ---------------------------------------------------------------------
# 1B. Recover missed acceptance-timeout scheduling
# ---------------------------------------------------------------------

@celery_app.task(
    name="app.tasks.dispatch_tasks.recover_stale_matched_rides",
    bind=True,
    max_retries=2,
    default_retry_delay=15,
)
def recover_stale_matched_rides(self):
    """
    Find rides that have remained MATCHED beyond the acceptance
    timeout and re-queue their existing timeout task.

    The existing timeout task remains responsible for validating
    the current assignment and performing reassignment.
    """

    async def _run():
        from sqlalchemy import select

        from app.models.models import Ride, RideStatus

        now = datetime.now(timezone.utc)

        timeout_seconds = (
            settings.DISPATCH_DRIVER_ACCEPTANCE_TIMEOUT_SECONDS
        )

        cutoff = now - timedelta(seconds=timeout_seconds)

        async with get_db_context() as db:
            result = await db.execute(
                select(Ride.id)
                .where(
                    Ride.status == RideStatus.MATCHED,
                    Ride.driver_id.is_not(None),
                    Ride.matched_at.is_not(None),
                    Ride.matched_at <= cutoff,
                )
                .order_by(Ride.matched_at.asc())
                .limit(100)
            )

            ride_ids = result.scalars().all()

        
        queued = 0

        redis = None

        try:
            redis = await get_redis()
        except Exception:
            logger.exception("acceptance_recovery_redis_unavailable")

        for ride_id in ride_ids:
            redis_key = f"ride_acceptance_recovery:{ride_id}"
            claimed = False

            try:
                if redis is not None:
                    claimed = bool(
                        await redis.set(
                            redis_key,
                            "1",
                            ex=60,
                            nx=True,
                        )
                    )

                    if not claimed:
                        continue

                check_driver_acceptance_timeout.apply_async(
                    args=[str(ride_id)],
                    countdown=0,
                )

                queued += 1

            except Exception:
                logger.exception(
                    "stale_ride_timeout_recovery_failed",
                    ride_id=str(ride_id),
                )

                if claimed and redis is not None:
                    try:
                        await redis.delete(redis_key)
                    except Exception:
                        logger.exception(
                            "acceptance_recovery_redis_cleanup_failed",
                            ride_id=str(ride_id),
                        )



                if queued:
                    logger.info(
                        "stale_ride_timeouts_recovered",
                        queued=queued,
                    )

                return queued

    try:
        return run_async(_run())

    except (Retry, MaxRetriesExceededError):
        raise

    except Exception as exc:
        logger.exception("stale_ride_recovery_failed")
        raise self.retry(exc=exc)



# ---------------------------------------------------------------------
# 2. Automatic ride completion
# ---------------------------------------------------------------------

@celery_app.task(
    name="app.tasks.dispatch_tasks.auto_complete_ride",
    bind=True,
    max_retries=2,
    default_retry_delay=15,
)
def auto_complete_ride(self, ride_id_str: str):
    """
    Automatically complete a ride only when multiple valid GPS
    observations demonstrate that the driver remained stationary
    near the destination for the configured period.

    One GPS reading is never sufficient.
    """

    async def _run():
        from sqlalchemy import select

        from app.models.models import (
            GPSTrailPoint,
            Ride,
            RideStatus,
        )
        from app.services.dispatch import dispatch_service

        ride_id = UUID(ride_id_str)

        stationary_seconds = (
            settings.DISPATCH_AUTO_COMPLETE_STATIONARY_SECONDS
        )
        completion_radius = (
            settings.DISPATCH_COMPLETION_GEOFENCE_RADIUS_METERS
        )

        now = datetime.now(timezone.utc)
        stationary_start = now - timedelta(
            seconds=stationary_seconds
        )

        async with get_db_context() as db:
            result = await db.execute(
                select(Ride)
                .where(Ride.id == ride_id)
                .with_for_update()
            )
            ride = result.scalar_one_or_none()

            if not ride:
                logger.warning(
                    "auto_complete_ride_not_found",
                    ride_id=ride_id_str,
                )
                return

            if ride.status == RideStatus.COMPLETED:
                # Retry settlement only; do not calculate earnings again.
                await dispatch_service.complete_ride(
                    ride_id=ride_id,
                    db=db,
                )
                return

            if ride.status != RideStatus.IN_PROGRESS:
                logger.info(
                    "auto_complete_invalid_status",
                    ride_id=ride_id_str,
                    status=str(ride.status),
                )
                return

            if not ride.driver_id or not ride.dropoff_location:
                logger.warning(
                    "auto_complete_missing_ride_data",
                    ride_id=ride_id_str,
                )
                return

            result = await db.execute(
                select(GPSTrailPoint)
                .where(
                    GPSTrailPoint.ride_id == ride_id,
                    GPSTrailPoint.driver_id == ride.driver_id,
                    GPSTrailPoint.recorded_at >= stationary_start,
                )
                .order_by(GPSTrailPoint.recorded_at.asc())
                .limit(100)
            )

            points = result.scalars().all()

            # Require enough observations to establish a stationary window.
            if len(points) < 3:
                logger.info(
                    "auto_complete_insufficient_gps_observations",
                    ride_id=ride_id_str,
                    observations=len(points),
                )
                return

            dropoff_lon, dropoff_lat = (
                dispatch_service._extract_coordinates(
                    ride.dropoff_location
                )
            )

            observations = []

            for point in points:
                recorded_at = _utc(point.recorded_at)
                age_seconds = (now - recorded_at).total_seconds()

                try:
                    accuracy = float(point.accuracy_meters)
                    speed = float(point.speed_kmh or 0)

                    if (
                        not math.isfinite(accuracy)
                        or not math.isfinite(speed)
                        or accuracy < 0
                        or accuracy > dispatch_service.GPS_MAX_ACCURACY_METERS
                        or speed < 0
                        or speed >= 2
                    ):
                        continue

                    longitude, latitude = (
                        dispatch_service._extract_coordinates(
                            point.location
                        )
                    )

                except (TypeError, ValueError, Exception):
                    continue

                if age_seconds < 0 or age_seconds > 180:
                    continue

                distance = dispatch_service._haversine_meters(
                    latitude,
                    longitude,
                    dropoff_lat,
                    dropoff_lon,
                )

                if distance > completion_radius:
                    continue

                observations.append(
                    (recorded_at, latitude, longitude)
                )

            observations.sort(key=lambda item: item[0])

            if len(observations) < 3:
                logger.info(
                    "auto_complete_insufficient_valid_observations",
                    ride_id=ride_id_str,
                    observations=len(observations),
                )
                return

            first_time = observations[0][0]
            last_time = observations[-1][0]

            observed_duration = (
                last_time - first_time
            ).total_seconds()

            if observed_duration < stationary_seconds:
                logger.info(
                    "auto_complete_stationary_window_not_met",
                    ride_id=ride_id_str,
                    observed_seconds=observed_duration,
                    required_seconds=stationary_seconds,
                )
                return

            # Require observations close to both ends of the window.
            if (
                (first_time - stationary_start).total_seconds() > 15
                or (now - last_time).total_seconds() > 30
            ):
                logger.info(
                    "auto_complete_stationary_observation_gap",
                    ride_id=ride_id_str,
                )
                return

            # Reject long gaps: continuous stationary evidence is needed.
            max_gap_seconds = 60

            for previous, current in zip(
                observations,
                observations[1:],
            ):
                gap = (
                    current[0] - previous[0]
                ).total_seconds()

                if gap > max_gap_seconds:
                    logger.info(
                        "auto_complete_gps_observation_gap",
                        ride_id=ride_id_str,
                        gap_seconds=gap,
                    )
                    return

            logger.info(
                "auto_completing_ride",
                ride_id=ride_id_str,
                observations=len(observations),
                stationary_seconds=observed_duration,
            )

            await dispatch_service.complete_ride(
                ride_id=ride_id,
                db=db,
            )

    try:
        run_async(_run())

    except (Retry, MaxRetriesExceededError):
        raise

    except Exception as exc:
        logger.exception(
            "auto_complete_task_failed",
            ride_id=ride_id_str,
            error=str(exc),
        )
        self.retry(exc=exc)


# ---------------------------------------------------------------------
# 3. Subscription expiry
# ---------------------------------------------------------------------

@celery_app.task(
    name="app.tasks.dispatch_tasks.check_subscription_expiry"
)
def check_subscription_expiry():
    """Deactivate expired subscriptions and take affected drivers offline."""

    async def _run():
        from sqlalchemy import and_, update

        from app.models.models import (
            DriverAvailability,
            DriverProfile,
        )

        now = datetime.now(timezone.utc)

        async with get_db_context() as db:
            result = await db.execute(
                update(DriverProfile)
                .where(
                    and_(
                        DriverProfile.subscription_active.is_(True),
                        DriverProfile.subscription_expires_at.is_not(None),
                        DriverProfile.subscription_expires_at < now,
                    )
                )
                .values(
                    subscription_active=False,
                    availability=DriverAvailability.OFFLINE,
                )
            )

            expired_count = result.rowcount or 0
            await db.commit()

            logger.info(
                "subscription_expiry_check_completed",
                expired_count=expired_count,
            )

    try:
        run_async(_run())

    except Exception:
        logger.exception("subscription_expiry_task_failed")
        raise


# ---------------------------------------------------------------------
# 4. Driver rating recalculation
# ---------------------------------------------------------------------

@celery_app.task(
    name="app.tasks.dispatch_tasks.recalculate_driver_rating"
)
def recalculate_driver_rating(driver_user_id_str: str):
    """Recalculate the driver's rating using the latest 50 rated rides."""

    async def _run():
        from sqlalchemy import func, select, update

        from app.models.models import (
            DriverProfile,
            Ride,
            RideStatus,
        )

        driver_user_id = UUID(driver_user_id_str)

        async with get_db_context() as db:
            recent_ratings = (
                select(Ride.passenger_rating)
                .where(
                    Ride.driver_id == driver_user_id,
                    Ride.passenger_rating.is_not(None),
                    Ride.status == RideStatus.COMPLETED,
                )
                .order_by(Ride.completed_at.desc())
                .limit(50)
                .subquery()
            )

            result = await db.execute(
                select(func.avg(recent_ratings.c.passenger_rating))
            )
            avg_rating = result.scalar()

            if avg_rating is None:
                logger.info(
                    "driver_rating_no_ratings",
                    driver_id=driver_user_id_str,
                )
                return

            new_rating = round(float(avg_rating), 2)

            await db.execute(
                update(DriverProfile)
                .where(
                    DriverProfile.user_id == driver_user_id
                )
                .values(rating=new_rating)
            )

            await db.commit()

            logger.info(
                "driver_rating_updated",
                driver_id=driver_user_id_str,
                new_rating=new_rating,
            )

    try:
        run_async(_run())

    except Exception:
        logger.exception(
            "driver_rating_recalculation_failed",
            driver_id=driver_user_id_str,
        )
        raise


# ---------------------------------------------------------------------
# 5. Delivery reminder
# ---------------------------------------------------------------------

@celery_app.task(
    name="app.tasks.dispatch_tasks.remind_admins_delivery",
    bind=True,
    max_retries=3,
)
def remind_admins_delivery(self, delivery_id: str):
    """
    Notify administrators about unanswered pending deliveries.
    Repeat the reminder after five minutes while still unanswered.
    """

    async def _run():
        from sqlalchemy import select

        from app.db.session import get_standalone_db_session
        from app.models.models import (
            Delivery,
            DeliveryStatus,
            Message,
            MessageRole,
        )

        delivery_uuid = UUID(delivery_id)

        async with get_standalone_db_session() as db:
            delivery = await db.get(
                Delivery,
                delivery_uuid,
            )

            if not delivery:
                logger.info(
                    "delivery_reminder_not_needed",
                    delivery_id=delivery_id,
                    reason="delivery_not_found",
                )
                return False

            if delivery.status != DeliveryStatus.PENDING:
                logger.info(
                    "delivery_reminder_not_needed",
                    delivery_id=delivery_id,
                    reason="delivery_already_handled",
                )
                return False

            result = await db.execute(
                select(Message.id)
                .where(
                    Message.delivery_id == delivery.id,
                    Message.role.in_([
                        MessageRole.ADMIN,
                        MessageRole.AGENT,
                    ]),
                )
                .limit(1)
            )

            if result.scalar_one_or_none():
                logger.info(
                    "delivery_reminder_not_needed",
                    delivery_id=delivery_id,
                    reason="admin_already_replied",
                )
                return False

            from app.services.notifications import notification_service

            await notification_service.notify_admin_new_delivery(
                delivery_id=delivery.id,
                db=db,
            )

            logger.info(
                "admin_delivery_reminder_sent",
                delivery_id=delivery_id,
            )

            return True

    try:
        should_retry = run_async(_run())

        if should_retry:
            self.retry(countdown=300)

    except (Retry, MaxRetriesExceededError):
        raise

    except Exception as exc:
        logger.exception(
            "delivery_reminder_task_failed",
            delivery_id=delivery_id,
            error=str(exc),
        )
        self.retry(exc=exc, countdown=300)
