


"""
app/services/payment.py
------------------------
MarzPay payment integration for the Kabale Transport Platform (Otuuse).
"""

import base64
import hashlib
import hmac
import json
import re
import uuid
from datetime import datetime, timezone
from typing import Optional
from uuid import UUID

import httpx
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.logging import get_logger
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

logger = get_logger(__name__)

UG_PHONE_REGEX = re.compile(r"^\+256[73]\d{8}$")


class PaymentError(Exception):
    """Raised when a payment operation cannot be completed safely."""


def normalize_ug_phone(raw_phone: str) -> str:
    """Normalize a Ugandan mobile number to E.164 format."""

    if not raw_phone or not raw_phone.strip():
        raise PaymentError("A mobile money phone number is required.")

    cleaned = re.sub(r"[\s\-()]", "", raw_phone.strip())

    if cleaned.startswith("0") and len(cleaned) == 10:
        cleaned = "+256" + cleaned[1:]
    elif cleaned.startswith("256") and len(cleaned) == 12:
        cleaned = "+" + cleaned

    if not UG_PHONE_REGEX.fullmatch(cleaned):
        raise PaymentError(
            "Invalid Ugandan mobile money number. "
            "Use +2567XXXXXXXX, +2563XXXXXXXX, "
            "07XXXXXXXX or 03XXXXXXXX."
        )

    return cleaned


