
"""
app/services/payment.py
------------------------
MarzPay payment integration for the Kabale Transport Platform (Otuuse).
"""

import base64
import hashlib
import hmac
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

UG_PHONE_REGEX = re.compile(r"^\+256[732]\d{8}$")


class PaymentError(Exception):
    pass


def normalize_ug_phone(raw_phone: str) -> str:
    """Normalize Ugandan phone numbers to strict E.164 format (+256XXXXXXXXX)."""
    cleaned = re.sub(r"[\s\-()]", "", raw_phone.strip())

    if cleaned.startswith("0") and len(cleaned) == 10:
        cleaned = "+256" + cleaned[1:]
    elif cleaned.startswith("256") and len(cleaned) == 12:
        cleaned = "+" + cleaned

    if not UG_PHONE_REGEX.match(cleaned):
        raise PaymentError(
            "Invalid Ugandan mobile money number. "
            "Use format +2567XXXXXXXX or 07XXXXXXXX."
        )

    return cleaned


class MarzPayService:
    def __init__(self):
        self.base_url = settings.MARZPAY_BASE_URL.rstrip("/")
        self.api_key = settings.MARZPAY_API_KEY
        self.api_secret = settings.MARZPAY_API_SECRET
        self.webhook_secret = settings.MARZPAY_WEBHOOK_SECRET

    def _auth_headers(self) -> dict:
        if not self.api_key or not self.api_secret:
            raise PaymentError("MarzPay API credentials are not configured.")

        token = base64.b64encode(
            f"{self.api_key}:{self.api_secret}".encode()
        ).decode()

        return {
            "Authorization": f"Basic {token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

    def verify_webhook_signature(
        self,
        raw_body: bytes,
        signature_header: Optional[str],
    ) -> bool:
        """Verify X-MarzPay-Signature HMAC-SHA256 header when webhook signing is enabled."""
        if not self.webhook_secret:
            logger.warning("marzpay_webhook_secret_not_set")
            return True

        if not signature_header:
            return False

        expected = hmac.new(
            self.webhook_secret.encode("utf-8"),
            raw_body,
            hashlib.sha256,
        ).hexdigest()

        provided = signature_header.removeprefix("sha256=").strip()

        return hmac.compare_digest(expected, provided)

    # ── 1. Wallet Top-Up (USSD Push Collection) ──────────────────────────────

    async def initiate_wallet_topup(
        self,
        user: User,
        amount_ugx: int,
        db: AsyncSession,
        phone_number: Optional[str] = None,
    ) -> dict:
        """Initiates a direct MTN MoMo / Airtel Money USSD prompt via MarzPay."""

        if amount_ugx < 1000 or amount_ugx > 5_000_000:
            raise PaymentError(
                "Top-up amount must be between 1,000 UGX and 5,000,000 UGX"
            )

        target_phone = normalize_ug_phone(phone_number or user.phone_number)
        reference = str(uuid.uuid4())

        transaction = Transaction(
            id=uuid.UUID(reference),
            user_id=user.id,
            type=TransactionType.WALLET_TOPUP,
            status=TransactionStatus.PENDING,
            amount_ugx=amount_ugx,
            pesapal_order_id=reference,
            description=f"Wallet top-up of {amount_ugx:,} UGX via {target_phone}",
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
                    headers=self._auth_headers(),
                )

                response.raise_for_status()
                data = response.json()

            marz_data = data.get("data", data)

            provider_uuid = (
                marz_data.get("transaction", {}).get("uuid")
                or marz_data.get("uuid")
                or ""
            )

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
                "transaction_uuid": provider_uuid,
                "amount_ugx": amount_ugx,
                "phone_number": target_phone,
                "message": (
                    "Approve the Mobile Money PIN prompt on your phone "
                    "to complete top-up."
                ),
            }

        except httpx.HTTPStatusError as e:
            logger.error(
                "marzpay_collect_http_error",
                status=e.response.status_code,
                body=e.response.text,
            )

            await db.execute(
                update(Transaction)
                .where(Transaction.id == transaction.id)
                .values(status=TransactionStatus.FAILED)
            )

            await db.commit()

            raise PaymentError(
                "Mobile money request was rejected. "
                "Verify phone number and try again."
            )

        except httpx.HTTPError as e:
            logger.error(
                "marzpay_collect_network_error",
                error=str(e),
            )

            await db.execute(
                update(Transaction)
                .where(Transaction.id == transaction.id)
                .values(status=TransactionStatus.FAILED)
            )

            await db.commit()

            raise PaymentError(
                "Payment gateway temporarily unavailable. Please try again."
            )

    # ── 2. Webhook & Status Verification ─────────────────────────────────────

    async def _fetch_marzpay_transaction(self, tx_uuid: str) -> dict:
        async with httpx.AsyncClient(timeout=15.0) as client:
            response = await client.get(
                f"{self.base_url}/transactions/{tx_uuid}",
                headers=self._auth_headers(),
            )

            response.raise_for_status()

            return response.json()

    async def process_webhook_event(
        self,
        payload: dict,
        db: AsyncSession,
    ) -> dict:
        data = payload.get("data", payload)
        tx_obj = data.get("transaction", data)

        reference = tx_obj.get("reference") or data.get("reference")
        provider_uuid = tx_obj.get("uuid") or data.get("uuid")

        raw_status = str(
            tx_obj.get("status") or data.get("status") or ""
        ).lower()

        if not reference and not provider_uuid:
            return {
                "status": "ignored",
                "reason": "missing_reference",
            }

        if provider_uuid:
            try:
                verified = await self._fetch_marzpay_transaction(provider_uuid)

                v_data = verified.get("data", verified)
                v_tx = v_data.get("transaction", v_data)

                raw_status = str(
                    v_tx.get("status", raw_status)
                ).lower()

                reference = v_tx.get("reference") or reference

            except httpx.HTTPError as e:
                logger.error(
                    "marzpay_verify_call_failed",
                    uuid=provider_uuid,
                    error=str(e),
                )

                raise PaymentError(
                    "Could not verify transaction with MarzPay"
                )

        query = select(Transaction).where(
            Transaction.status == TransactionStatus.PENDING
        )

        if reference:
            query = query.where(
                Transaction.pesapal_order_id == reference
            )
        else:
            query = query.where(
                Transaction.pesapal_tracking_id == provider_uuid
            )

        result = await db.execute(query.with_for_update())
        transaction = result.scalar_one_or_none()

        if not transaction:
            return {"status": "already_processed"}

        # ── Wallet Top-Up Processing ─────────────────────────────────────────

        if transaction.type == TransactionType.WALLET_TOPUP:

            if raw_status in ("completed", "successful", "success"):
                user_res = await db.execute(
                    select(User)
                    .where(User.id == transaction.user_id)
                    .with_for_update()
                )

                user = user_res.scalar_one()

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
                            provider_uuid
                            or transaction.pesapal_tracking_id
                        ),
                        balance_after_ugx=new_balance,
                        settled_at=datetime.now(timezone.utc),
                    )
                )

                await db.commit()

                if new_balance >= settings.DRIVER_MIN_WALLET_UGX:
                    await db.execute(
                        update(DriverProfile)
                        .where(DriverProfile.user_id == user.id)
                        .values(
                            availability=DriverAvailability.ONLINE
                        )
                    )

                    await db.commit()

                from app.services.notifications import notification_service

                await notification_service.notify_passenger_wallet_credited(
                    user_id=user.id,
                    amount_ugx=transaction.amount_ugx,
                    db=db,
                )

                logger.info(
                    "marzpay_topup_credited",
                    user_id=str(user.id),
                    new_balance=new_balance,
                )

                return {
                    "status": "credited",
                    "new_balance_ugx": new_balance,
                }

            elif raw_status in (
                "failed",
                "cancelled",
                "rejected",
                "expired",
            ):
                await db.execute(
                    update(Transaction)
                    .where(Transaction.id == transaction.id)
                    .values(status=TransactionStatus.FAILED)
                )

                await db.commit()

                return {"status": "marked_failed"}

        # ── Withdrawal Processing ────────────────────────────────────────────

        elif transaction.type == TransactionType.WITHDRAWAL:

            if raw_status in ("completed", "successful", "success"):
                await db.execute(
                    update(Transaction)
                    .where(Transaction.id == transaction.id)
                    .values(
                        status=TransactionStatus.COMPLETED,
                        pesapal_tracking_id=(
                            provider_uuid
                            or transaction.pesapal_tracking_id
                        ),
                        settled_at=datetime.now(timezone.utc),
                    )
                )

                await db.commit()

                logger.info(
                    "marzpay_withdrawal_settled",
                    tx_id=str(transaction.id),
                )

                return {"status": "withdrawal_completed"}

            elif raw_status in (
                "failed",
                "cancelled",
                "rejected",
            ):
                user_res = await db.execute(
                    select(User)
                    .where(User.id == transaction.user_id)
                    .with_for_update()
                )

                user = user_res.scalar_one()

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
                    )
                )

                await db.commit()

                logger.warning(
                    "marzpay_withdrawal_refunded",
                    user_id=str(user.id),
                    refunded=transaction.amount_ugx,
                )

                return {
                    "status": "withdrawal_failed_and_refunded"
                }

        return {"status": "pending"}

    # ── 3. Ride Commission Deduction (Driver Wallet -> Admin Account) ─────────

    async def process_commission_deduction(
        self,
        ride_id: UUID,
        db: AsyncSession,
    ) -> None:
        ride_res = await db.execute(
            select(Ride)
            .where(Ride.id == ride_id)
            .with_for_update()
        )

        ride = ride_res.scalar_one_or_none()

        if not ride:
            raise PaymentError(f"Ride {ride_id} not found")

        if ride.status == RideStatus.PAID:
            return

        final_fare = (
            ride.final_fare_ugx
            or ride.estimated_fare_ugx
            or 0
        )

        commission = int(
            final_fare * settings.PRICING_COMMISSION_PERCENT / 100
        )

        driver_res = await db.execute(
            select(User)
            .where(User.id == ride.driver_id)
            .with_for_update()
        )

        driver = driver_res.scalar_one()

        now = datetime.now(timezone.utc)

        new_driver_balance = max(
            0,
            driver.wallet_balance_ugx - commission,
        )

        await db.execute(
            update(User)
            .where(User.id == driver.id)
            .values(wallet_balance_ugx=new_driver_balance)
        )

        db.add(
            Transaction(
                id=uuid.uuid4(),
                user_id=driver.id,
                type=TransactionType.COMMISSION,
                status=TransactionStatus.COMPLETED,
                amount_ugx=commission,
                ride_id=ride.id,
                description=(
                    f"Platform commission "
                    f"({settings.PRICING_COMMISSION_PERCENT}%)"
                ),
                balance_after_ugx=new_driver_balance,
                settled_at=now,
            )
        )

        if settings.PLATFORM_ADMIN_PHONE and commission > 0:
            admin_res = await db.execute(
                select(User)
                .where(
                    User.phone_number == settings.PLATFORM_ADMIN_PHONE
                )
                .with_for_update()
            )

            admin_user = admin_res.scalar_one_or_none()

            if admin_user:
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
                            f"Commission earned from ride "
                            f"{str(ride.id)[:8]}"
                        ),
                        balance_after_ugx=new_admin_balance,
                        settled_at=now,
                    )
                )

        await db.execute(
            update(Ride)
            .where(Ride.id == ride_id)
            .values(
                status=RideStatus.PAID,
                final_fare_ugx=final_fare,
                commission_ugx=commission,
                driver_earnings_ugx=final_fare - commission,
                paid_at=now,
            )
        )

        await db.commit()

        logger.info(
            "commission_deducted",
            ride_id=str(ride_id),
            commission=commission,
            driver_balance=new_driver_balance,
        )

        if new_driver_balance < settings.DRIVER_MIN_WALLET_UGX:
            await db.execute(
                update(DriverProfile)
                .where(DriverProfile.user_id == driver.id)
                .values(availability=DriverAvailability.OFFLINE)
            )

            await db.commit()

            logger.warning(
                "driver_auto_suspended_low_balance",
                driver_id=str(driver.id),
                balance=new_driver_balance,
            )

    # ── 4. Driver & Admin Withdrawals (Disbursements API) ─────────────────────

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

    async def _process_withdrawal(
        self,
        user_id: UUID,
        amount_ugx: int,
        phone_number: str,
        description_prefix: str,
        db: AsyncSession,
    ) -> dict:
        if amount_ugx < 5000:
            raise PaymentError(
                "Minimum withdrawal amount is 5,000 UGX"
            )

        target_phone = normalize_ug_phone(phone_number)
        reference = str(uuid.uuid4())

        user_res = await db.execute(
            select(User)
            .where(User.id == user_id)
            .with_for_update()
        )

        locked_user = user_res.scalar_one()

        if locked_user.wallet_balance_ugx < amount_ugx:
            raise PaymentError(
                f"Insufficient balance. "
                f"Available: {locked_user.wallet_balance_ugx:,} UGX"
            )

        new_balance = locked_user.wallet_balance_ugx - amount_ugx

        await db.execute(
            update(User)
            .where(User.id == locked_user.id)
            .values(wallet_balance_ugx=new_balance)
        )

        withdrawal_txn = Transaction(
            id=uuid.UUID(reference),
            user_id=locked_user.id,
            type=TransactionType.WITHDRAWAL,
            status=TransactionStatus.PENDING,
            amount_ugx=amount_ugx,
            pesapal_order_id=reference,
            description=f"{description_prefix} to {target_phone}",
            balance_after_ugx=new_balance,
        )

        db.add(withdrawal_txn)
        await db.commit()

        payload = {
            "amount": amount_ugx,
            "phone_number": target_phone,
            "country": "UG",
            "reference": reference,
            "description": f"{description_prefix} ({locked_user.name})",
        }

        if settings.MARZPAY_CALLBACK_URL:
            payload["callback_url"] = settings.MARZPAY_CALLBACK_URL

        try:
            async with httpx.AsyncClient(timeout=25.0) as client:
                response = await client.post(
                    f"{self.base_url}/send-money",
                    json=payload,
                    headers=self._auth_headers(),
                )

                response.raise_for_status()
                data = response.json()

            marz_data = data.get("data", data)

            provider_uuid = (
                marz_data.get("transaction", {}).get("uuid")
                or marz_data.get("uuid")
                or ""
            )

            await db.execute(
                update(Transaction)
                .where(Transaction.id == withdrawal_txn.id)
                .values(pesapal_tracking_id=provider_uuid)
            )

            await db.commit()

            logger.info(
                "marzpay_withdrawal_submitted",
                user_id=str(locked_user.id),
                amount_ugx=amount_ugx,
            )

            return {
                "status": "pending",
                "reference": reference,
                "transaction_uuid": provider_uuid,
                "amount_ugx": amount_ugx,
                "new_balance_ugx": new_balance,
                "message": (
                    "Withdrawal submitted to mobile money. "
                    "You will receive an SMS shortly."
                ),
            }

        except httpx.HTTPError as e:
            user_rollback = await db.execute(
                select(User)
                .where(User.id == locked_user.id)
                .with_for_update()
            )

            u = user_rollback.scalar_one()

            restored_balance = u.wallet_balance_ugx + amount_ugx

            await db.execute(
                update(User)
                .where(User.id == u.id)
                .values(wallet_balance_ugx=restored_balance)
            )

            await db.execute(
                update(Transaction)
                .where(Transaction.id == withdrawal_txn.id)
                .values(
                    status=TransactionStatus.FAILED,
                    balance_after_ugx=restored_balance,
                )
            )

            await db.commit()

            logger.error(
                "marzpay_withdrawal_failed",
                error=str(e),
            )

            raise PaymentError(
                "Mobile money payout failed. "
                "Your wallet balance was not deducted."
            )


# ── Singleton ─────────────────────────────────────────────────────────────────

payment_service = MarzPayService()