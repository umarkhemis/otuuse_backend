

"""
app/api/routes/driver.py
------------------------
Driver operations, ride actions, documents and wallet management.
"""

from datetime import datetime, timezone
from typing import Annotated, Literal
from uuid import UUID

from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    HTTPException,
    UploadFile,
)
from pydantic import BaseModel, Field
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies import get_current_driver
from app.core.config import settings
from app.db.session import get_db
from app.models.models import (
    DriverAvailability,
    DriverProfile,
    Ride,
    RideStatus,
    Transaction,
    TransactionStatus,
    TransactionType,
    User,
)
from app.services.cache import driver_location_store
from app.services.dispatch import dispatch_service
from app.services.payment import payment_service, PaymentError

driver_router = APIRouter(prefix="/driver", tags=["Driver"])


def parse_uuid(value: str, field_name: str = "ID") -> UUID:
    try:
        return UUID(value)
    except (ValueError, TypeError, AttributeError):
        raise HTTPException(
            status_code=400,
            detail=f"Invalid {field_name}.",
        )


class LocationUpdateBody(BaseModel):
    latitude: float = Field(..., ge=-90, le=90)
    longitude: float = Field(..., ge=-180, le=180)
    speed_kmh: float = Field(default=0.0, ge=0)
    accuracy_meters: float = Field(default=10.0, ge=0)
    recorded_at: datetime


class AvailabilityBody(BaseModel):
    online: bool


class RideActionBody(BaseModel):
    action: Literal[
        "accept",
        "decline",
        "arrived",
        "start",
        "complete",
    ]


class DriverTopupBody(BaseModel):
    amount_ugx: int = Field(..., ge=1000, le=5_000_000)
    phone_number: str | None = None


class DriverWithdrawBody(BaseModel):
    amount_ugx: int = Field(..., ge=5000, le=5_000_000)
    phone_number: str | None = None


# ---------------------------------------------------------------------------
# Driver location
# ---------------------------------------------------------------------------

@driver_router.post("/location")
async def update_location(
    body: LocationUpdateBody,
    current_user: Annotated[User, Depends(get_current_driver)],
    db: AsyncSession = Depends(get_db),
):
    """Receive and process driver GPS updates."""

    await dispatch_service.process_driver_location_update(
        driver_user_id=current_user.id,
        latitude=body.latitude,
        longitude=body.longitude,
        speed_kmh=body.speed_kmh,
        accuracy_meters=body.accuracy_meters,
        recorded_at=body.recorded_at,
        db=db,
    )

    return {"status": "ok"}


# ---------------------------------------------------------------------------
# Driver availability
# ---------------------------------------------------------------------------


@driver_router.post("/availability")
async def set_availability(
    body: AvailabilityBody,
    current_user: Annotated[User, Depends(get_current_driver)],
    db: AsyncSession = Depends(get_db),
):
    """Set driver availability to online or offline."""

    result = await db.execute(
        select(DriverProfile)
        .where(DriverProfile.user_id == current_user.id)
        .with_for_update()
    )

    driver = result.scalar_one_or_none()

    if driver is None:
        raise HTTPException(
            status_code=404,
            detail="Driver profile not found.",
        )

    now = datetime.now(timezone.utc)

    if body.online:
        if not current_user.is_active:
            raise HTTPException(
                status_code=403,
                detail="Your account is inactive.",
            )

        if (
            not driver.subscription_active
            or driver.subscription_expires_at is None
            or driver.subscription_expires_at <= now
        ):
            raise HTTPException(
                status_code=403,
                detail=(
                    "Your subscription is inactive or expired. "
                    "Please renew to go online."
                ),
            )

        if (
            current_user.wallet_balance_ugx
            < settings.DRIVER_MIN_WALLET_UGX
        ):
            raise HTTPException(
                status_code=403,
                detail=(
                    "Your wallet balance is below the minimum "
                    "required to go online."
                ),
            )

        if driver.availability == DriverAvailability.ON_RIDE:
            await db.rollback()
            return {"status": "on_ride"}

        new_status = DriverAvailability.ONLINE

    else:
        if driver.availability == DriverAvailability.ON_RIDE:
            raise HTTPException(
                status_code=409,
                detail=(
                    "You cannot go offline while completing "
                    "an active ride."
                ),
            )

        new_status = DriverAvailability.OFFLINE

    driver.availability = new_status

    await db.commit()

    if new_status == DriverAvailability.OFFLINE:
        await driver_location_store.delete(str(current_user.id))

    return {
        "status": (
            "online"
            if new_status == DriverAvailability.ONLINE
            else "offline"
        )
    }