class MarzPayService:
    def __init__(self):
        self.base_url = settings.MARZPAY_BASE_URL.rstrip("/")
        self.api_key = settings.MARZPAY_API_KEY
        self.api_secret = settings.MARZPAY_API_SECRET
        self.webhook_secret = settings.MARZPAY_WEBHOOK_SECRET

    # ------------------------------------------------------------------
    # Authentication and response helpers
    # ------------------------------------------------------------------

    def _auth_headers(self) -> dict:
        """Build MarzPay Basic Authentication headers."""

        if not self.api_key or not self.api_secret:
            raise PaymentError(
                "MarzPay API credentials are not configured."
            )

        token = base64.b64encode(
            f"{self.api_key}:{self.api_secret}".encode("utf-8")
        ).decode("utf-8")

        return {
            "Authorization": f"Basic {token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

    @staticmethod
    def _extract_transaction(response_data: dict) -> dict:
        """Extract a transaction from supported MarzPay response envelopes."""

        if not isinstance(response_data, dict):
            return {}

        data = response_data.get("data", response_data)

        if not isinstance(data, dict):
            return {}

        transaction = data.get("transaction", data)

        return transaction if isinstance(transaction, dict) else {}

    @staticmethod
    def _extract_amount(transaction_data: dict) -> Optional[int]:
        amount = transaction_data.get("amount")

        if isinstance(amount, dict):
            raw_amount = amount.get("raw")
        else:
            raw_amount = amount

        if raw_amount is None:
            return None

        try:
            # Do not silently accept fractional amounts.
            parsed = int(raw_amount)
            if str(raw_amount).strip() != str(parsed):
                return None
            return parsed
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _extract_currency(transaction_data: dict) -> Optional[str]:
        amount = transaction_data.get("amount")

        if isinstance(amount, dict):
            currency = amount.get("currency")
            return str(currency).upper() if currency else None

        return None

    @staticmethod
    def _extract_webhook_transaction(payload: dict) -> tuple:
        """
        Support both:
          {"event_type": "...", "transaction": {...}}
        and:
          {"event_type": "...", "data": {"transaction": {...}}}
        """

        data = payload.get("data", payload)

        if not isinstance(data, dict):
            return {}, ""

        transaction_data = data.get("transaction", data)

        if not isinstance(transaction_data, dict):
            return {}, ""

        event_type = str(
            payload.get("event_type")
            or data.get("event_type")
            or ""
        ).lower()

        return transaction_data, event_type

    # ------------------------------------------------------------------
    # Webhook signature verification
    # ------------------------------------------------------------------

    def verify_webhook_signature(
        self,
        raw_body: bytes,
        timestamp: Optional[str],
        signature_header: Optional[str],
    ) -> bool:
        """
        Verify MarzPay HMAC-SHA256 webhook signatures.

        Signed content:
            timestamp + "." + raw_body

        Header:
            v1=<64-character-hex-digest>
        """

        if not self.webhook_secret:
            logger.error("marzpay_webhook_secret_not_configured")
            return False

        if not timestamp or not signature_header:
            return False

        timestamp = timestamp.strip()
        signature_header = signature_header.strip()

        if not signature_header.startswith("v1="):
            return False

        provided_signature = signature_header[3:]

        if not re.fullmatch(r"[a-fA-F0-9]{64}", provided_signature):
            return False

        signed_payload = timestamp.encode("utf-8") + b"." + raw_body

        expected_signature = hmac.new(
            self.webhook_secret.encode("utf-8"),
            signed_payload,
            hashlib.sha256,
        ).hexdigest()

        return hmac.compare_digest(
            expected_signature,
            provided_signature.lower(),
        )

    # ------------------------------------------------------------------
    # 1. Wallet top-up
    # ------------------------------------------------------------------

    async def initiate_wallet_topup(
        self,
        user: User,
        amount_ugx: int,
        db: AsyncSession,
        phone_number: Optional[str] = None,
    ) -> dict:
        """Initiate a Mobile Money wallet top-up through MarzPay."""

        if isinstance(amount_ugx, bool) or not isinstance(amount_ugx, int):
            raise PaymentError("The top-up amount must be a whole number.")

        if amount_ugx < 1000 or amount_ugx > 5_000_000:
            raise PaymentError(
                "Top-up amount must be between "
                "1,000 UGX and 5,000,000 UGX."
            )

        target_phone = normalize_ug_phone(
            phone_number or user.phone_number
        )

        # Validate credentials before creating a database transaction.
        headers = self._auth_headers()

        reference = str(uuid.uuid4())

        transaction = Transaction(
            id=uuid.UUID(reference),
            user_id=user.id,
            type=TransactionType.WALLET_TOPUP,
            status=TransactionStatus.PENDING,
            amount_ugx=amount_ugx,
            pesapal_order_id=reference,
            description=(
                f"Wallet top-up of {amount_ugx:,} UGX "
                f"via {target_phone}"
            ),
        )

        db.add(transaction)
        await db.commit()

        payload = {
            "amount": amount_ugx,
            "phone_number": target_phone,
            "country": "UG",
            "reference": reference,
            "description": f"Otuuse Wallet Top-up ({user.name})",
        }

        if settings.MARZPAY_CALLBACK_URL:
            payload["callback_url"] = settings.MARZPAY_CALLBACK_URL

        try:
            async with httpx.AsyncClient(timeout=25.0) as client:
                response = await client.post(
                    f"{self.base_url}/collect-money",
                    json=payload,
                    headers=headers,
                )
                response.raise_for_status()
                response_data = response.json()

            marz_transaction = self._extract_transaction(response_data)
            provider_uuid = str(marz_transaction.get("uuid") or "")

            if provider_uuid:
                await db.execute(
                    update(Transaction)
                    .where(Transaction.id == transaction.id)
                    .values(pesapal_tracking_id=provider_uuid)
                )
                await db.commit()

            logger.info(
                "marzpay_topup_initiated",
                user_id=str(user.id),
                amount_ugx=amount_ugx,
                reference=reference,
            )

            return {
                "status": "pending",
                "reference": reference,
                "transaction_uuid": provider_uuid or None,
                "amount_ugx": amount_ugx,
                "phone_number": target_phone,
                "message": (
                    "Approve the Mobile Money PIN prompt on your "
                    "phone to complete the top-up."
                ),
            }

        except httpx.HTTPStatusError as exc:
            status_code = exc.response.status_code

            logger.error(
                "marzpay_collect_http_error",
                status=status_code,
                body=exc.response.text[:1000],
                reference=reference,
            )

            if 400 <= status_code < 500:
                await db.execute(
                    update(Transaction)
                    .where(Transaction.id == transaction.id)
                    .values(status=TransactionStatus.FAILED)
                )
                await db.commit()

                raise PaymentError(
                    "MarzPay rejected the payment request. "
                    "Check the phone number and payment details."
                ) from exc

            # A server error may occur after the provider has accepted
            # the request. Do not mark this transaction as failed.
            raise PaymentError(
                "MarzPay could not confirm the request. "
                "The transaction remains pending. Check its status "
                "before attempting another top-up."
            ) from exc

        except (httpx.RequestError, ValueError) as exc:
            logger.error(
                "marzpay_collect_uncertain_error",
                error=str(exc),
                reference=reference,
            )

            # A timeout or malformed response does not prove that the
            # provider failed to receive the request.
            raise PaymentError(
                "The payment request could not be confirmed. "
                "Your transaction remains pending. Check its status "
                "before trying again."
            ) from exc

    # ------------------------------------------------------------------
    # 2. Provider transaction verification
    # ------------------------------------------------------------------

    async def _fetch_marzpay_transaction(self, tx_uuid: str) -> dict:
        """Fetch a transaction directly from MarzPay."""

        headers = self._auth_headers()

        async with httpx.AsyncClient(timeout=15.0) as client:
            response = await client.get(
                f"{self.base_url}/transactions/{tx_uuid}",
                headers=headers,
            )
            response.raise_for_status()
            return response.json()

    # ------------------------------------------------------------------
    # 3. Webhook processing
    # ------------------------------------------------------------------

    async def process_webhook_event(
        self,
        payload: dict,
        db: AsyncSession,
    ) -> dict:
        """
        Process a signed MarzPay callback.

        Wallet changes only occur after validating:
        - Event type and final provider status.
        - Local transaction reference.
        - Provider UUID, when supplied.
        - Transaction amount and currency.
        - Pending transaction state.
        """

        if not isinstance(payload, dict):
            return {"status": "ignored", "reason": "invalid_payload"}

        transaction_data, event_type = (
            self._extract_webhook_transaction(payload)
        )

        if not transaction_data:
            return {
                "status": "ignored",
                "reason": "missing_transaction",
            }

        reference = (
            transaction_data.get("reference")
            or payload.get("reference")
        )

        provider_uuid = (
            transaction_data.get("uuid")
            or payload.get("uuid")
        )

        raw_status = str(
            transaction_data.get("status") or ""
        ).lower()

        if not reference and not provider_uuid:
            return {
                "status": "ignored",
                "reason": "missing_reference",
            }

        if not event_type:
            return {
                "status": "ignored",
                "reason": "missing_event_type",
            }

        # Verify the provider transaction when a UUID is supplied.
        if provider_uuid:
            try:
                verified_response = await self._fetch_marzpay_transaction(
                    str(provider_uuid)
                )

                verified_transaction = self._extract_transaction(
                    verified_response
                )

                if not verified_transaction:
                    raise PaymentError(
                        "MarzPay returned an invalid transaction response."
                    )

                verified_uuid = verified_transaction.get("uuid")
                verified_reference = verified_transaction.get("reference")

                if (
                    verified_uuid
                    and str(verified_uuid) != str(provider_uuid)
                ):
                    return {
                        "status": "rejected",
                        "reason": "provider_uuid_mismatch",
                    }

                if not verified_reference:
                    return {
                        "status": "rejected",
                        "reason": "provider_reference_missing",
                    }

                if (
                    reference
                    and str(reference) != str(verified_reference)
                ):
                    logger.error(
                        "marzpay_reference_mismatch",
                        callback_reference=str(reference),
                        provider_reference=str(verified_reference),
                    )
                    return {
                        "status": "rejected",
                        "reason": "reference_mismatch",
                    }

                reference = str(verified_reference)
                transaction_data = verified_transaction
                raw_status = str(
                    transaction_data.get("status") or ""
                ).lower()

            except httpx.HTTPError as exc:
                logger.error(
                    "marzpay_verify_call_failed",
                    uuid=str(provider_uuid),
                    error=str(exc),
                )
                raise PaymentError(
                    "Could not verify the transaction with MarzPay. "
                    "The callback can be retried."
                ) from exc

        # Find the local transaction.
        query = select(Transaction)

        if reference:
            query = query.where(
                Transaction.pesapal_order_id == str(reference)
            )
        else:
            query = query.where(
                Transaction.pesapal_tracking_id == str(provider_uuid)
            )

        result = await db.execute(query.with_for_update())
        transaction = result.scalar_one_or_none()

        if transaction is None:
            logger.warning(
                "marzpay_transaction_not_found",
                reference=str(reference) if reference else None,
                provider_uuid=str(provider_uuid) if provider_uuid else None,
            )
            return {
                "status": "ignored",
                "reason": "transaction_not_found",
            }

        # Check UUID consistency before returning an idempotent response.
        stored_provider_uuid = transaction.pesapal_tracking_id

        if (
            stored_provider_uuid
            and provider_uuid
            and str(stored_provider_uuid) != str(provider_uuid)
        ):
            logger.error(
                "marzpay_provider_uuid_mismatch",
                transaction_id=str(transaction.id),
            )
            return {
                "status": "rejected",
                "reason": "provider_uuid_mismatch",
            }

        # Idempotency: a completed or failed transaction cannot be
        # processed again by a duplicate callback.
        if transaction.status != TransactionStatus.PENDING:
            return {
                "status": "already_processed",
                "transaction_id": str(transaction.id),
            }

        if transaction.type == TransactionType.WALLET_TOPUP:
            expected_events = {
                "collection.completed": "completed",
                "collection.failed": "failed",
                "collection.cancelled": "cancelled",
            }
        elif transaction.type == TransactionType.WITHDRAWAL:
            expected_events = {
                "disbursement.completed": "completed",
                "disbursement.failed": "failed",
                "disbursement.cancelled": "cancelled",
            }
        else:
            return {
                "status": "ignored",
                "reason": "unsupported_transaction_type",
            }

        expected_status = expected_events.get(event_type)

        if expected_status is None or raw_status != expected_status:
            logger.warning(
                "marzpay_event_status_mismatch",
                event_type=event_type,
                transaction_status=raw_status,
                transaction_id=str(transaction.id),
            )
            return {
                "status": "rejected",
                "reason": "event_status_mismatch",
            }

        # Validate amount and currency before changing any wallet.
        provider_amount = self._extract_amount(transaction_data)
        provider_currency = self._extract_currency(transaction_data)

        if provider_amount is None or provider_currency is None:
            logger.error(
                "marzpay_missing_amount_or_currency",
                transaction_id=str(transaction.id),
            )
            return {
                "status": "rejected",
                "reason": "missing_amount_or_currency",
            }

        if provider_amount != transaction.amount_ugx:
            logger.error(
                "marzpay_amount_mismatch",
                expected=transaction.amount_ugx,
                received=provider_amount,
                transaction_id=str(transaction.id),
            )
            return {
                "status": "rejected",
                "reason": "amount_mismatch",
            }

        if provider_currency != "UGX":
            logger.error(
                "marzpay_currency_mismatch",
                currency=provider_currency,
                transaction_id=str(transaction.id),
            )
            return {
                "status": "rejected",
                "reason": "currency_mismatch",
            }

        now = datetime.now(timezone.utc)

        # --------------------------------------------------------------
        # Successful wallet top-up
        # --------------------------------------------------------------

        if transaction.type == TransactionType.WALLET_TOPUP:

            if raw_status == "completed":
                user_result = await db.execute(
                    select(User)
                    .where(User.id == transaction.user_id)
                    .with_for_update()
                )
                user = user_result.scalar_one_or_none()

                if user is None:
                    raise PaymentError(
                        "The wallet owner could not be found."
                    )

                new_balance = (
                    user.wallet_balance_ugx + transaction.amount_ugx
                )

                await db.execute(
                    update(User)
                    .where(User.id == user.id)
                    .values(wallet_balance_ugx=new_balance)
                )

                await db.execute(
                    update(Transaction)
                    .where(Transaction.id == transaction.id)
                    .values(
                        status=TransactionStatus.COMPLETED,
                        pesapal_tracking_id=(
                            str(provider_uuid)
                            if provider_uuid
                            else transaction.pesapal_tracking_id
                        ),
                        balance_after_ugx=new_balance,
                        settled_at=now,
                    )
                )

                if new_balance >= settings.DRIVER_MIN_WALLET_UGX:
                    await db.execute(
                        update(DriverProfile)
                        .where(DriverProfile.user_id == user.id)
                        .values(availability=DriverAvailability.ONLINE)
                    )

                # Wallet credit and transaction settlement are atomic.
                await db.commit()

                logger.info(
                    "marzpay_topup_credited",
                    user_id=str(user.id),
                    amount_ugx=transaction.amount_ugx,
                    new_balance=new_balance,
                )

                # Notifications must not reverse a completed payment.
                try:
                    from app.services.notifications import (
                        notification_service,
                    )

                    await notification_service.notify_passenger_wallet_credited(
                        user_id=user.id,
                        amount_ugx=transaction.amount_ugx,
                        db=db,
                    )
                except Exception as exc:
                    logger.error(
                        "wallet_credit_notification_failed",
                        user_id=str(user.id),
                        error=str(exc),
                    )

                return {
                    "status": "credited",
                    "new_balance_ugx": new_balance,
                }

            if raw_status in ("failed", "cancelled"):
                await db.execute(
                    update(Transaction)
                    .where(Transaction.id == transaction.id)
                    .values(
                        status=TransactionStatus.FAILED,
                        settled_at=now,
                    )
                )
                await db.commit()
                return {"status": "marked_failed"}

        # --------------------------------------------------------------
        # Withdrawal settlement and refund
        # --------------------------------------------------------------

        elif transaction.type == TransactionType.WITHDRAWAL:

            if raw_status == "completed":
                await db.execute(
                    update(Transaction)
                    .where(Transaction.id == transaction.id)
                    .values(
                        status=TransactionStatus.COMPLETED,
                        pesapal_tracking_id=(
                            str(provider_uuid)
                            if provider_uuid
                            else transaction.pesapal_tracking_id
                        ),
                        settled_at=now,
                    )
                )
                await db.commit()

                logger.info(
                    "marzpay_withdrawal_settled",
                    transaction_id=str(transaction.id),
                    user_id=str(transaction.user_id),
                )
                return {"status": "withdrawal_completed"}

            if raw_status in ("failed", "cancelled"):
                user_result = await db.execute(
                    select(User)
                    .where(User.id == transaction.user_id)
                    .with_for_update()
                )
                user = user_result.scalar_one_or_none()

                if user is None:
                    raise PaymentError(
                        "The withdrawal owner could not be found."
                    )

                refunded_balance = (
                    user.wallet_balance_ugx + transaction.amount_ugx
                )

                await db.execute(
                    update(User)
                    .where(User.id == user.id)
                    .values(wallet_balance_ugx=refunded_balance)
                )

                await db.execute(
                    update(Transaction)
                    .where(Transaction.id == transaction.id)
                    .values(
                        status=TransactionStatus.FAILED,
                        balance_after_ugx=refunded_balance,
                        settled_at=now,
                    )
                )

                await db.commit()

                logger.warning(
                    "marzpay_withdrawal_refunded",
                    user_id=str(user.id),
                    amount_ugx=transaction.amount_ugx,
                    refunded_balance=refunded_balance,
                )

                return {
                    "status": "withdrawal_failed_and_refunded",
                    "new_balance_ugx": refunded_balance,
                }

        return {"status": "pending"}

    # ------------------------------------------------------------------
    # 4. Ride commission deduction
    # ------------------------------------------------------------------


    async def process_commission_deduction(
        self,
        ride_id: UUID,
        db: AsyncSession,
    ) -> None:
        """
        Settle platform commission atomically.

        The driver is debited and the platform administrator credited
        in the same database transaction. A ride is marked PAID only
        after both wallet operations can be completed.
        """

        ride_result = await db.execute(
            select(Ride)
            .where(Ride.id == ride_id)
            .with_for_update()
        )
        ride = ride_result.scalar_one_or_none()

        if ride is None:
            raise PaymentError(f"Ride {ride_id} not found.")

        if ride.status == RideStatus.PAID:
            return

        if ride.status != RideStatus.COMPLETED:
            raise PaymentError(
                "Commission can only be settled for a completed ride."
            )

        final_fare = (
            ride.final_fare_ugx
            or ride.estimated_fare_ugx
            or 0
        )

        if final_fare <= 0:
            raise PaymentError("Invalid ride fare.")

        commission_percent = settings.PRICING_COMMISSION_PERCENT

        if not 0 <= commission_percent <= 100:
            raise PaymentError("Invalid commission percentage.")

        calculated_commission = int(
            final_fare * commission_percent / 100
        )

        # Preserve the commission already recorded at completion.
        if (
            ride.commission_ugx is not None
            and ride.commission_ugx != calculated_commission
        ):
            raise PaymentError(
                "Recorded commission does not match configured "
                "commission calculation."
            )

        commission = calculated_commission
        driver_earnings = final_fare - commission

        driver_result = await db.execute(
            select(User)
            .where(User.id == ride.driver_id)
            .with_for_update()
        )
        driver = driver_result.scalar_one_or_none()

        if driver is None:
            raise PaymentError("Ride driver account not found.")

        # Resolve and lock the platform account BEFORE debiting driver.
        admin_user = None

        if commission > 0:
            admin_phone = settings.PLATFORM_ADMIN_PHONE

            if not admin_phone:
                raise PaymentError(
                    "Platform administrator account is not configured. "
                    "Commission settlement cannot proceed."
                )

            admin_result = await db.execute(
                select(User)
                .where(User.phone_number == admin_phone)
                .with_for_update()
            )
            admin_user = admin_result.scalar_one_or_none()

            if admin_user is None:
                raise PaymentError(
                    "Platform administrator account was not found. "
                    "Commission settlement cannot proceed."
                )

            if admin_user.id == driver.id:
                raise PaymentError(
                    "Platform administrator cannot be the ride driver."
                )

        if driver.wallet_balance_ugx < commission:
            raise PaymentError(
                "Driver wallet has insufficient funds for commission."
            )

        now = datetime.now(timezone.utc)
        new_driver_balance = driver.wallet_balance_ugx - commission

        await db.execute(
            update(User)
            .where(User.id == driver.id)
            .values(wallet_balance_ugx=new_driver_balance)
        )

        if commission > 0:
            db.add(
                Transaction(
                    id=uuid.uuid4(),
                    user_id=driver.id,
                    type=TransactionType.COMMISSION,
                    status=TransactionStatus.COMPLETED,
                    amount_ugx=commission,
                    ride_id=ride.id,
                    description=(
                        f"Platform commission ({commission_percent}%)"
                    ),
                    balance_after_ugx=new_driver_balance,
                    settled_at=now,
                )
            )

            new_admin_balance = (
                admin_user.wallet_balance_ugx + commission
            )

            await db.execute(
                update(User)
                .where(User.id == admin_user.id)
                .values(wallet_balance_ugx=new_admin_balance)
            )

            db.add(
                Transaction(
                    id=uuid.uuid4(),
                    user_id=admin_user.id,
                    type=TransactionType.DRIVER_CREDIT,
                    status=TransactionStatus.COMPLETED,
                    amount_ugx=commission,
                    ride_id=ride.id,
                    description=(
                        f"Commission earned from ride {str(ride.id)[:8]}"
                    ),
                    balance_after_ugx=new_admin_balance,
                    settled_at=now,
                )
            )

        await db.execute(
            update(Ride)
            .where(
                Ride.id == ride_id,
                Ride.status == RideStatus.COMPLETED,
            )
            .values(
                status=RideStatus.PAID,
                final_fare_ugx=final_fare,
                commission_ugx=commission,
                driver_earnings_ugx=driver_earnings,
                paid_at=now,
            )
        )

        if new_driver_balance < settings.DRIVER_MIN_WALLET_UGX:
            await db.execute(
                update(DriverProfile)
                .where(DriverProfile.user_id == driver.id)
                .values(availability=DriverAvailability.OFFLINE)
            )

        await db.commit()

        logger.info(
            "commission_deducted",
            ride_id=str(ride_id),
            commission=commission,
            driver_balance=new_driver_balance,
        )

        if new_driver_balance < settings.DRIVER_MIN_WALLET_UGX:
            logger.warning(
                "driver_auto_suspended_low_balance",
                driver_id=str(driver.id),
                balance=new_driver_balance,
            )


    # ------------------------------------------------------------------
    # 5. Driver and administrator withdrawals
    # ------------------------------------------------------------------

    async def initiate_driver_withdrawal(
        self,
        driver: User,
        amount_ugx: int,
        phone_number: str,
        db: AsyncSession,
    ) -> dict:
        return await self._process_withdrawal(
            user_id=driver.id,
            amount_ugx=amount_ugx,
            phone_number=phone_number,
            description_prefix="Otuuse Driver Payout",
            db=db,
        )

    async def initiate_admin_withdrawal(
        self,
        admin: User,
        amount_ugx: int,
        phone_number: str,
        db: AsyncSession,
    ) -> dict:
        return await self._process_withdrawal(
            user_id=admin.id,
            amount_ugx=amount_ugx,
            phone_number=phone_number,
            description_prefix="Otuuse Commission Payout",
            db=db,
        )

    async def _refund_rejected_withdrawal(
        self,
        transaction_id: UUID,
        user_id: UUID,
        amount_ugx: int,
        db: AsyncSession,
    ) -> None:
        """Refund a withdrawal rejected definitively by MarzPay."""

        await db.rollback()

        user_result = await db.execute(
            select(User)
            .where(User.id == user_id)
            .with_for_update()
        )
        user = user_result.scalar_one_or_none()

        transaction_result = await db.execute(
            select(Transaction)
            .where(Transaction.id == transaction_id)
            .with_for_update()
        )
        transaction = transaction_result.scalar_one_or_none()

        if (
            user is None
            or transaction is None
            or transaction.status != TransactionStatus.PENDING
        ):
            return

        restored_balance = user.wallet_balance_ugx + amount_ugx

        await db.execute(
            update(User)
            .where(User.id == user.id)
            .values(wallet_balance_ugx=restored_balance)
        )

        await db.execute(
            update(Transaction)
            .where(Transaction.id == transaction.id)
            .values(
                status=TransactionStatus.FAILED,
                balance_after_ugx=restored_balance,
                settled_at=datetime.now(timezone.utc),
            )
        )

        await db.commit()

        logger.warning(
            "marzpay_withdrawal_refunded_after_rejection",
            user_id=str(user_id),
            amount_ugx=amount_ugx,
            restored_balance=restored_balance,
        )

    async def _process_withdrawal(
        self,
        user_id: UUID,
        amount_ugx: int,
        phone_number: str,
        description_prefix: str,
        db: AsyncSession,
    ) -> dict:
        """Reserve wallet funds and submit a MarzPay disbursement."""

        if isinstance(amount_ugx, bool) or not isinstance(amount_ugx, int):
            raise PaymentError("The withdrawal amount must be a whole number.")

        if amount_ugx < 5000:
            raise PaymentError(
                "Minimum withdrawal amount is 5,000 UGX."
            )

        target_phone = normalize_ug_phone(phone_number)

        # Check credentials before reserving wallet funds.
        headers = self._auth_headers()

        reference = str(uuid.uuid4())

        user_result = await db.execute(
            select(User)
            .where(User.id == user_id)
            .with_for_update()
        )
        locked_user = user_result.scalar_one_or_none()

        if locked_user is None:
            raise PaymentError("Wallet owner was not found.")

        if locked_user.wallet_balance_ugx < amount_ugx:
            raise PaymentError(
                "Insufficient balance. "
                f"Available: {locked_user.wallet_balance_ugx:,} UGX."
            )

        new_balance = locked_user.wallet_balance_ugx - amount_ugx

        await db.execute(
            update(User)
            .where(User.id == locked_user.id)
            .values(wallet_balance_ugx=new_balance)
        )

        withdrawal_transaction = Transaction(
            id=uuid.UUID(reference),
            user_id=locked_user.id,
            type=TransactionType.WITHDRAWAL,
            status=TransactionStatus.PENDING,
            amount_ugx=amount_ugx,
            pesapal_order_id=reference,
            description=f"{description_prefix} to {target_phone}",
            balance_after_ugx=new_balance,
        )

        db.add(withdrawal_transaction)
        await db.commit()

        payload = {
            "amount": amount_ugx,
            "phone_number": target_phone,
            "country": "UG",
            "reference": reference,
            "description": (
                f"{description_prefix} ({locked_user.name})"
            ),
        }

        if settings.MARZPAY_CALLBACK_URL:
            payload["callback_url"] = settings.MARZPAY_CALLBACK_URL

        try:
            async with httpx.AsyncClient(timeout=25.0) as client:
                response = await client.post(
                    f"{self.base_url}/send-money",
                    json=payload,
                    headers=headers,
                )
                response.raise_for_status()
                response_data = response.json()

            marz_transaction = self._extract_transaction(response_data)
            provider_uuid = str(marz_transaction.get("uuid") or "")

            if provider_uuid:
                await db.execute(
                    update(Transaction)
                    .where(Transaction.id == withdrawal_transaction.id)
                    .values(pesapal_tracking_id=provider_uuid)
                )
                await db.commit()

            logger.info(
                "marzpay_withdrawal_submitted",
                user_id=str(locked_user.id),
                amount_ugx=amount_ugx,
                reference=reference,
            )

            return {
                "status": "pending",
                "reference": reference,
                "transaction_uuid": provider_uuid or None,
                "amount_ugx": amount_ugx,
                "new_balance_ugx": new_balance,
                "message": (
                    "Withdrawal submitted to Mobile Money. "
                    "You will receive an SMS after processing."
                ),
            }

        except httpx.HTTPStatusError as exc:
            status_code = exc.response.status_code

            logger.error(
                "marzpay_withdrawal_http_error",
                status=status_code,
                body=exc.response.text[:1000],
                reference=reference,
            )

            if 400 <= status_code < 500:
                await self._refund_rejected_withdrawal(
                    transaction_id=withdrawal_transaction.id,
                    user_id=locked_user.id,
                    amount_ugx=amount_ugx,
                    db=db,
                )

                raise PaymentError(
                    "MarzPay rejected the withdrawal request. "
                    "Your wallet balance has been restored."
                ) from exc

            raise PaymentError(
                "MarzPay could not confirm the withdrawal. "
                "The amount remains reserved while the transaction "
                "is pending. Check its status before retrying."
            ) from exc

        except (httpx.RequestError, ValueError) as exc:
            logger.error(
                "marzpay_withdrawal_uncertain_error",
                error=str(exc),
                reference=reference,
            )

            raise PaymentError(
                "The withdrawal outcome could not be confirmed. "
                "Your transaction remains pending. Check its status "
                "before initiating another withdrawal."
            ) from exc


# ----------------------------------------------------------------------
# Singleton
# ----------------------------------------------------------------------

payment_service = MarzPayService()
