

"""
app/api/routes/chat.py
----------------------
Passenger chat, ride confirmation, delivery status and payment confirmation.
"""

import re
from datetime import datetime, timezone
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from pydantic import BaseModel, Field
from sqlalchemy import desc, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies import get_current_passenger
from app.core.config import settings
from app.db.session import get_db
from app.models.models import (
    Delivery,
    DriverProfile,
    Message,
    MessageRole,
    Ride,
    RideStatus,
    User,
)
from app.services.agent.agent import agent_service
from app.services.notifications import notification_service
from app.services.storage import storage_service, StorageError

router = APIRouter(prefix="/chat", tags=["Chat"])


def parse_uuid(value: str, field_name: str = "ID") -> UUID:
    try:
        return UUID(value)
    except (ValueError, TypeError, AttributeError):
        raise HTTPException(
            status_code=400,
            detail=f"Invalid {field_name}.",
        )


class ChatMessageBody(BaseModel):
    message: str = Field(..., min_length=1, max_length=1000)


class ChatResponse(BaseModel):
    reply: str
    intent: str
    ride_id: str | None = None
    delivery_id: str | None = None
    fare_ugx: int | None = None
    driver_name: str | None = None
    driver_phone: str | None = None
    driver_plate: str | None = None


class ConfirmPaymentBody(BaseModel):
    payment_method: Literal["cash", "momo"]


class ConfirmRideBody(BaseModel):
    confirmed: bool
    ride_id: str | None = None


# ---------------------------------------------------------------------------
# Passenger chat
# ---------------------------------------------------------------------------

@router.post("/message", response_model=ChatResponse)
async def send_message(
    body: ChatMessageBody,
    current_user: Annotated[User, Depends(get_current_passenger)],
    db: AsyncSession = Depends(get_db),
):
    """Forward a passenger message to the Otuuse AI agent."""

    message = body.message.strip()

    if not message:
        raise HTTPException(
            status_code=400,
            detail="Message cannot be empty.",
        )

    response = await agent_service.process_message(
        user_id=current_user.id,
        user_message=message,
        db=db,
        user_name=current_user.name,
    )

    return ChatResponse(
        reply=response.message,
        intent=response.intent.value,
        ride_id=str(response.ride_id) if response.ride_id else None,
        delivery_id=(
            str(response.delivery_id)
            if response.delivery_id
            else None
        ),
        fare_ugx=response.fare_ugx,
        driver_name=response.driver_name,
        driver_phone=response.driver_phone,
        driver_plate=response.driver_plate,
    )


# ---------------------------------------------------------------------------
# Ride confirmation
# ---------------------------------------------------------------------------

@router.post("/confirm-ride")
async def confirm_ride(
    body: ConfirmRideBody,
    current_user: Annotated[User, Depends(get_current_passenger)],
    db: AsyncSession = Depends(get_db),
):
    """
    Passenger confirms or cancels a ride after the driver accepts.
    """

    if not body.ride_id:
        raise HTTPException(
            status_code=400,
            detail="ride_id is required.",
        )

    ride_id = parse_uuid(body.ride_id, "ride ID")

    result = await db.execute(
        select(Ride)
        .where(
            Ride.id == ride_id,
            Ride.passenger_id == current_user.id,
        )
        .with_for_update()
    )

    ride = result.scalar_one_or_none()

    if ride is None:
        raise HTTPException(
            status_code=404,
            detail="Ride not found.",
        )

    if ride.status != RideStatus.ACCEPTED:
        raise HTTPException(
            status_code=400,
            detail=(
                f"Cannot confirm or cancel this ride because "
                f"its current status is '{ride.status.value}'."
            ),
        )

    if not body.confirmed:
        await db.execute(
            update(Ride)
            .where(Ride.id == ride.id)
            .values(
                status=RideStatus.CANCELLED,
                cancellation_reason=(
                    "passenger_cancelled_after_driver_accepted"
                ),
                cancelled_at=datetime.now(timezone.utc),
            )
        )

        await db.commit()

        return {"message": "Ride cancelled."}

    await notification_service.notify_driver_passenger_confirmed(
        driver_user_id=ride.driver_id,
        ride_id=ride.id,
        db=db,
    )

    return {
        "ride_id": str(ride.id),
        "message": (
            "Confirmed! Your driver is heading to your pickup point."
        ),
    }


# ---------------------------------------------------------------------------
# Ride status
# ---------------------------------------------------------------------------

@router.get("/ride-status/{ride_id}")
async def get_ride_status(
    ride_id: str,
    current_user: Annotated[User, Depends(get_current_passenger)],
    db: AsyncSession = Depends(get_db),
):
    """Return ride status and assigned driver information."""

    ride_uuid = parse_uuid(ride_id, "ride ID")

    ride = await db.get(Ride, ride_uuid)

    if ride is None or ride.passenger_id != current_user.id:
        raise HTTPException(
            status_code=404,
            detail="Ride not found.",
        )

    response = {
        "status": ride.status.value,
        "fare_ugx": None,
        "distance_km": None,
        "driver_name": None,
        "driver_phone": None,
        "driver_plate": None,
    }

    driver_visible_statuses = {
        RideStatus.ACCEPTED,
        RideStatus.DRIVER_ARRIVING,
        RideStatus.IN_PROGRESS,
        RideStatus.COMPLETED,
        RideStatus.PAID,
    }

    if ride.status in driver_visible_statuses and ride.driver_id:
        driver_user = await db.get(User, ride.driver_id)

        profile_result = await db.execute(
            select(DriverProfile).where(
                DriverProfile.user_id == ride.driver_id
            )
        )

        driver_profile = profile_result.scalar_one_or_none()

        response.update({
            "fare_ugx": (
                ride.final_fare_ugx
                or ride.estimated_fare_ugx
            ),
            "distance_km": ride.estimated_distance_km,
            "driver_name": (
                driver_user.name if driver_user else "Your driver"
            ),
            "driver_phone": (
                driver_user.phone_number if driver_user else ""
            ),
            "driver_plate": (
                driver_profile.plate_number
                if driver_profile and driver_profile.plate_number
                else "—"
            ),
        })

    return response


