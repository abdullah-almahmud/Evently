import logging
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, Optional
from uuid import UUID
import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload, selectinload

from app.api.v1.bookings import (
    _booking_load_options,
    _build_booking_response,
    _generate_tickets_for_booking,
)
from app.core.config import settings
from app.core.database import get_db
from app.core.deps import get_current_active_user
from app.models import (
    Booking,
    BookingStatus,
    Payment,
    PaymentGateway,
    PaymentStatus,
    User,
)
from app.schemas.booking import BookingResponse
from app.services.payment_service import validate_payment

logger = logging.getLogger(__name__)

router = APIRouter()


class PaymentActionRequest(BaseModel):
    method: str = Field("Card / Mobile Banking (Sandbox)", max_length=100)
    tran_id: Optional[str] = Field(None, max_length=100)


class PaymentInitiateResponse(BaseModel):
    mode: str  # "sandbox" | "sslcommerz" | "already_confirmed"
    booking_id: UUID
    tran_id: str
    amount: float
    gateway: str
    gateway_url: Optional[str] = None
    message: str


def _booking_query(booking_id: UUID, lock: bool = False):
    """Booking with everything payment finalisation needs; `lock` serialises concurrent writers."""
    # payment is loaded with selectinload (a separate statement AFTER the row lock): a joined load
    # would reuse the pre-lock snapshot and miss a payment a concurrent request just committed.
    query = (
        select(Booking)
        .where(Booking.id == booking_id)
        .options(*_booking_load_options(), selectinload(Booking.payment))
    )
    return query.with_for_update(of=Booking) if lock else query