# ---------------------------------------------------------------------------
# Driver ride actions
# ---------------------------------------------------------------------------

@driver_router.post("/ride/{ride_id}/action")
async def ride_action(
    ride_id: str,
    body: RideActionBody,
    current_user: Annotated[User, Depends(get_current_driver)],
    db: AsyncSession = Depends(get_db),
):
    """
    Driver actions:
    accept, decline, arrived, start and complete.
    """

    ride_uuid = parse_uuid(ride_id, "ride ID")

    if body.action == "accept":
        success = await dispatch_service.handle_driver_acceptance(
            ride_id=ride_uuid,
            driver_user_id=current_user.id,
            db=db,
        )

        if not success:
            raise HTTPException(
                status_code=400,
                detail="Acceptance window has expired or ride is unavailable.",
            )

        return {"status": "accepted"}

    if body.action == "decline":
        await dispatch_service.handle_driver_decline(
            ride_id=ride_uuid,
            driver_user_id=current_user.id,
            db=db,
        )

        return {"status": "declined"}

    if body.action == "complete":
        # The dispatch service handles completion and commission.
        await dispatch_service.complete_ride(
            ride_id=ride_uuid,
            db=db,
        )

        return {"status": "ride_completed"}

    # For arrived and start, lock and validate the ride first.
    result = await db.execute(
        select(Ride)
        .where(
            Ride.id == ride_uuid,
            Ride.driver_id == current_user.id,
        )
        .with_for_update()
    )

    ride = result.scalar_one_or_none()

    if ride is None:
        raise HTTPException(
            status_code=404,
            detail="Ride not found or not assigned to you.",
        )

    now = datetime.now(timezone.utc)

    
    if body.action == "arrived":
        if ride.status == RideStatus.ACCEPTED:
            await db.execute(
                update(Ride)
                .where(
                    Ride.id == ride.id,
                    Ride.driver_id == current_user.id,
                    Ride.status == RideStatus.ACCEPTED,
                )
                .values(
                    status=RideStatus.DRIVER_ARRIVING,
                    driver_arrived_at=now,
                )
            )

            await db.commit()

        elif ride.status == RideStatus.DRIVER_ARRIVING:
            # The dispatch geofence may already have changed
            # the ride to DRIVER_ARRIVING.
            await db.rollback()

        else:
            raise HTTPException(
                status_code=400,
                detail=(
                    "You can only mark arrival after "
                    "the ride has been accepted."
                ),
            )

        try:
            from app.services.notifications import notification_service

            await notification_service.notify_passenger_driver_arrived(
                ride_id=ride.id,
                db=db,
            )
        except Exception:
            pass

        return {"status": "marked_arrived"}



    if body.action == "start":
        if ride.status != RideStatus.DRIVER_ARRIVING:
            raise HTTPException(
                status_code=400,
                detail=(
                    "You can only start the ride after "
                    "marking yourself as arrived."
                ),
            )

        await db.execute(
            update(Ride)
            .where(Ride.id == ride.id)
            .values(
                status=RideStatus.IN_PROGRESS,
                started_at=now,
            )
        )

        await db.commit()

        return {"status": "ride_started"}

    raise HTTPException(
        status_code=400,
        detail="Unsupported ride action.",
    )


# ---------------------------------------------------------------------------
# Driver earnings
# ---------------------------------------------------------------------------

@driver_router.get("/earnings")
async def get_earnings(
    current_user: Annotated[User, Depends(get_current_driver)],
    db: AsyncSession = Depends(get_db),
):
    """Return the driver's wallet balance and recorded earnings."""

    from sqlalchemy import func

    result = await db.execute(
        select(
            func.coalesce(
                func.sum(Transaction.amount_ugx),
                0,
            )
        ).where(
            Transaction.user_id == current_user.id,
            Transaction.type == TransactionType.DRIVER_CREDIT,
            Transaction.status == TransactionStatus.COMPLETED,
        )
    )

    total_earnings = result.scalar_one()

    return {
        "wallet_balance_ugx": current_user.wallet_balance_ugx,
        "total_earnings_ugx": total_earnings,
    }


# ---------------------------------------------------------------------------
# Active ride
# ---------------------------------------------------------------------------