# ---------------------------------------------------------------------------
# Delivery status
# ---------------------------------------------------------------------------


@router.get("/delivery-status/{delivery_id}")
async def get_delivery_status(
    delivery_id: str,
    current_user: Annotated[User, Depends(get_current_passenger)],
    db: AsyncSession = Depends(get_db),
):
    """Return delivery status and the complete passenger conversation."""

    delivery_uuid = parse_uuid(delivery_id, "delivery ID")

    delivery = await db.get(Delivery, delivery_uuid)

    if delivery is None or delivery.passenger_id != current_user.id:
        raise HTTPException(
            status_code=404,
            detail="Delivery not found.",
        )

    result = await db.execute(
        select(Message)
        .where(Message.delivery_id == delivery.id)
        .order_by(Message.created_at.asc(), Message.id.asc())
    )

    messages = result.scalars().all()

    latest_message = next(
        (
            message
            for message in reversed(messages)
            if message.role == MessageRole.AGENT
        ),
        None,
    )

    return {
        "status": delivery.status.value,
        "admin_reply": (
            latest_message.content if latest_message else None
        ),
        "replied_at": (
            latest_message.created_at.isoformat()
            if latest_message else None
        ),
        "passenger_photo_url": delivery.passenger_photo_url,
        "admin_photo_url": delivery.admin_photo_url,
        "messages": [
            {
                "role": message.role.value,
                "content": message.content,
                "created_at": message.created_at.isoformat(),
            }
            for message in messages
        ],
    }



# ---------------------------------------------------------------------------
# Passenger delivery photo upload
# ---------------------------------------------------------------------------

@router.post("/delivery/{delivery_id}/photo")
async def upload_delivery_photo(
    delivery_id: str,
    current_user: Annotated[User, Depends(get_current_passenger)],
    db: AsyncSession = Depends(get_db),
    file: UploadFile = File(...),
):
    """Upload a passenger's delivery item photograph."""

    delivery_uuid = parse_uuid(delivery_id, "delivery ID")

    delivery = await db.get(Delivery, delivery_uuid)

    if (
        delivery is None
        or delivery.passenger_id != current_user.id
    ):
        raise HTTPException(
            status_code=404,
            detail="Delivery not found.",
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
        ".webp",
    }

    if extension not in allowed_extensions:
        raise HTTPException(
            status_code=400,
            detail="Only JPG, PNG, or WebP images are accepted.",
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

    try:
        photo_url = await storage_service.upload_photo(
            content=content,
            filename=filename or f"photo{extension}",
            folder="delivery-passenger-photos",
        )

    except StorageError as exc:
        raise HTTPException(
            status_code=500,
            detail=f"Upload failed: {exc}",
        ) from exc

    await db.execute(
        update(Delivery)
        .where(Delivery.id == delivery.id)
        .values(passenger_photo_url=photo_url)
    )

    await db.commit()

    try:
        await notification_service.notify_admin_new_delivery(
            delivery_id=delivery.id,
            db=db,
        )
    except Exception:
        # The image has already been saved successfully.
        pass

    return {
        "url": photo_url,
        "message": "Photo uploaded successfully.",
    }


# ---------------------------------------------------------------------------
# Passenger payment confirmation
# ---------------------------------------------------------------------------

@router.post("/rides/{ride_id}/confirm-payment")
async def confirm_payment(
    ride_id: str,
    body: ConfirmPaymentBody,
    current_user: Annotated[User, Depends(get_current_passenger)],
    db: AsyncSession = Depends(get_db),
):
    """
    Record the passenger's payment method after ride completion.

    Commission deduction is handled by the ride completion service,
    not by this endpoint.
    """

    ride_uuid = parse_uuid(ride_id, "ride ID")

    result = await db.execute(
        select(Ride)
        .where(
            Ride.id == ride_uuid,
            Ride.passenger_id == current_user.id,
        )
        .with_for_update()
    )

    ride = result.scalar_one_or_none()

    if ride is None:
        raise HTTPException(
            status_code=404,
            detail="Ride not found.",
        )

    if ride.status not in (
        RideStatus.COMPLETED,
        RideStatus.PAID,
    ):
        raise HTTPException(
            status_code=400,
            detail=(
                f"Ride is {ride.status.value}; "
                "payment cannot be confirmed yet."
            ),
        )

    await db.execute(
        update(Ride)
        .where(Ride.id == ride.id)
        .values(payment_method=body.payment_method)
    )

    await db.commit()

    return {
        "message": "Payment confirmed. Thank you!",
        "payment_method": body.payment_method,
    }