@router.post("/initiate/{booking_id}", response_model=PaymentInitiateResponse)
async def initiate_payment(
    booking_id: UUID,
    payload: Optional[PaymentActionRequest] = None,
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db),
) -> PaymentInitiateResponse:
    """
    Initiates payment for a pending booking.
    Uses SSLCommerz Gateway if store credentials are configured, otherwise prepares a
    local sandbox payment transaction (development only) so attendees can pay offline.
    """
    result = await db.execute(
        select(Booking)
        .where(Booking.id == booking_id)
        .options(selectinload(Booking.payment), joinedload(Booking.event))
        .with_for_update(of=Booking)
    )
    booking = result.scalar_one_or_none()
    if not booking:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Booking not found")
    if booking.user_id != current_user.id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not authorized for this booking")
    if booking.status in (BookingStatus.CANCELLED, BookingStatus.REFUNDED):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Cannot pay for a cancelled or refunded booking")

    if booking.status == BookingStatus.CONFIRMED or float(booking.total_amount) == 0:
        return PaymentInitiateResponse(
            mode="already_confirmed",
            booking_id=booking.id,
            tran_id=booking.payment.tran_id if booking.payment and booking.payment.tran_id else f"FREE-{booking.id.hex[:10].upper()}",
            amount=float(booking.total_amount),
            gateway="FREE" if float(booking.total_amount) == 0 else "SSLCOMMERZ",
            message="Booking is already confirmed.",
        )

    gateway_enabled = settings.sslcommerz_configured
    if not gateway_enabled and settings.is_production:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Payment gateway is not configured",
        )

    tran_id = (
        booking.payment.tran_id
        if booking.payment and booking.payment.tran_id
        else f"EVT-{uuid.uuid4().hex[:12].upper()}"
    )

    if booking.payment is None:
        payment = Payment(
            booking_id=booking.id,
            user_id=current_user.id,
            amount=booking.total_amount,
            gateway=PaymentGateway.SSLCOMMERZ,
            tran_id=tran_id,
            status=PaymentStatus.PENDING,
        )
        db.add(payment)
    else:
        booking.payment.tran_id = tran_id
        booking.payment.status = PaymentStatus.PENDING
        booking.payment.amount = booking.total_amount

    await db.commit()

    if not gateway_enabled:
        return PaymentInitiateResponse(
            mode="sandbox",
            booking_id=booking.id,
            tran_id=tran_id,
            amount=float(booking.total_amount),
            gateway="SSLCOMMERZ_SANDBOX",
            message="Sandbox payment ready for instant confirmation.",
        )

    # Gateway callbacks go to THIS API (which verifies them), never straight to the SPA.
    callback_base = f"{settings.BACKEND_URL.rstrip('/')}/api/v1/payments"
    form_data = {
        "store_id": settings.SSLCOMMERZ_STORE_ID,
        "store_passwd": settings.SSLCOMMERZ_STORE_PASSWORD,
        "total_amount": f"{booking.total_amount:.2f}",
        "currency": "BDT",
        "tran_id": tran_id,
        "success_url": f"{callback_base}/success",
        "fail_url": f"{callback_base}/fail",
        "cancel_url": f"{callback_base}/cancel",
        "ipn_url": f"{callback_base}/ipn",
        "cus_name": current_user.full_name,
        "cus_email": current_user.email,
        "cus_add1": "UIU Campus, Madani Avenue",
        "cus_city": "Dhaka",
        "cus_country": "Bangladesh",
        "cus_phone": "01700000000",
        "shipping_method": "NO",
        "product_name": booking.event.title if booking.event else "Evently Ticket",
        "product_category": "Event Ticket",
        "product_profile": "non-physical-goods",
    }
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.post(f"{settings.sslcommerz_base_url}/gwprocess/v4/api.php", data=form_data)
            data = resp.json()
    except Exception as exc:
        logger.error(f"SSLCommerz session initiation failed: {type(exc).__name__}")
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Payment gateway is unreachable. Please try again.",
        ) from exc

    if data.get("status") == "SUCCESS" and data.get("GatewayPageURL"):
        return PaymentInitiateResponse(
            mode="sslcommerz",
            booking_id=booking.id,
            tran_id=tran_id,
            amount=float(booking.total_amount),
            gateway="SSLCOMMERZ",
            gateway_url=data["GatewayPageURL"],
            message="Redirecting to SSLCommerz payment gateway.",
        )

    logger.error(f"SSLCommerz rejected session: {data.get('failedreason')}")
    raise HTTPException(
        status_code=status.HTTP_502_BAD_GATEWAY,
        detail="Payment gateway rejected the payment session.",
    )


async def _finalize_booking_payment(
    booking: Booking,
    db: AsyncSession,
    method: str,
    val_id: Optional[str] = None,
    raw_payload: Optional[Dict[str, Any]] = None,
) -> BookingResponse:
    """Marks payment SUCCESS, transitions booking to CONFIRMED, and issues Ticket QR passes."""
    if booking.status in (BookingStatus.CANCELLED, BookingStatus.REFUNDED):
        # Inventory was already released; confirming now would oversell the event.
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Booking was cancelled; it can no longer be paid",
        )

    now = datetime.now(timezone.utc)
    existing_tickets = sum(len(item.tickets or []) for item in (booking.items or []))

    if booking.payment is None:
        payment = Payment(
            booking_id=booking.id,
            user_id=booking.user_id,
            amount=booking.total_amount,
            gateway=PaymentGateway.SSLCOMMERZ,
            tran_id=f"EVT-{uuid.uuid4().hex[:12].upper()}",
            val_id=val_id or f"VAL-{uuid.uuid4().hex[:10].upper()}",
            status=PaymentStatus.SUCCESS,
            gateway_response={"method": method, "payload": raw_payload or {}, "confirmed_at": now.isoformat()},
        )
        db.add(payment)
    else:
        booking.payment.status = PaymentStatus.SUCCESS
        booking.payment.val_id = val_id or booking.payment.val_id or f"VAL-{uuid.uuid4().hex[:10].upper()}"
        booking.payment.gateway_response = {"method": method, "payload": raw_payload or {}, "confirmed_at": now.isoformat()}
        booking.payment.updated_at = now

    booking.status = BookingStatus.CONFIRMED
    booking.updated_at = now

    if existing_tickets == 0:
        await _generate_tickets_for_booking(booking, db)
        await db.flush()

    response = _build_booking_response(booking)
    await db.commit()
    logger.info(f"[EMAIL] Payment verified & QR tickets issued for booking {booking.id}")
    return response


