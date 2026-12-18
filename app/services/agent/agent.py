

import json
import re
from dataclasses import dataclass
from typing import Optional
from uuid import UUID

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.logging import get_logger
from app.models.models import (
    Message,
    MessageIntent,
    MessageRole,
    RideStatus,
)
from app.services.agent.context import ConversationContextService
from app.services.agent.llm_client import llm_client
from app.services.agent.system_prompt import build_system_prompt
from app.services import crud
from app.services.dispatch import dispatch_service
from app.services.geocoding import geocoding_service, GeocodingError
from app.services.routing import routing_service, RoutingError

logger = get_logger(__name__)


# ── Intent + Extraction Result ────────────────────────────────────────────────

@dataclass
class ExtractedData:
    intent: MessageIntent
    pickup_name: Optional[str] = None
    dropoff_name: Optional[str] = None
    delivery_item: Optional[str] = None
    delivery_from: Optional[str] = None
    delivery_to: Optional[str] = None
    is_urgent: bool = False
    missing_info: Optional[str] = None


@dataclass
class AgentResponse:
    message: str
    intent: MessageIntent
    ride_id: Optional[UUID] = None
    delivery_id: Optional[UUID] = None
    fare_ugx: Optional[int] = None
    driver_name: Optional[str] = None
    driver_phone: Optional[str] = None
    driver_plate: Optional[str] = None

    # Internal instruction used by process_message after committing.
    admin_notification: Optional[str] = None


# ── Agent ─────────────────────────────────────────────────────────────────────

