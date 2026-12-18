

"""
app/services/cache.py
----------------------
Redis client and caching utilities.

Responsibilities:
- Driver real-time location storage.
- OTP attempt rate limiting.
- Ride acceptance timeout tracking.

PostgreSQL remains the authoritative source for ride state.
Redis is used for fast, temporary operational data.
"""

import json
from datetime import datetime, timezone
from typing import Optional

import redis.asyncio as aioredis

from app.core.config import settings
from app.core.logging import get_logger

logger = get_logger(__name__)

_redis_client: Optional[aioredis.Redis] = None


# ── Redis connection ──────────────────────────────────────────────────────

async def get_redis() -> aioredis.Redis:
    """
    Return the shared asynchronous Redis client.

    The connection is created lazily and reused throughout the application.
    """

    global _redis_client

    if _redis_client is None:
        try:
            _redis_client = aioredis.from_url(
                settings.REDIS_URL,
                encoding="utf-8",
                decode_responses=True,
                socket_connect_timeout=5,
                socket_timeout=5,
                health_check_interval=30,
            )

            # Verify connectivity when creating the client.
            await _redis_client.ping()

            logger.info("Redis connection established.")

        except Exception:
            logger.exception("Failed to establish Redis connection.")

            if _redis_client is not None:
                await _redis_client.aclose()
                _redis_client = None

            raise

    return _redis_client


async def close_redis() -> None:
    """
    Close the Redis connection during application shutdown.
    Safe to call when no connection has been created.
    """

    global _redis_client

    if _redis_client is not None:
        client = _redis_client
        _redis_client = None

        try:
            await client.aclose()
            logger.info("Redis connection closed.")

        except Exception:
            logger.exception("Error while closing Redis connection.")
            raise


# ── Driver location store ─────────────────────────────────────────────────

class DriverLocationStore:
    """
    Temporary store for driver GPS locations.

    Redis key:
        driver_location:{driver_id}

    Stored value:
        {
            "lat": float,
            "lon": float,
            "updated_at": ISO timestamp
        }

    The key expires after REDIS_DRIVER_LOCATION_TTL seconds.
    """

    KEY_PREFIX = "driver_location"

    async def update(
        self,
        driver_id: str,
        latitude: float,
        longitude: float,
    ) -> None:
        redis = await get_redis()

        key = f"{self.KEY_PREFIX}:{driver_id}"

        value = {
            "lat": latitude,
            "lon": longitude,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }

        await redis.setex(
            key,
            settings.REDIS_DRIVER_LOCATION_TTL,
            json.dumps(value),
        )

    async def get(self, driver_id: str) -> Optional[dict]:
        """
        Return the latest driver location.

        Returns None when the location has expired or does not exist.
        """

        redis = await get_redis()

        key = f"{self.KEY_PREFIX}:{driver_id}"
        raw = await redis.get(key)

        if raw is None:
            return None

        try:
            return json.loads(raw)

        except (json.JSONDecodeError, TypeError):
            logger.warning(
                "Invalid cached driver location for driver %s.",
                driver_id,
            )
            await redis.delete(key)
            return None

    async def delete(self, driver_id: str) -> None:
        redis = await get_redis()
        await redis.delete(f"{self.KEY_PREFIX}:{driver_id}")


# ── OTP rate limiter ──────────────────────────────────────────────────────

class OTPRateLimiter:
    """
    Tracks OTP attempts per phone number.

    Maximum attempts: 5
    Time window: 10 minutes

    Increment and initial expiry are performed atomically.
    """

    MAX_ATTEMPTS = 5
    WINDOW_SECONDS = 600

    INCREMENT_SCRIPT = """
    local count = redis.call('INCR', KEYS[1])

    if count == 1 then
        redis.call('EXPIRE', KEYS[1], ARGV[1])
    end

    return count
    """

    async def increment(self, phone_number: str) -> int:
        redis = await get_redis()

        key = f"otp_attempts:{phone_number}"

        count = await redis.eval(
            self.INCREMENT_SCRIPT,
            1,
            key,
            self.WINDOW_SECONDS,
        )

        return int(count)

    async def is_blocked(self, phone_number: str) -> bool:
        redis = await get_redis()

        key = f"otp_attempts:{phone_number}"
        raw = await redis.get(key)

        return int(raw or 0) >= self.MAX_ATTEMPTS

    async def reset(self, phone_number: str) -> None:
        redis = await get_redis()

        await redis.delete(f"otp_attempts:{phone_number}")


# ── Ride acceptance tracker ───────────────────────────────────────────────

class RideAcceptanceTracker:
    """
    Tracks temporary driver acceptance windows.

    Redis key:
        ride_acceptance:{ride_id}

    Value:
        Assigned driver UUID.

    PostgreSQL remains authoritative for ride assignment and status.
    """

    async def set_pending(
        self,
        ride_id: str,
        driver_id: str,
    ) -> None:
        redis = await get_redis()

        key = f"ride_acceptance:{ride_id}"

        await redis.setex(
            key,
            settings.DISPATCH_DRIVER_ACCEPTANCE_TIMEOUT_SECONDS,
            driver_id,
        )

    async def get_pending_driver(
        self,
        ride_id: str,
    ) -> Optional[str]:
        redis = await get_redis()

        return await redis.get(
            f"ride_acceptance:{ride_id}"
        )

    async def clear(self, ride_id: str) -> None:
        redis = await get_redis()

        await redis.delete(
            f"ride_acceptance:{ride_id}"
        )


# ── Singleton instances ───────────────────────────────────────────────────

driver_location_store = DriverLocationStore()
otp_rate_limiter = OTPRateLimiter()
ride_acceptance_tracker = RideAcceptanceTracker()