@router.post("/confirm/{booking_id}", response_model=BookingResponse)
async def confirm_sandbox_payment(
    booking_id: UUID,
    payload: Optional[PaymentActionRequest] = None,
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db),
) -> BookingResponse:
    """
    DEVELOPMENT ONLY: confirms payment without any gateway involvement so the app can be
    demoed offline. Refused whenever a real gateway is configured or ENVIRONMENT=production,
    because it lets the booking owner mark their own order as paid.
    """
    if settings.sslcommerz_configured or settings.is_production:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Sandbox payment confirmation is disabled; complete payment through the gateway",
        )

    result = await db.execute(_booking_query(booking_id, lock=True))
    booking = result.scalar_one_or_none()
    if not booking:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Booking not found")
    if booking.user_id != current_user.id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not authorized to pay for this booking")
    if booking.status in (BookingStatus.CANCELLED, BookingStatus.REFUNDED):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Cannot confirm payment for a cancelled booking")

    method = payload.method if payload and payload.method else "Sandbox Checkout"
    return await _finalize_booking_payment(booking, db, method=method)


async def _confirm_gateway_payment(form: Dict[str, Any], db: AsyncSession) -> bool:
    """
    Confirms a booking from an SSLCommerz callback ONLY after the gateway's validation API
    vouches for the transaction id and amount. Idempotent. Returns True when the booking is paid.
    """
    tran_id = str(form.get("tran_id") or "")
    val_id = str(form.get("val_id") or "")
    if not tran_id or not val_id:
        return False

    pmt = (await db.execute(select(Payment).where(Payment.tran_id == tran_id))).scalar_one_or_none()
    if pmt is None:
        return False

    validated = await validate_payment(val_id, tran_id, pmt.amount)  # network call: before taking the row lock
    if validated is None:
        return False

    booking = (await db.execute(_booking_query(pmt.booking_id, lock=True))).scalar_one_or_none()
    if booking is None or booking.status in (BookingStatus.CANCELLED, BookingStatus.REFUNDED):
        return False
    if booking.status == BookingStatus.CONFIRMED:
        return True

    await _finalize_booking_payment(booking, db, method="SSLCommerz", val_id=val_id, raw_payload=validated)
    return True


@router.post("/ipn")
async def sslcommerz_ipn_webhook(
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """SSLCommerz Instant Payment Notification webhook handler (verified server-side)."""
    form = dict(await request.form())
    if await _confirm_gateway_payment(form, db):
        return {"status": "confirmed"}
    raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Payment could not be verified")


@router.post("/success")
async def payment_success_callback(request: Request, db: AsyncSession = Depends(get_db)):
    """Handles SSLCommerz browser redirect after payment; confirms only if the gateway validates it."""
    form = dict(await request.form())
    confirmed = await _confirm_gateway_payment(form, db)
    outcome = "success" if confirmed else "failed"
    return RedirectResponse(url=f"{settings.FRONTEND_URL.rstrip('/')}/my-bookings?payment={outcome}", status_code=303)


@router.post("/fail")
async def payment_fail_callback(request: Request):
    """Handles failed payment gateway callback."""
    return RedirectResponse(url=f"{settings.FRONTEND_URL.rstrip('/')}/my-bookings?payment=failed", status_code=303)


@router.post("/cancel")
async def payment_cancel_callback(request: Request):
    """Handles cancelled payment gateway callback."""
    return RedirectResponse(url=f"{settings.FRONTEND_URL.rstrip('/')}/my-bookings?payment=cancelled", status_code=303)