class AgentService:

    def __init__(self):
        self.context_service = ConversationContextService()

    async def process_message(
        self,
        user_id: UUID,
        user_message: str,
        db: AsyncSession,
        user_name: str = "",
    ) -> AgentResponse:
        """
        Process a passenger message.

        Delivery messages are attached to the active delivery conversation.
        Admin notifications are sent only after the conversation is committed.
        """

        # 1. Load conversation history.
        history = await self.context_service.get_window(
            user_id=user_id,
            db=db,
        )

        # 2. Classify the message.
        extracted = await self._extract_intent_and_data(
            user_message=user_message,
            history=history,
        )

        logger.info(
            "agent_intent_classified",
            user_id=str(user_id),
            intent=extracted.intent.value,
        )

        # 3. Find an existing active delivery.
        active_delivery = await crud.get_active_delivery_for_passenger(
            user_id=user_id,
            db=db,
        )

        # Recognise short replies and negotiation messages in an
        # existing delivery conversation.
        delivery_followup = bool(
            re.search(
                r"\b("
                r"yes|yeah|yep|okay|ok|no|nope|"
                r"that is fine|that's fine|"
                r"that works|correct|exactly|"
                r"agreed|i agree|"
                r"reduce|lower|discount|"
                r"too expensive|cheaper|"
                r"pickup|pick up|drop.?off|"
                r"tomorrow|today|later|"
                r"send it|deliver it|"
                r"the price|your price|"
                r"change the location|"
                r"wrong location|right location"
                r")\b",
                user_message,
                re.IGNORECASE,
            )
        )

        if (
            active_delivery
            and delivery_followup
            and extracted.intent in (
                MessageIntent.GENERAL_QUESTION,
                MessageIntent.UNCLEAR,
                MessageIntent.GREETING,
            )
        ):
            extracted.intent = MessageIntent.DELIVERY_REQUEST

        # 4. Determine whether this message belongs to an active delivery.
        delivery_cancellation = bool(
            active_delivery
            and extracted.intent == MessageIntent.CANCELLATION
        )

        delivery_related = bool(
            active_delivery
            and extracted.intent in (
                MessageIntent.DELIVERY_REQUEST,
                MessageIntent.STATUS_INQUIRY,
                MessageIntent.CANCELLATION,
            )
        )

        delivery_id = (
            active_delivery.id
            if delivery_related
            else None
        )

        # 5. Save the passenger message before handling it.
        await crud.save_message(
            db=db,
            user_id=user_id,
            role=MessageRole.USER,
            content=user_message,
            intent=extracted.intent,
            delivery_id=delivery_id,
        )

        # 6. Handle delivery cancellation as an admin-mediated request.
        # The agent must not cancel a delivery without admin approval.
        if delivery_cancellation:
            response = AgentResponse(
                message=(
                    "I've forwarded your cancellation request to our team. "
                    "They will review it and confirm the next step."
                ),
                intent=MessageIntent.CANCELLATION,
                delivery_id=active_delivery.id,
                admin_notification="delivery_message",
            )

        else:
            # 7. Execute the appropriate handler.
            response = await self._handle_intent(
                extracted=extracted,
                user_id=user_id,
                user_message=user_message,
                history=history,
                db=db,
                user_name=user_name,
            )

        # 8. Preserve the existing delivery link.
        if response.delivery_id is None and delivery_id is not None:
            response.delivery_id = delivery_id

        # 9. Save the agent response.
        await crud.save_message(
            db=db,
            user_id=user_id,
            role=MessageRole.AGENT,
            content=response.message,
            intent=response.intent,
            ride_id=response.ride_id,
            delivery_id=response.delivery_id,
        )

        # 10. Commit messages and delivery changes before notifying admins.
        if response.admin_notification:
            await db.commit()

            try:
                from app.services.notifications import notification_service

                if response.admin_notification == "new_delivery":
                    await notification_service.notify_admin_new_delivery(
                        delivery_id=response.delivery_id,
                        db=db,
                    )

                elif response.admin_notification == "delivery_message":
                    await notification_service.notify_admin_delivery_message(
                        delivery_id=response.delivery_id,
                        db=db,
                    )

            except Exception:
                logger.exception(
                    "delivery_admin_notification_failed",
                    delivery_id=str(response.delivery_id),
                    notification_type=response.admin_notification,
                )

        return response

    # ── Pass 1: Intent Extraction ──────────────────────────────────────────────

    async def _extract_intent_and_data(
        self,
        user_message: str,
        history: list[dict],
    ) -> ExtractedData:
        """
        Ask the LLM to classify intent and extract structured data.
        Returns a JSON object.
        """

        extraction_prompt = """
        You are a data extraction engine for a transport platform in Kabale, Uganda.
        Analyze the user message and conversation history, then return ONLY a JSON object.

        Intents:
        - ride_request: user wants a boda boda ride
        - delivery_request: user wants to send a package or item
        - status_inquiry: user asking about their current ride or delivery
        - cancellation: user wants to cancel their ride or delivery
        - general_question: user asking about pricing, availability, etc.
        - greeting: hello, hi, good morning, etc.
        - unclear: cannot determine intent

        For ride_request extract: pickup_name, dropoff_name (null if not mentioned).
        For delivery_request extract: delivery_item, delivery_from, delivery_to, is_urgent (bool).

        If information is missing for ride_request or delivery_request, set missing_info to a
        short description of what is still needed.

        Return ONLY this JSON structure, nothing else:
        {
            "intent": "<intent>",
            "pickup_name": "<string or null>",
            "dropoff_name": "<string or null>",
            "delivery_item": "<string or null>",
            "delivery_from": "<string or null>",
            "delivery_to": "<string or null>",
            "is_urgent": false,
            "missing_info": "<string or null>"
        }
        """

        messages = history[-6:] + [
            {"role": "user", "content": user_message}
        ]

        try:
            raw = await llm_client.complete(
                system_prompt=extraction_prompt,
                messages=messages,
                max_tokens=300,
            )

            clean = re.sub(r"```(?:json)?|```", "", raw).strip()
            data = json.loads(clean)

            return ExtractedData(
                intent=MessageIntent(data.get("intent", "unclear")),
                pickup_name=data.get("pickup_name"),
                dropoff_name=data.get("dropoff_name"),
                delivery_item=data.get("delivery_item"),
                delivery_from=data.get("delivery_from"),
                delivery_to=data.get("delivery_to"),
                is_urgent=data.get("is_urgent", False),
                missing_info=data.get("missing_info"),
            )

        except (json.JSONDecodeError, ValueError, KeyError) as e:
            logger.error(
                "agent_extraction_failed",
                error=str(e),
                raw=raw if "raw" in locals() else "",
            )
            return ExtractedData(intent=MessageIntent.UNCLEAR)

    # ── Pass 2: Natural Language Response Generation ───────────────────────────

    async def _generate_response(
        self,
        history: list[dict],
        context_note: str,
        user_message: str,
        user_name: str = "",
    ) -> str:
        system_prompt = build_system_prompt(
            context_note=context_note,
            user_name=user_name,
        )

        messages = history[-settings.LLM_CONVERSATION_WINDOW:] + [
            {"role": "user", "content": user_message}
        ]

        return await llm_client.complete(
            system_prompt=system_prompt,
            messages=messages,
            max_tokens=settings.LLM_MAX_TOKENS,
        )

    # ── Intent Handlers ────────────────────────────────────────────────────────

    async def _handle_intent(
        self,
        extracted: ExtractedData,
        user_id: UUID,
        user_message: str,
        history: list[dict],
        db: AsyncSession,
        user_name: str = "",
    ) -> AgentResponse:

        handlers = {
            MessageIntent.RIDE_REQUEST: self._handle_ride_request,
            MessageIntent.DELIVERY_REQUEST: self._handle_delivery_request,
            MessageIntent.STATUS_INQUIRY: self._handle_status_inquiry,
            MessageIntent.CANCELLATION: self._handle_cancellation,
            MessageIntent.GENERAL_QUESTION: self._handle_general_question,
            MessageIntent.GREETING: self._handle_greeting,
            MessageIntent.UNCLEAR: self._handle_unclear,
        }

        handler = handlers.get(
            extracted.intent,
            self._handle_unclear,
        )

        return await handler(
            extracted=extracted,
            user_id=user_id,
            user_message=user_message,
            history=history,
            db=db,
            user_name=user_name,
        )

    async def _handle_ride_request(
        self,
        extracted: ExtractedData,
        user_id: UUID,
        user_message: str,
        history: list[dict],
        db: AsyncSession,
        user_name: str = "",
    ) -> AgentResponse:
        """
        Ride request flow:
        1. Validate pickup and destination.
        2. Geocode both locations.
        3. Calculate route and fare.
        4. Dispatch to an available driver.
        """

        if extracted.missing_info:
            return AgentResponse(
                message=(
                    f"To book a ride I need a bit more information: "
                    f"{extracted.missing_info}. Could you please share that?"
                ),
                intent=MessageIntent.RIDE_REQUEST,
            )

        if not extracted.pickup_name or not extracted.dropoff_name:
            return AgentResponse(
                message=(
                    "To book a ride, please tell me both where you are "
                    "and where you'd like to go."
                ),
                intent=MessageIntent.RIDE_REQUEST,
            )

        try:
            pickup_coords = await geocoding_service.geocode(
                extracted.pickup_name
            )
            dropoff_coords = await geocoding_service.geocode(
                extracted.dropoff_name
            )
        except GeocodingError:
            return AgentResponse(
                message=(
                    "Sorry, our location service is having trouble right now. "
                    "Please try again in a moment."
                ),
                intent=MessageIntent.RIDE_REQUEST,
            )

        if not pickup_coords:
            return AgentResponse(
                message=(
                    f"Sorry, I couldn't find \"{extracted.pickup_name}\" "
                    "on the map. Could you describe it differently "
                    "or mention a nearby landmark?"
                ),
                intent=MessageIntent.RIDE_REQUEST,
            )

        if not dropoff_coords:
            return AgentResponse(
                message=(
                    f"Sorry, I couldn't find \"{extracted.dropoff_name}\" "
                    "on the map. Could you describe it differently "
                    "or mention a nearby landmark?"
                ),
                intent=MessageIntent.RIDE_REQUEST,
            )

        try:
            route = await routing_service.get_route(
                from_lat=pickup_coords.latitude,
                from_lon=pickup_coords.longitude,
                to_lat=dropoff_coords.latitude,
                to_lon=dropoff_coords.longitude,
            )
        except RoutingError:
            return AgentResponse(
                message=(
                    "Sorry, we're having trouble calculating your route "
                    "right now. Please try again in a moment."
                ),
                intent=MessageIntent.RIDE_REQUEST,
            )

        # Operation hours (East Africa Time = UTC+3).
        from datetime import datetime as _dt
        from datetime import timezone as _tz
        from datetime import timedelta as _td

        eat_now = _dt.now(_tz.utc) + _td(hours=3)

        if not (
            settings.OPERATION_START_HOUR
            <= eat_now.hour
            < settings.OPERATION_END_HOUR
        ):
            return AgentResponse(
                message=(
                    f"Sorry, we're currently closed. Otuuse Transport operates "
                    f"from {settings.OPERATION_START_HOUR}:00am to "
                    f"{settings.OPERATION_END_HOUR}:00pm East Africa Time. "
                    "We'll be ready to serve you then!"
                ),
                intent=MessageIntent.RIDE_REQUEST,
            )

        from app.models.models import Ride as _Ride
        from app.models.models import RideStatus as _RS
        from app.services import crud as _crud
        from sqlalchemy import update as _update

        ride = await _crud.create_ride(
            db=db,
            passenger_id=user_id,
            pickup_name=extracted.pickup_name,
            dropoff_name=extracted.dropoff_name,
            pickup_lat=pickup_coords.latitude,
            pickup_lon=pickup_coords.longitude,
            dropoff_lat=dropoff_coords.latitude,
            dropoff_lon=dropoff_coords.longitude,
            estimated_distance_km=route.distance_km,
            estimated_duration_minutes=route.duration_minutes,
            estimated_fare_ugx=route.estimated_fare_ugx,
        )

        await db.commit()

        dispatched = await dispatch_service.dispatch_ride(
            ride_id=ride.id,
            db=db,
        )

        if not dispatched:
            from datetime import datetime as _dt2
            from datetime import timezone as _tz2

            await db.execute(
                _update(_Ride)
                .where(_Ride.id == ride.id)
                .values(
                    status=_RS.CANCELLED,
                    cancellation_reason="no_drivers_available",
                    cancelled_at=_dt2.now(_tz2.utc),
                )
            )
            await db.commit()

            logger.warning(
                "no_drivers_available_at_dispatch",
                pickup=extracted.pickup_name,
                user_id=str(user_id),
            )

            return AgentResponse(
                message=(
                    "Sorry, there are no drivers available near you right now. "
                    "Please try again in a few minutes."
                ),
                intent=MessageIntent.RIDE_REQUEST,
            )

        context_note = (
            "A driver has been found and notified. "
            "Tell the passenger warmly to hold on while the driver confirms. "
            "Keep it very brief - one sentence. "
            "Do NOT mention the fare or driver details yet."
        )

        reply = await self._generate_response(
            history=history,
            context_note=context_note,
            user_message=user_message,
            user_name=user_name,
        )

        return AgentResponse(
            message=reply,
            intent=MessageIntent.RIDE_REQUEST,
            ride_id=ride.id,
        )

    async def _handle_delivery_request(
        self,
        extracted: ExtractedData,
        user_id: UUID,
        user_message: str,
        history: list[dict],
        db: AsyncSession,
        user_name: str = "",
    ) -> AgentResponse:
        """
        Create a delivery ticket when the required details are available.

        Further messages are attached to the existing ticket and forwarded
        to the admin for review.
        """

        # Continue an existing delivery conversation.
        active_delivery = await crud.get_active_delivery_for_passenger(
            user_id=user_id,
            db=db,
        )

        if active_delivery:
            return AgentResponse(
                message=(
                    "I've added your message to your existing delivery request. "
                    "Our team will review it and get back to you."
                ),
                intent=MessageIntent.DELIVERY_REQUEST,
                delivery_id=active_delivery.id,
                admin_notification="delivery_message",
            )

        if extracted.missing_info:
            reply = await self._generate_response(
                history=history,
                context_note=(
                    f"User wants a delivery but we still need: "
                    f"{extracted.missing_info}. Ask politely."
                ),
                user_message=user_message,
                user_name=user_name,
            )

            return AgentResponse(
                message=reply,
                intent=MessageIntent.DELIVERY_REQUEST,
            )

        if not all(
            [
                extracted.delivery_item,
                extracted.delivery_from,
                extracted.delivery_to,
            ]
        ):
            missing = []

            if not extracted.delivery_item:
                missing.append("what you'd like delivered")

            if not extracted.delivery_from:
                missing.append("where we should pick it up from")

            if not extracted.delivery_to:
                missing.append("where it needs to go")

            missing_str = " and ".join(missing)

            return AgentResponse(
                message=(
                    "I'd be happy to arrange that delivery for you! "
                    f"Could you please tell me {missing_str}?"
                ),
                intent=MessageIntent.DELIVERY_REQUEST,
            )

        # Create the delivery ticket.
        delivery = await crud.create_delivery(
            db=db,
            passenger_id=user_id,
            pickup_name=extracted.delivery_from,
            dropoff_name=extracted.delivery_to,
            item_description=extracted.delivery_item,
            is_urgent=extracted.is_urgent,
        )

        # Attach earlier delivery-detail messages to the new ticket.
        await db.execute(
            update(Message)
            .where(
                Message.user_id == user_id,
                Message.intent == MessageIntent.DELIVERY_REQUEST,
                Message.delivery_id.is_(None),
            )
            .values(delivery_id=delivery.id)
        )

        context_note = (
            f"Delivery ticket created (ID: {delivery.id}). "
            f"Item: {extracted.delivery_item}. "
            f"From: {extracted.delivery_from} to {extracted.delivery_to}. "
            f"Urgent: {extracted.is_urgent}. "
            "Tell the user we have received their delivery request and "
            "our team will review it and get back to them shortly with "
            "pricing and availability. "
            "Do NOT mention ticket IDs or internal references."
        )

        reply = await self._generate_response(
            history=history,
            context_note=context_note,
            user_message=user_message,
            user_name=user_name,
        )

        return AgentResponse(
            message=reply,
            intent=MessageIntent.DELIVERY_REQUEST,
            delivery_id=delivery.id,
            admin_notification="new_delivery",
        )

    async def _handle_status_inquiry(
        self,
        extracted: ExtractedData,
        user_id: UUID,
        user_message: str,
        history: list[dict],
        db: AsyncSession,
        user_name: str = "",
    ) -> AgentResponse:
        """Check the user's most recent active ride or delivery."""

        active_ride = await crud.get_active_ride_for_passenger(
            user_id=user_id,
            db=db,
        )

        if active_ride:
            status_map = {
                RideStatus.MATCHED:
                    "Your driver has been assigned and is on their way.",
                RideStatus.ACCEPTED:
                    "Your driver has accepted the ride and is heading to you.",
                RideStatus.DRIVER_ARRIVING:
                    "Your driver has arrived at the pickup point.",
                RideStatus.IN_PROGRESS:
                    "Your ride is currently in progress.",
            }

            status_text = status_map.get(
                active_ride.status,
                f"Status: {active_ride.status.value}",
            )

            context_note = (
                f"Active ride found. Route: {active_ride.pickup_name} "
                f"to {active_ride.dropoff_name}. "
                f"Current status: {status_text}. "
                f"Fare: {active_ride.estimated_fare_ugx:,} UGX. "
                "Share this status naturally and reassuringly."
            )

        else:
            active_delivery = await crud.get_active_delivery_for_passenger(
                user_id=user_id,
                db=db,
            )

            if active_delivery:
                context_note = (
                    f"Active delivery found. "
                    f"Status: {active_delivery.status.value}. "
                    f"Item: {active_delivery.item_description}. "
                    "Tell the user their delivery is being processed "
                    "and our team will update them soon."
                )
            else:
                context_note = (
                    "No active rides or deliveries found for this user. "
                    "Let them know they have no active bookings."
                )

        reply = await self._generate_response(
            history=history,
            context_note=context_note,
            user_message=user_message,
            user_name=user_name,
        )

        return AgentResponse(
            message=reply,
            intent=MessageIntent.STATUS_INQUIRY,
        )

    async def _handle_cancellation(
        self,
        extracted: ExtractedData,
        user_id: UUID,
        user_message: str,
        history: list[dict],
        db: AsyncSession,
        user_name: str = "",
    ) -> AgentResponse:

        active_ride = await crud.get_active_ride_for_passenger(
            user_id=user_id,
            db=db,
        )

        if active_ride and active_ride.status in [
            RideStatus.REQUESTED,
            RideStatus.MATCHED,
        ]:
            await crud.cancel_ride(
                db=db,
                ride_id=active_ride.id,
                reason="Cancelled by passenger via chat",
            )

            if active_ride.driver_id:
                from app.services.notifications import notification_service

                await notification_service.notify_driver_ride_cancelled(
                    driver_id=active_ride.driver_id,
                    db=db,
                )

            context_note = (
                "Ride has been cancelled successfully. "
                "Confirm this to the user and offer to help them "
                "request a new one."
            )

        elif active_ride and active_ride.status in [
            RideStatus.DRIVER_ARRIVING,
            RideStatus.IN_PROGRESS,
        ]:
            context_note = (
                "The ride cannot be cancelled because the driver has "
                "already arrived or the ride is in progress. Explain "
                "this politely and advise the user to speak with "
                "the driver directly."
            )

        else:
            context_note = (
                "No active ride found to cancel. Let the user know "
                "they have no active booking to cancel."
            )

        reply = await self._generate_response(
            history=history,
            context_note=context_note,
            user_message=user_message,
            user_name=user_name,
        )

        return AgentResponse(
            message=reply,
            intent=MessageIntent.CANCELLATION,
        )

    async def _handle_general_question(
        self,
        extracted: ExtractedData,
        user_id: UUID,
        user_message: str,
        history: list[dict],
        db: AsyncSession,
        user_name: str = "",
    ) -> AgentResponse:

        context_note = (
            "User has a general question about the platform. "
            "Platform info: We offer boda boda rides and delivery services "
            "in Kabale. Pricing is dynamic based on distance. "
            "Payment is via in-app wallet (MTN MoMo or Airtel Money). "
            "Answer helpfully based on what was asked. "
            "Do not claim that the platform operates 24/7 unless confirmed."
        )

        reply = await self._generate_response(
            history=history,
            context_note=context_note,
            user_message=user_message,
            user_name=user_name,
        )

        return AgentResponse(
            message=reply,
            intent=MessageIntent.GENERAL_QUESTION,
        )

    async def _handle_greeting(
        self,
        extracted: ExtractedData,
        user_id: UUID,
        user_message: str,
        history: list[dict],
        db: AsyncSession,
        user_name: str = "",
    ) -> AgentResponse:

        user = await crud.get_user_by_id(
            user_id=user_id,
            db=db,
        )

        first_name = (
            user.name.split()[0]
            if user and user.name
            else "there"
        )

        context_note = (
            f"User is greeting. Their name is {first_name}. "
            "Greet them warmly by first name and briefly let them know "
            "you can help them get a boda ride or arrange a delivery. "
            "Keep it short - one or two sentences."
        )

        reply = await self._generate_response(
            history=history,
            context_note=context_note,
            user_message=user_message,
            user_name=user_name,
        )

        return AgentResponse(
            message=reply,
            intent=MessageIntent.GREETING,
        )

    async def _handle_unclear(
        self,
        extracted: ExtractedData,
        user_id: UUID,
        user_message: str,
        history: list[dict],
        db: AsyncSession,
        user_name: str = "",
    ) -> AgentResponse:

        context_note = (
            "The user's message is unclear. "
            "Politely ask them to clarify whether they need a boda ride "
            "or a delivery service. Keep it brief and friendly."
        )

        reply = await self._generate_response(
            history=history,
            context_note=context_note,
            user_message=user_message,
            user_name=user_name,
        )

        return AgentResponse(
            message=reply,
            intent=MessageIntent.UNCLEAR,
        )

    async def _handle_destination_change(
        self,
        extracted: ExtractedData,
        user_id: UUID,
        user_message: str,
        history: list[dict],
        db: AsyncSession,
        user_name: str = "",
    ) -> AgentResponse:
        """
        Mid-ride destination change.
        Recalculates fare from driver's current GPS to the new destination.
        Updates ride record and notifies driver.
        """

        from app.services.crud import get_active_ride_for_passenger
        from app.models.models import DriverProfile, Ride
        from sqlalchemy import select as _sel
        from sqlalchemy import update as _upd

        ride = await get_active_ride_for_passenger(
            user_id=user_id,
            db=db,
        )

        if not ride or ride.status.value not in (
            "accepted",
            "driver_arriving",
            "in_progress",
        ):
            return AgentResponse(
                message=(
                    "You don't have an active ride right now "
                    "to change the destination for."
                ),
                intent=MessageIntent.DESTINATION_CHANGE,
            )

        new_destination = extracted.dropoff_name

        if not new_destination:
            return AgentResponse(
                message=(
                    "Where would you like to go instead? "
                    "Please tell me the new destination."
                ),
                intent=MessageIntent.DESTINATION_CHANGE,
            )

        # Get driver's current GPS location.
        dp_result = await db.execute(
            _sel(DriverProfile).where(
                DriverProfile.user_id == ride.driver_id
            )
        )

        dp = dp_result.scalar_one_or_none()

        if dp and dp.current_location is not None:
            try:
                from geoalchemy2.shape import to_shape

                shape = to_shape(dp.current_location)
                current_lat, current_lon = shape.y, shape.x

            except Exception:
                current_lat = ride.pickup_lat
                current_lon = ride.pickup_lon

        else:
            current_lat = ride.pickup_lat
            current_lon = ride.pickup_lon

        # Geocode the new destination.
        try:
            new_dropoff = await geocoding_service.geocode(
                new_destination
            )
        except Exception:
            new_dropoff = None

        if not new_dropoff:
            return AgentResponse(
                message=(
                    f"Sorry, I couldn't find \"{new_destination}\" "
                    "on the map. Try describing it differently."
                ),
                intent=MessageIntent.DESTINATION_CHANGE,
            )

        # Calculate the new route.
        try:
            new_route = await routing_service.get_route(
                from_lat=current_lat,
                from_lon=current_lon,
                to_lat=new_dropoff.latitude,
                to_lon=new_dropoff.longitude,
            )
        except Exception:
            return AgentResponse(
                message=(
                    "Sorry, I couldn't calculate the route to that "
                    "location. Please try again."
                ),
                intent=MessageIntent.DESTINATION_CHANGE,
            )

        # Update ride destination and fare.
        await db.execute(
            _upd(Ride)
            .where(Ride.id == ride.id)
            .values(
                dropoff_name=new_destination,
                dropoff_lat=new_dropoff.latitude,
                dropoff_lon=new_dropoff.longitude,
                estimated_fare_ugx=new_route.estimated_fare_ugx,
                estimated_distance_km=new_route.distance_km,
                estimated_duration_minutes=new_route.duration_minutes,
            )
        )

        await db.commit()

        # Notify the driver.
        try:
            from app.services.notifications import notification_service
            from app.models.models import PushToken

            tokens_result = await db.execute(
                _sel(PushToken.fcm_token).where(
                    PushToken.user_id == ride.driver_id,
                    PushToken.is_active.is_(True),
                )
            )

            tokens = [
                row[0]
                for row in tokens_result.all()
            ]

            if tokens:
                await notification_service._send(
                    tokens=tokens,
                    title="Destination Changed",
                    body=f"New destination: {new_destination}",
                    data={
                        "type": "destination_changed",
                        "ride_id": str(ride.id),
                    },
                )

        except Exception:
            logger.exception(
                "destination_change_driver_notification_failed",
                ride_id=str(ride.id),
            )

        return AgentResponse(
            message=(
                f"Done! Your new destination is {new_destination}. "
                f"Updated fare: {new_route.estimated_fare_ugx:,} UGX "
                f"({new_route.distance_km}km, "
                f"~{round(new_route.duration_minutes)} min). "
                "Your driver has been notified."
            ),
            intent=MessageIntent.DESTINATION_CHANGE,
        )


# ── Singleton ─────────────────────────────────────────────────────────────────

agent_service = AgentService()