@driver_router.get("/ride/active")
async def get_driver_active_ride(
    current_user: Annotated[User, Depends(get_current_driver)],
    db: AsyncSession = Depends(get_db),
):
    """Return the driver's current active ride, if one exists."""

    from app.services.crud import get_active_ride_for_driver

    ride = await get_active_ride_for_driver(
        user_id=current_user.id,
        db=db,
    )

    if ride is None:
        return {"ride": None}

    passenger = await db.get(User, ride.passenger_id)

    return {
        "ride": {
            "id": str(ride.id),
            "status": ride.status.value,
            "pickup_name": ride.pickup_name,
            "dropoff_name": ride.dropoff_name,
            "estimated_fare_ugx": ride.estimated_fare_ugx,
            "estimated_distance_km": ride.estimated_distance_km,
            "estimated_duration_minutes": (
                ride.estimated_duration_minutes
            ),
            "passenger_name": (
                passenger.name if passenger else "Passenger"
            ),
            "passenger_phone": (
                passenger.phone_number if passenger else ""
            ),
        }
    }


# ---------------------------------------------------------------------------
# Driver document upload
# ---------------------------------------------------------------------------

@driver_router.post("/documents")
async def upload_driver_document(
    current_user: Annotated[User, Depends(get_current_driver)],
    db: AsyncSession = Depends(get_db),
    doc_type: str = Form(...),
    file: UploadFile = File(...),
):
    """
    Upload a driver verification document.

    Supported document types:
    national_id, license, registration.
    """

    valid_types = {
        "national_id",
        "license",
        "registration",
    }

    if doc_type not in valid_types:
        raise HTTPException(
            status_code=400,
            detail=f"doc_type must be one of {sorted(valid_types)}.",
        )

    filename = file.filename or ""

    extension = (
        "." + filename.rsplit(".", 1)[-1].lower()
        if "." in filename
        else ""
    )

    allowed_extensions = {
        ".jpg",
        ".jpeg",
        ".png",
        ".pdf",
    }

    if extension not in allowed_extensions:
        raise HTTPException(
            status_code=400,
            detail="Only JPG, PNG, or PDF files are accepted.",
        )

    max_bytes = settings.STORAGE_MAX_UPLOAD_MB * 1024 * 1024

    content = await file.read(max_bytes + 1)

    if not content:
        raise HTTPException(
            status_code=400,
            detail="The uploaded file is empty.",
        )

    if len(content) > max_bytes:
        raise HTTPException(
            status_code=400,
            detail=(
                f"File exceeds "
                f"{settings.STORAGE_MAX_UPLOAD_MB}MB limit."
            ),
        )

    from app.services.storage import storage_service

    storage_key = await storage_service.upload(
        driver_user_id=str(current_user.id),
        doc_type=doc_type,
        filename=filename,
        content=content,
    )

    column_map = {
        "national_id": "national_id_doc",
        "license": "license_doc",
        "registration": "registration_doc",
    }

    await db.execute(
        update(DriverProfile)
        .where(DriverProfile.user_id == current_user.id)
        .values(
            **{
                column_map[doc_type]: storage_key,
                "is_documents_verified": False,
            }
        )
    )

    await db.commit()

    return {
        "message": (
            f"{doc_type.replace('_', ' ')} document uploaded. "
            "Pending admin verification."
        ),
        "storage_key": storage_key,
    }


# ---------------------------------------------------------------------------
# Driver wallet top-up
# ---------------------------------------------------------------------------

@driver_router.post("/wallet/topup")
async def driver_wallet_topup(
    body: DriverTopupBody,
    current_user: Annotated[User, Depends(get_current_driver)],
    db: AsyncSession = Depends(get_db),
):
    """Driver adds funds to their wallet through MarzPay."""

    try:
        return await payment_service.initiate_wallet_topup(
            user=current_user,
            amount_ugx=body.amount_ugx,
            phone_number=body.phone_number,
            db=db,
        )

    except PaymentError as exc:
        raise HTTPException(
            status_code=400,
            detail=str(exc),
        ) from exc


# ---------------------------------------------------------------------------
# Driver wallet withdrawal
# ---------------------------------------------------------------------------

@driver_router.post("/wallet/withdraw")
async def driver_wallet_withdraw(
    body: DriverWithdrawBody,
    current_user: Annotated[User, Depends(get_current_driver)],
    db: AsyncSession = Depends(get_db),
):
    """Driver withdraws wallet funds to Mobile Money."""

    phone = body.phone_number or current_user.phone_number

    try:
        return await payment_service.initiate_driver_withdrawal(
            driver=current_user,
            amount_ugx=body.amount_ugx,
            phone_number=phone,
            db=db,
        )

    except PaymentError as exc:
        raise HTTPException(
            status_code=400,
            detail=str(exc),
        ) from exc
