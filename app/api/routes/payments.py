

"""
app/api/routes/payments.py
--------------------------
Passenger wallet, MarzPay webhook, driver withdrawals and transactions.
"""

import json
from typing import Annotated

from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
    Query,
    Request,
)
from pydantic import BaseModel, Field
from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies import (
    get_current_driver,
    get_current_user,
)
from app.db.session import get_db
from app.models.models import Transaction, User
from app.services.payment import (
    PaymentError,
    payment_service,
)

payments_router = APIRouter(
    prefix="/payments",
    tags=["Payments"],
)


# ---------------------------------------------------------------------------
# Request schemas
# ---------------------------------------------------------------------------

class TopupBody(BaseModel):
    amount_ugx: int = Field(..., ge=1000, le=5_000_000)
    phone_number: str | None = None


class WithdrawBody(BaseModel):
    amount_ugx: int = Field(..., ge=5000, le=5_000_000)
    phone_number: str | None = None


# ---------------------------------------------------------------------------
# Passenger wallet top-up
# ---------------------------------------------------------------------------

@payments_router.post("/topup/initiate")
async def initiate_topup(
    body: TopupBody,
    current_user: Annotated[User, Depends(get_current_user)],
    db: AsyncSession = Depends(get_db),
):
    """Initiate a Mobile Money wallet top-up through MarzPay."""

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
# MarzPay webhook
# ---------------------------------------------------------------------------

@payments_router.post("/marzpay/webhook")
async def marzpay_webhook(
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """
    Receive MarzPay collection and disbursement callbacks.

    Verify the original raw body before parsing or processing it.
    """

    raw_body = await request.body()

    timestamp = request.headers.get("X-MarzPay-Timestamp")
    signature = request.headers.get("X-MarzPay-Signature")

    is_valid = payment_service.verify_webhook_signature(
        raw_body=raw_body,
        timestamp=timestamp,
        signature_header=signature,
    )

    if not is_valid:
        raise HTTPException(
            status_code=401,
            detail="Invalid MarzPay webhook signature.",
        )

    try:
        payload = json.loads(raw_body)

    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise HTTPException(
            status_code=400,
            detail="Invalid webhook JSON payload.",
        ) from exc

    if not isinstance(payload, dict):
        raise HTTPException(
            status_code=400,
            detail="Invalid webhook payload format.",
        )

    try:
        result = await payment_service.process_webhook_event(
            payload=payload,
            db=db,
        )

        return {
            "received": True,
            **result,
        }

    except PaymentError as exc:
        # A temporary verification or processing failure should be
        # retried by MarzPay.
        raise HTTPException(
            status_code=502,
            detail=str(exc),
        ) from exc


# ---------------------------------------------------------------------------
# Wallet balance
# ---------------------------------------------------------------------------

@payments_router.get("/wallet/balance")
async def get_wallet_balance(
    current_user: Annotated[User, Depends(get_current_user)],
):
    """Return the authenticated user's wallet balance."""

    return {
        "balance_ugx": current_user.wallet_balance_ugx,
    }


# ---------------------------------------------------------------------------
# Driver withdrawal
# ---------------------------------------------------------------------------

@payments_router.post("/withdraw")
async def withdraw(
    body: WithdrawBody,
    current_user: Annotated[User, Depends(get_current_driver)],
    db: AsyncSession = Depends(get_db),
):
    """Withdraw driver wallet funds to Mobile Money."""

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


# ---------------------------------------------------------------------------
# Transaction history
# ---------------------------------------------------------------------------

@payments_router.get("/transactions")
async def get_transactions(
    current_user: Annotated[User, Depends(get_current_user)],
    db: AsyncSession = Depends(get_db),
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
):
    """Return the authenticated user's transaction history."""

    result = await db.execute(
        select(Transaction)
        .where(Transaction.user_id == current_user.id)
        .order_by(desc(Transaction.created_at))
        .limit(limit)
        .offset(offset)
    )

    transactions = result.scalars().all()

    return [
        {
            "id": str(transaction.id),
            "type": transaction.type.value,
            "status": transaction.status.value,
            "amount_ugx": transaction.amount_ugx,
            "description": transaction.description,
            "balance_after_ugx": transaction.balance_after_ugx,
            "created_at": (
                transaction.created_at.isoformat()
                if transaction.created_at
                else None
            ),
        }
        for transaction in transactions
    ]
