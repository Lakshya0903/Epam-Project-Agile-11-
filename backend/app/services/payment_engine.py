"""
Payment Engine & Multi-Party Escrow Ledger
Primary Maintainer: Hemant Yadav & Anshika Sharma
Extended for Phase 2 & Phase 4:
  - Separate Financial Lifecycle State Machine
  - Gateway Integration Abstraction (Mock & Razorpay)
  - Cryptographic Signature Verification & Webhook Safety
  - Decimal & Integer-Paise Safe Ledger Calculations
  - Receiver Confirmation Without OTP
  - Configurable 24h Buyer Confirmation Window Before Release Eligibility
  - Dispute Payment Hold, Idempotent Settlement & Automated Refunds
  - Concurrency-Safe Row Locking & Restart-Resilient Auto-Release Processor
"""

import logging
import os
import threading
from datetime import datetime, timezone, timedelta
from typing import Dict, Any, Optional, Callable
from fastapi import HTTPException, status
from sqlalchemy import and_, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .. import models, schemas
from ..config import settings
from ..database import apply_row_lock
from .payment_gateways import get_payment_gateway

logger = logging.getLogger("farmcart.payment_engine")


def _to_utc(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def _calculate_shares_paise(order: models.Order) -> Dict[str, int]:
    """Calculate integer paise allocations for precision accounting."""
    amount_paise = int(round(order.total_amount * 100))
    platform_produce_paise = int(round(order.total_amount * settings.platform_fee_percent))  # 8%
    delivery = order.delivery
    logistics_cost = delivery.delivery_cost if (delivery and delivery.delivery_cost is not None) else 0.0
    logistics_cost_paise = int(round(logistics_cost * 100))
    logistics_markup_paise = int(round(logistics_cost * settings.logistics_share_percent))  # 15%

    farmer_share_paise = amount_paise - platform_produce_paise
    logistics_share_paise = logistics_cost_paise
    platform_fee_paise = platform_produce_paise + logistics_markup_paise

    return {
        "amount_paise": amount_paise,
        "farmer_share_paise": farmer_share_paise,
        "logistics_share_paise": logistics_share_paise,
        "platform_fee_paise": platform_fee_paise,
    }


def _add_ledger_entry_once(db: Session, entry: models.PaymentLedgerEntry) -> None:
    """Append a ledger entry, skipping if an identical idempotency_key already exists."""
    if entry.idempotency_key:
        exists = (
            db.query(models.PaymentLedgerEntry.id)
            .filter(models.PaymentLedgerEntry.idempotency_key == entry.idempotency_key)
            .first()
        )
        if exists:
            return
    db.add(entry)


def get_or_create_payment(db: Session, order: models.Order) -> models.Payment:
    """Retrieve existing payment record or initialize a new pending payment safely."""
    payment = db.query(models.Payment).filter(models.Payment.order_id == order.id).first()
    if payment:
        return payment

    shares = _calculate_shares_paise(order)
    delivery = order.delivery
    logistics_cost = delivery.delivery_cost if (delivery and delivery.delivery_cost is not None) else 0.0
    platform_fee_from_produce = round(order.total_amount * settings.platform_fee_percent / 100.0, 2)
    logistics_markup = round(logistics_cost * settings.logistics_share_percent / 100.0, 2)

    payment = models.Payment(
        order_id=order.id,
        total_amount=order.total_amount,
        amount_paise=shares["amount_paise"],
        farmer_share=round(order.total_amount - platform_fee_from_produce, 2),
        farmer_share_paise=shares["farmer_share_paise"],
        logistics_share=round(logistics_cost, 2),
        logistics_share_paise=shares["logistics_share_paise"],
        platform_fee=round(platform_fee_from_produce + logistics_markup, 2),
        platform_fee_paise=shares["platform_fee_paise"],
        status=models.PaymentStatus.pending.value,
    )
    try:
        db.add(payment)
        db.flush()

        _add_ledger_entry_once(
            db,
            models.PaymentLedgerEntry(
                payment_id=payment.id,
                order_id=order.id,
                previous_status=None,
                new_status=models.PaymentStatus.pending.value,
                amount=order.total_amount,
                amount_paise=shares["amount_paise"],
                currency="INR",
                actor_type="system",
                reason="Payment record initialized",
                idempotency_key=f"init:{payment.id}",
            ),
        )
        db.commit()
        db.refresh(payment)
        return payment
    except IntegrityError:
        db.rollback()
        existing = db.query(models.Payment).filter(models.Payment.order_id == order.id).first()
        if existing:
            return existing
        raise


def initiate_payment(
    db: Session,
    order: models.Order,
    provider_name: Optional[str] = None,
    idempotency_key: Optional[str] = None,
) -> schemas.PaymentInitiateResponse:
    """
    Initiate checkout transaction with payment gateway:
      1. Validates or initializes Payment record.
      2. Handles idempotency checks and already-paid guards.
      3. Dispatches order creation to selected gateway provider.
      4. Writes PaymentLedgerEntry atomically.
    """
    if order.status == models.OrderStatus.cancelled:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Cannot initiate payment for a cancelled order",
        )

    payment = get_or_create_payment(db, order)
    payment = apply_row_lock(
        db.query(models.Payment).filter(models.Payment.id == payment.id),
        db,
    ).first()

    # Check idempotency
    if idempotency_key and payment.idempotency_key == idempotency_key and payment.gateway_order_id:
        return schemas.PaymentInitiateResponse(
            payment_id=payment.id,
            order_id=order.id,
            amount_inr=payment.total_amount,
            amount_paise=payment.amount_paise,
            currency="INR",
            gateway_provider=payment.gateway_provider or "mock",
            gateway_order_id=payment.gateway_order_id,
            key_id=settings.payment_key_id,
        )

    if payment.status in (
        models.PaymentStatus.paid.value,
        models.PaymentStatus.awaiting_buyer_confirmation.value,
        models.PaymentStatus.eligible_for_release.value,
        models.PaymentStatus.settled.value,
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Payment has already been captured (status: {payment.status})",
        )

    gateway = get_payment_gateway(provider_name or payment.gateway_provider)
    gateway_resp = gateway.create_order(
        amount_inr=payment.total_amount,
        currency="INR",
        receipt=f"order_{order.id[:8]}",
        notes={"order_id": order.id, "buyer_id": order.buyer_id},
    )

    try:
        prev_status = payment.status
        payment.gateway_provider = gateway.provider_name
        payment.gateway_order_id = gateway_resp["gateway_order_id"]
        if idempotency_key:
            payment.idempotency_key = idempotency_key
        payment.status = models.PaymentStatus.payment_initiated.value

        _add_ledger_entry_once(
            db,
            models.PaymentLedgerEntry(
                payment_id=payment.id,
                order_id=order.id,
                previous_status=prev_status,
                new_status=models.PaymentStatus.payment_initiated.value,
                amount=payment.total_amount,
                amount_paise=payment.amount_paise,
                currency="INR",
                actor_type="gateway",
                reason=f"Payment initiated with gateway provider: {gateway.provider_name}",
                gateway_reference=payment.gateway_order_id,
                idempotency_key=f"initiate:{payment.id}:{payment.gateway_order_id}",
            ),
        )
        db.commit()
        db.refresh(payment)
    except Exception:
        db.rollback()
        raise

    return schemas.PaymentInitiateResponse(
        payment_id=payment.id,
        order_id=order.id,
        amount_inr=payment.total_amount,
        amount_paise=payment.amount_paise,
        currency="INR",
        gateway_provider=gateway.provider_name,
        gateway_order_id=payment.gateway_order_id,
        key_id=gateway_resp.get("key_id", settings.payment_key_id),
        checkout_options={
            "name": "FarmCart",
            "description": f"FarmCart Order #{order.id[:8]}",
            "order_id": payment.gateway_order_id,
        },
    )


def verify_payment(
    db: Session,
    payment_id: str,
    gateway_order_id: str,
    gateway_payment_id: str,
    gateway_signature: str,
) -> models.Payment:
    """
    Cryptographic verification of client payment signature:
      1. Row-locks Payment record to prevent concurrent duplicate captures.
      2. Verifies HMAC-SHA256 signature against key secret.
      3. Replay protection: returns idempotently without duplicate ledger entries.
      4. Transitions payment status to PAID (held in escrow) & confirms order.
    """
    payment = apply_row_lock(
        db.query(models.Payment).filter(models.Payment.id == payment_id),
        db,
    ).first()
    if not payment:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Payment not found")

    # Replay protection
    if payment.status in (
        models.PaymentStatus.paid.value,
        models.PaymentStatus.awaiting_buyer_confirmation.value,
        models.PaymentStatus.eligible_for_release.value,
        models.PaymentStatus.settled.value,
    ):
        return payment

    if payment.status in (models.PaymentStatus.cancelled.value, models.PaymentStatus.refunded.value):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Cannot verify payment in terminal '{payment.status}' state",
        )

    gateway = get_payment_gateway(payment.gateway_provider)
    is_valid = gateway.verify_payment_signature(
        gateway_order_id=gateway_order_id,
        gateway_payment_id=gateway_payment_id,
        gateway_signature=gateway_signature,
    )

    if not is_valid:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Cryptographic payment signature verification failed",
        )

    try:
        prev_status = payment.status
        payment.gateway_payment_id = gateway_payment_id
        payment.gateway_signature = gateway_signature
        payment.gateway_status = "captured"
        payment.status = models.PaymentStatus.paid.value

        _add_ledger_entry_once(
            db,
            models.PaymentLedgerEntry(
                payment_id=payment.id,
                order_id=payment.order_id,
                previous_status=prev_status,
                new_status=models.PaymentStatus.paid.value,
                amount=payment.total_amount,
                amount_paise=payment.amount_paise,
                currency="INR",
                actor_type="gateway",
                reason="Payment captured in escrow and signature cryptographically verified",
                gateway_reference=gateway_payment_id,
                idempotency_key=f"verify:{payment.id}",
            ),
        )

        # Move order to confirmed if currently in placed / matched / batched state
        order = payment.order
        if order and order.status in (
            models.OrderStatus.placed,
            models.OrderStatus.matched,
            models.OrderStatus.batched,
        ):
            prev_order_status = order.status.value
            order.status = models.OrderStatus.confirmed
            order.confirmed_at = datetime.now(timezone.utc)
            history = models.OrderStatusHistory(
                order_id=order.id,
                previous_status=prev_order_status,
                new_status=models.OrderStatus.confirmed.value,
                actor_role="system",
                reason="Order confirmed upon successful gateway payment",
            )
            db.add(history)

        db.commit()
        db.refresh(payment)
        return payment
    except Exception:
        db.rollback()
        raise


def confirm_receiver_receipt(
    db: Session,
    delivery_id: str,
    actor: models.User,
    notes: Optional[str] = None,
) -> models.Delivery:
    """
    Phase 2 Receiver Delivery Confirmation (NO OTP Required):
      1. Validates authenticated actor is designated buyer or admin.
      2. Row-locks delivery, order, and payment records.
      3. Idempotently rejects duplicate confirmation.
      4. Records delivery timestamp and starts 24-hour dispute / confirmation window.
    """
    delivery_probe = db.query(models.Delivery).filter(models.Delivery.id == delivery_id).first()
    if not delivery_probe:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Delivery record not found")

    # Canonical lock order: Order -> Delivery -> Payment
    order = apply_row_lock(
        db.query(models.Order).filter(models.Order.id == delivery_probe.order_id),
        db,
    ).first()
    if not order:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Order associated with delivery not found")

    delivery = apply_row_lock(
        db.query(models.Delivery).filter(models.Delivery.id == delivery_id),
        db,
    ).first()

    if order.status == models.OrderStatus.cancelled:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Cannot confirm delivery for a cancelled order",
        )

    buyer = order.buyer
    if actor.role != models.UserRole.admin and (not buyer or buyer.user_id != actor.id):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only the designated buyer/receiver can confirm receipt of this delivery",
        )

    if delivery.receiver_confirmed or delivery.status == models.DeliveryStatus.delivered:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Delivery has already been confirmed for this order",
        )

    try:
        now_utc = datetime.now(timezone.utc)
        prev_order_status = order.status.value
        delivery.receiver_confirmed = True
        delivery.confirmed_by_id = actor.id
        delivery.confirmed_at = now_utc
        delivery.status = models.DeliveryStatus.delivered
        delivery.delivered_at = now_utc

        order.status = models.OrderStatus.delivered
        order.delivered_at = now_utc

        history = models.OrderStatusHistory(
            order_id=order.id,
            previous_status=prev_order_status,
            new_status=models.OrderStatus.delivered.value,
            actor_id=actor.id,
            actor_role=actor.role.value,
            reason=notes or "Receiver confirmed delivery receipt (without OTP)",
        )
        db.add(history)

        # Financial lifecycle: initiate 24h buyer confirmation countdown window
        payment = get_or_create_payment(db, order)
        payment = apply_row_lock(
            db.query(models.Payment).filter(models.Payment.id == payment.id),
            db,
        ).first()
        window_hours = settings.dispute_window_hours or settings.buyer_confirmation_period_hours
        payment.buyer_confirmation_deadline = now_utc + timedelta(hours=window_hours)
        prev_status = payment.status
        if prev_status not in (
            models.PaymentStatus.on_hold.value,
            models.PaymentStatus.refunded.value,
            models.PaymentStatus.settled.value,
        ):
            payment.status = models.PaymentStatus.awaiting_buyer_confirmation.value

            _add_ledger_entry_once(
                db,
                models.PaymentLedgerEntry(
                    payment_id=payment.id,
                    order_id=order.id,
                    previous_status=prev_status,
                    new_status=models.PaymentStatus.awaiting_buyer_confirmation.value,
                    amount=payment.total_amount,
                    amount_paise=payment.amount_paise,
                    currency="INR",
                    actor_id=actor.id,
                    actor_type="receiver",
                    reason=f"Delivery confirmed; {window_hours}h dispute/confirmation window started before payment release",
                    idempotency_key=f"delivered:{payment.id}",
                ),
            )

        db.commit()
        db.refresh(delivery)
        return delivery
    except Exception:
        db.rollback()
        raise


def evaluate_payment_release_eligibility(db: Session, payment: models.Payment) -> bool:
    """
    Evaluates whether payment has fulfilled all conditions for financial release:
      1. Payment is held in escrow (paid / awaiting_buyer_confirmation / eligible_for_release) and not on hold.
      2. Order is delivered with a valid delivered_at timestamp.
      3. 24-hour buyer confirmation / dispute window has elapsed.
      4. No active dispute (OPEN / UNDER_REVIEW) exists on the order.
    Uses canonical Order -> Payment -> Dispute lock ordering to prevent AB-BA deadlocks.
    """
    order = apply_row_lock(
        db.query(models.Order).filter(models.Order.id == payment.order_id),
        db,
    ).first()
    payment = apply_row_lock(
        db.query(models.Payment).filter(models.Payment.id == payment.id),
        db,
    ).first()
    if not payment or payment.is_on_hold:
        return False

    if payment.status in (
        models.PaymentStatus.pending.value,
        models.PaymentStatus.payment_initiated.value,
        models.PaymentStatus.failed.value,
        models.PaymentStatus.cancelled.value,
        models.PaymentStatus.refunded.value,
        models.PaymentStatus.settled.value,
    ):
        return False

    if not order or not order.delivered_at:
        return False

    now_utc = datetime.now(timezone.utc)
    delivered_utc = _to_utc(order.delivered_at)
    deadline = _to_utc(payment.buyer_confirmation_deadline)
    if deadline is None and delivered_utc is not None:
        deadline = delivered_utc + timedelta(hours=settings.dispute_window_hours)

    if deadline and now_utc < deadline:
        return False

    # Check and lock for active dispute
    dispute = apply_row_lock(
        db.query(models.Dispute).filter(models.Dispute.order_id == order.id),
        db,
    ).first()
    if dispute and dispute.status in (models.DisputeStatus.open.value, models.DisputeStatus.under_review.value):
        payment.is_on_hold = True
        payment.hold_reason = f"Active dispute #{dispute.id[:8]} pending review"
        payment.status = models.PaymentStatus.on_hold.value
        payment.processing_owner = None
        payment.processing_started_at = None
        db.commit()
        return False

    if payment.status in (
        models.PaymentStatus.awaiting_buyer_confirmation.value,
        models.PaymentStatus.paid.value,
    ):
        prev = payment.status
        payment.status = models.PaymentStatus.eligible_for_release.value
        _add_ledger_entry_once(
            db,
            models.PaymentLedgerEntry(
                payment_id=payment.id,
                order_id=order.id,
                previous_status=prev,
                new_status=models.PaymentStatus.eligible_for_release.value,
                amount=payment.total_amount,
                amount_paise=payment.amount_paise,
                currency="INR",
                actor_type="system",
                reason="24-hour dispute window elapsed with no active dispute; eligible for escrow release",
                idempotency_key=f"eligible:{payment.id}",
            ),
        )
        db.commit()
        db.refresh(payment)
        return True

    return payment.status == models.PaymentStatus.eligible_for_release.value


def refund_payment(
    db: Session,
    payment_id: str,
    actor: models.User,
    amount_inr: Optional[float] = None,
    reason: str = "Dispute resolution",
) -> models.Payment:
    """
    Initiates idempotent refund with gateway provider and records append-only ledger entry.
    """
    if actor.role not in (models.UserRole.admin, models.UserRole.reviewer):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Only admins or reviewers can issue refunds")

    payment = apply_row_lock(
        db.query(models.Payment).filter(models.Payment.id == payment_id),
        db,
    ).first()
    if not payment:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Payment not found")

    if payment.status == models.PaymentStatus.refunded.value:
        return payment  # Idempotent no-op

    if payment.status == models.PaymentStatus.settled.value:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Cannot refund a payment that has already been settled",
        )

    gateway = get_payment_gateway(payment.gateway_provider)
    refund_amount = amount_inr if amount_inr is not None else payment.total_amount
    if refund_amount <= 0 or refund_amount > payment.total_amount:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Refund amount must be between 0 and {payment.total_amount}",
        )

    refund_resp = gateway.create_refund(
        gateway_payment_id=payment.gateway_payment_id or "mock_pay_id",
        amount_inr=refund_amount,
        notes={"reason": reason, "refunded_by": actor.id},
    )

    try:
        prev_status = payment.status
        payment.gateway_refund_id = refund_resp.get("gateway_refund_id")
        payment.is_on_hold = False
        payment.status = models.PaymentStatus.refunded.value
        payment.refunded_amount_paise = int(round(refund_amount * 100))

        _add_ledger_entry_once(
            db,
            models.PaymentLedgerEntry(
                payment_id=payment.id,
                order_id=payment.order_id,
                previous_status=prev_status,
                new_status=models.PaymentStatus.refunded.value,
                amount=refund_amount,
                amount_paise=payment.refunded_amount_paise,
                currency="INR",
                actor_id=actor.id,
                actor_type=actor.role.value,
                reason=f"Refund processed: {reason}",
                gateway_reference=payment.gateway_refund_id,
                idempotency_key=f"refund:{payment.id}",
            ),
        )
        db.commit()
        db.refresh(payment)
        return payment
    except Exception:
        db.rollback()
        raise


# ---------- Phase 1 Compatibility & Escrow Settlement Helpers ----------

def _calculate_shares_paise(order: models.Order) -> Dict[str, int]:
    """Calculate integer paise allocations for precision accounting."""
    amount_paise = int(round(order.total_amount * 100))
    platform_produce_paise = int(round(order.total_amount * settings.platform_fee_percent))  # 8%
    delivery = order.delivery
    logistics_cost = delivery.delivery_cost if (delivery and delivery.delivery_cost is not None) else 0.0
    logistics_cost_paise = int(round(logistics_cost * 100))
    logistics_markup_paise = int(round(logistics_cost * settings.logistics_share_percent))  # 15%

    farmer_share_paise = amount_paise - platform_produce_paise
    logistics_share_paise = logistics_cost_paise
    platform_fee_paise = platform_produce_paise + logistics_markup_paise

    return {
        "amount_paise": amount_paise,
        "farmer_share_paise": farmer_share_paise,
        "logistics_share_paise": logistics_share_paise,
        "platform_fee_paise": platform_fee_paise,
    }


def _add_ledger_entry_once(db: Session, entry: models.PaymentLedgerEntry) -> None:
    """Append a ledger entry, skipping if an identical idempotency_key already exists."""
    if entry.idempotency_key:
        exists = (
            db.query(models.PaymentLedgerEntry.id)
            .filter(models.PaymentLedgerEntry.idempotency_key == entry.idempotency_key)
            .first()
        )
        if exists:
            return
    db.add(entry)


def get_or_create_payment(db: Session, order: models.Order) -> models.Payment:
    """Retrieve existing payment record or initialize a new pending payment safely."""
    payment = db.query(models.Payment).filter(models.Payment.order_id == order.id).first()
    if payment:
        return payment

    shares = _calculate_shares_paise(order)
    delivery = order.delivery
    logistics_cost = delivery.delivery_cost if (delivery and delivery.delivery_cost is not None) else 0.0
    platform_fee_from_produce = round(order.total_amount * settings.platform_fee_percent / 100.0, 2)
    logistics_markup = round(logistics_cost * settings.logistics_share_percent / 100.0, 2)

    payment = models.Payment(
        order_id=order.id,
        total_amount=order.total_amount,
        amount_paise=shares["amount_paise"],
        farmer_share=round(order.total_amount - platform_fee_from_produce, 2),
        farmer_share_paise=shares["farmer_share_paise"],
        logistics_share=round(logistics_cost, 2),
        logistics_share_paise=shares["logistics_share_paise"],
        platform_fee=round(platform_fee_from_produce + logistics_markup, 2),
        platform_fee_paise=shares["platform_fee_paise"],
        status=models.PaymentStatus.pending.value,
    )
    try:
        db.add(payment)
        db.flush()

        _add_ledger_entry_once(
            db,
            models.PaymentLedgerEntry(
                payment_id=payment.id,
                order_id=order.id,
                previous_status=None,
                new_status=models.PaymentStatus.pending.value,
                amount=order.total_amount,
                amount_paise=shares["amount_paise"],
                currency="INR",
                actor_type="system",
                reason="Payment record initialized",
                idempotency_key=f"init:{payment.id}",
            ),
        )
        db.commit()
        db.refresh(payment)
        return payment
    except IntegrityError:
        db.rollback()
        existing = db.query(models.Payment).filter(models.Payment.order_id == order.id).first()
        if existing:
            return existing
        raise


def initiate_payment(
    db: Session,
    order: models.Order,
    provider_name: Optional[str] = None,
    idempotency_key: Optional[str] = None,
) -> schemas.PaymentInitiateResponse:
    """
    Initiate checkout transaction with payment gateway:
      1. Validates or initializes Payment record.
      2. Handles idempotency checks and already-paid guards.
      3. Dispatches order creation to selected gateway provider.
      4. Writes PaymentLedgerEntry atomically.
    """
    if order.status == models.OrderStatus.cancelled:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Cannot initiate payment for a cancelled order",
        )

    payment = get_or_create_payment(db, order)
    payment = apply_row_lock(
        db.query(models.Payment).filter(models.Payment.id == payment.id),
        db,
    ).first()

    # Check idempotency
    if idempotency_key and payment.idempotency_key == idempotency_key and payment.gateway_order_id:
        return schemas.PaymentInitiateResponse(
            payment_id=payment.id,
            order_id=order.id,
            amount_inr=payment.total_amount,
            amount_paise=payment.amount_paise,
            currency="INR",
            gateway_provider=payment.gateway_provider or "mock",
            gateway_order_id=payment.gateway_order_id,
            key_id=settings.payment_key_id,
        )

    if payment.status in (
        models.PaymentStatus.paid.value,
        models.PaymentStatus.awaiting_buyer_confirmation.value,
        models.PaymentStatus.eligible_for_release.value,
        models.PaymentStatus.settled.value,
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Payment has already been captured (status: {payment.status})",
        )

    gateway = get_payment_gateway(provider_name or payment.gateway_provider)
    gateway_resp = gateway.create_order(
        amount_inr=payment.total_amount,
        currency="INR",
        receipt=f"order_{order.id[:8]}",
        notes={"order_id": order.id, "buyer_id": order.buyer_id},
    )

    try:
        prev_status = payment.status
        payment.gateway_provider = gateway.provider_name
        payment.gateway_order_id = gateway_resp["gateway_order_id"]
        if idempotency_key:
            payment.idempotency_key = idempotency_key
        payment.status = models.PaymentStatus.payment_initiated.value

        _add_ledger_entry_once(
            db,
            models.PaymentLedgerEntry(
                payment_id=payment.id,
                order_id=order.id,
                previous_status=prev_status,
                new_status=models.PaymentStatus.payment_initiated.value,
                amount=payment.total_amount,
                amount_paise=payment.amount_paise,
                currency="INR",
                actor_type="gateway",
                reason=f"Payment initiated with gateway provider: {gateway.provider_name}",
                gateway_reference=payment.gateway_order_id,
                idempotency_key=f"initiate:{payment.id}:{payment.gateway_order_id}",
            ),
        )
        db.commit()
        db.refresh(payment)
    except Exception:
        db.rollback()
        raise

    return schemas.PaymentInitiateResponse(
        payment_id=payment.id,
        order_id=order.id,
        amount_inr=payment.total_amount,
        amount_paise=payment.amount_paise,
        currency="INR",
        gateway_provider=gateway.provider_name,
        gateway_order_id=payment.gateway_order_id,
        key_id=gateway_resp.get("key_id", settings.payment_key_id),
        checkout_options={
            "name": "FarmCart",
            "description": f"FarmCart Order #{order.id[:8]}",
            "order_id": payment.gateway_order_id,
        },
    )


def verify_payment(
    db: Session,
    payment_id: str,
    gateway_order_id: str,
    gateway_payment_id: str,
    gateway_signature: str,
) -> models.Payment:
    """
    Cryptographic verification of client payment signature:
      1. Row-locks Payment record to prevent concurrent duplicate captures.
      2. Verifies HMAC-SHA256 signature against key secret.
      3. Replay protection: returns idempotently without duplicate ledger entries.
      4. Transitions payment status to PAID (held in escrow) & confirms order.
    """
    payment = apply_row_lock(
        db.query(models.Payment).filter(models.Payment.id == payment_id),
        db,
    ).first()
    if not payment:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Payment not found")

    # Replay protection
    if payment.status in (
        models.PaymentStatus.paid.value,
        models.PaymentStatus.awaiting_buyer_confirmation.value,
        models.PaymentStatus.eligible_for_release.value,
        models.PaymentStatus.settled.value,
    ):
        return payment

    if payment.status in (models.PaymentStatus.cancelled.value, models.PaymentStatus.refunded.value):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Cannot verify payment in terminal '{payment.status}' state",
        )

    gateway = get_payment_gateway(payment.gateway_provider)
    is_valid = gateway.verify_payment_signature(
        gateway_order_id=gateway_order_id,
        gateway_payment_id=gateway_payment_id,
        gateway_signature=gateway_signature,
    )

    if not is_valid:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Cryptographic payment signature verification failed",
        )

    try:
        prev_status = payment.status
        payment.gateway_payment_id = gateway_payment_id
        payment.gateway_signature = gateway_signature
        payment.gateway_status = "captured"
        payment.status = models.PaymentStatus.paid.value

        _add_ledger_entry_once(
            db,
            models.PaymentLedgerEntry(
                payment_id=payment.id,
                order_id=payment.order_id,
                previous_status=prev_status,
                new_status=models.PaymentStatus.paid.value,
                amount=payment.total_amount,
                amount_paise=payment.amount_paise,
                currency="INR",
                actor_type="gateway",
                reason="Payment captured in escrow and signature cryptographically verified",
                gateway_reference=gateway_payment_id,
                idempotency_key=f"verify:{payment.id}",
            ),
        )

        # Move order to confirmed if currently in placed / matched / batched state
        order = payment.order
        if order and order.status in (
            models.OrderStatus.placed,
            models.OrderStatus.matched,
            models.OrderStatus.batched,
        ):
            prev_order_status = order.status.value
            order.status = models.OrderStatus.confirmed
            order.confirmed_at = datetime.now(timezone.utc)
            history = models.OrderStatusHistory(
                order_id=order.id,
                previous_status=prev_order_status,
                new_status=models.OrderStatus.confirmed.value,
                actor_role="system",
                reason="Order confirmed upon successful gateway payment",
            )
            db.add(history)

        db.commit()
        db.refresh(payment)
        return payment
    except Exception:
        db.rollback()
        raise


def confirm_receiver_receipt(
    db: Session,
    delivery_id: str,
    actor: models.User,
    notes: Optional[str] = None,
) -> models.Delivery:
    """
    Phase 2 Receiver Delivery Confirmation (NO OTP Required):
      1. Validates authenticated actor is designated buyer or admin.
      2. Row-locks delivery, order, and payment records.
      3. Idempotently rejects duplicate confirmation.
      4. Records delivery timestamp and starts 24-hour dispute / confirmation window.
    """
    delivery_probe = db.query(models.Delivery).filter(models.Delivery.id == delivery_id).first()
    if not delivery_probe:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Delivery record not found")

    # Canonical lock order: Order -> Delivery -> Payment
    order = apply_row_lock(
        db.query(models.Order).filter(models.Order.id == delivery_probe.order_id),
        db,
    ).first()
    if not order:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Order associated with delivery not found")

    delivery = apply_row_lock(
        db.query(models.Delivery).filter(models.Delivery.id == delivery_id),
        db,
    ).first()

    if order.status == models.OrderStatus.cancelled:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Cannot confirm delivery for a cancelled order",
        )

    buyer = order.buyer
    if actor.role != models.UserRole.admin and (not buyer or buyer.user_id != actor.id):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only the designated buyer/receiver can confirm receipt of this delivery",
        )

    if delivery.receiver_confirmed or delivery.status == models.DeliveryStatus.delivered:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Delivery has already been confirmed for this order",
        )

    try:
        now_utc = datetime.now(timezone.utc)
        prev_order_status = order.status.value
        delivery.receiver_confirmed = True
        delivery.confirmed_by_id = actor.id
        delivery.confirmed_at = now_utc
        delivery.status = models.DeliveryStatus.delivered
        delivery.delivered_at = now_utc

        order.status = models.OrderStatus.delivered
        order.delivered_at = now_utc

        history = models.OrderStatusHistory(
            order_id=order.id,
            previous_status=prev_order_status,
            new_status=models.OrderStatus.delivered.value,
            actor_id=actor.id,
            actor_role=actor.role.value,
            reason=notes or "Receiver confirmed delivery receipt (without OTP)",
        )
        db.add(history)

        # Financial lifecycle: initiate 24h buyer confirmation countdown window
        payment = get_or_create_payment(db, order)
        payment = apply_row_lock(
            db.query(models.Payment).filter(models.Payment.id == payment.id),
            db,
        ).first()
        window_hours = settings.dispute_window_hours or settings.buyer_confirmation_period_hours
        payment.buyer_confirmation_deadline = now_utc + timedelta(hours=window_hours)
        prev_status = payment.status
        if prev_status not in (
            models.PaymentStatus.on_hold.value,
            models.PaymentStatus.refunded.value,
            models.PaymentStatus.settled.value,
        ):
            payment.status = models.PaymentStatus.awaiting_buyer_confirmation.value

            _add_ledger_entry_once(
                db,
                models.PaymentLedgerEntry(
                    payment_id=payment.id,
                    order_id=order.id,
                    previous_status=prev_status,
                    new_status=models.PaymentStatus.awaiting_buyer_confirmation.value,
                    amount=payment.total_amount,
                    amount_paise=payment.amount_paise,
                    currency="INR",
                    actor_id=actor.id,
                    actor_type="receiver",
                    reason=f"Delivery confirmed; {window_hours}h dispute/confirmation window started before payment release",
                    idempotency_key=f"delivered:{payment.id}",
                ),
            )

        db.commit()
        db.refresh(delivery)
        return delivery
    except Exception:
        db.rollback()
        raise


def evaluate_payment_release_eligibility(db: Session, payment: models.Payment) -> bool:
    """
    Evaluates whether payment has fulfilled all conditions for financial release:
      1. Payment is held in escrow (paid / awaiting_buyer_confirmation / eligible_for_release) and not on hold.
      2. Order is delivered with a valid delivered_at timestamp.
      3. 24-hour buyer confirmation / dispute window has elapsed.
      4. No active dispute (OPEN / UNDER_REVIEW) exists on the order.
    Uses canonical Order -> Payment -> Dispute lock ordering to prevent AB-BA deadlocks.
    """
    order = apply_row_lock(
        db.query(models.Order).filter(models.Order.id == payment.order_id),
        db,
    ).first()
    payment = apply_row_lock(
        db.query(models.Payment).filter(models.Payment.id == payment.id),
        db,
    ).first()
    if not payment or payment.is_on_hold:
        return False

    if payment.status in (
        models.PaymentStatus.pending.value,
        models.PaymentStatus.payment_initiated.value,
        models.PaymentStatus.failed.value,
        models.PaymentStatus.cancelled.value,
        models.PaymentStatus.refunded.value,
        models.PaymentStatus.settled.value,
    ):
        return False

    if not order or not order.delivered_at:
        return False

    now_utc = datetime.now(timezone.utc)
    delivered_utc = _to_utc(order.delivered_at)
    deadline = _to_utc(payment.buyer_confirmation_deadline)
    if deadline is None and delivered_utc is not None:
        deadline = delivered_utc + timedelta(hours=settings.dispute_window_hours)

    if deadline and now_utc < deadline:
        return False

    # Check and lock for active dispute
    dispute = apply_row_lock(
        db.query(models.Dispute).filter(models.Dispute.order_id == order.id),
        db,
    ).first()
    if dispute and dispute.status in (models.DisputeStatus.open.value, models.DisputeStatus.under_review.value):
        payment.is_on_hold = True
        payment.hold_reason = f"Active dispute #{dispute.id[:8]} pending review"
        payment.status = models.PaymentStatus.on_hold.value
        payment.processing_owner = None
        payment.processing_started_at = None
        db.commit()
        return False

    if payment.status in (
        models.PaymentStatus.awaiting_buyer_confirmation.value,
        models.PaymentStatus.paid.value,
    ):
        prev = payment.status
        payment.status = models.PaymentStatus.eligible_for_release.value
        _add_ledger_entry_once(
            db,
            models.PaymentLedgerEntry(
                payment_id=payment.id,
                order_id=order.id,
                previous_status=prev,
                new_status=models.PaymentStatus.eligible_for_release.value,
                amount=payment.total_amount,
                amount_paise=payment.amount_paise,
                currency="INR",
                actor_type="system",
                reason="24-hour dispute window elapsed with no active dispute; eligible for escrow release",
                idempotency_key=f"eligible:{payment.id}",
            ),
        )
        db.commit()
        db.refresh(payment)
        return True

    return payment.status == models.PaymentStatus.eligible_for_release.value


def refund_payment(
    db: Session,
    payment_id: str,
    actor: models.User,
    amount_inr: Optional[float] = None,
    reason: str = "Dispute resolution",
) -> models.Payment:
    """
    Initiates idempotent refund with gateway provider and records append-only ledger entry.
    """
    if actor.role not in (models.UserRole.admin, models.UserRole.reviewer):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Only admins or reviewers can issue refunds")

    payment = apply_row_lock(
        db.query(models.Payment).filter(models.Payment.id == payment_id),
        db,
    ).first()
    if not payment:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Payment not found")

    if payment.status == models.PaymentStatus.refunded.value:
        return payment  # Idempotent no-op

    if payment.status == models.PaymentStatus.settled.value:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Cannot refund a payment that has already been settled",
        )

    gateway = get_payment_gateway(payment.gateway_provider)
    refund_amount = amount_inr if amount_inr is not None else payment.total_amount
    if refund_amount <= 0 or refund_amount > payment.total_amount:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Refund amount must be between 0 and {payment.total_amount}",
        )

    refund_resp = gateway.create_refund(
        gateway_payment_id=payment.gateway_payment_id or "mock_pay_id",
        amount_inr=refund_amount,
        notes={"reason": reason, "refunded_by": actor.id},
    )

    try:
        prev_status = payment.status
        payment.gateway_refund_id = refund_resp.get("gateway_refund_id")
        payment.is_on_hold = False
        payment.status = models.PaymentStatus.refunded.value
        payment.refunded_amount_paise = int(round(refund_amount * 100))

        _add_ledger_entry_once(
            db,
            models.PaymentLedgerEntry(
                payment_id=payment.id,
                order_id=payment.order_id,
                previous_status=prev_status,
                new_status=models.PaymentStatus.refunded.value,
                amount=refund_amount,
                amount_paise=payment.refunded_amount_paise,
                currency="INR",
                actor_id=actor.id,
                actor_type=actor.role.value,
                reason=f"Refund processed: {reason}",
                gateway_reference=payment.gateway_refund_id,
                idempotency_key=f"refund:{payment.id}",
            ),
        )
        db.commit()
        db.refresh(payment)
        return payment
    except Exception:
        db.rollback()
        raise


# ---------- Phase 1 Compatibility & Escrow Settlement Helpers ----------

def confirm_delivery(db: Session, order: models.Order, otp: str) -> models.Delivery:
    """
    PHASE 1 BACKWARD COMPATIBILITY: Legacy delivery confirmation via 6-digit OTP.
    """
    delivery = apply_row_lock(
        db.query(models.Delivery).filter(models.Delivery.order_id == order.id),
        db,
    ).first()
    if not delivery:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No delivery record found for this order",
        )
    if delivery.status == models.DeliveryStatus.delivered or delivery.receiver_confirmed:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Delivery has already been confirmed for this order",
        )
    if delivery.otp != otp.strip():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid OTP provided",
        )

    try:
        now_utc = datetime.now(timezone.utc)
        delivery.status = models.DeliveryStatus.delivered
        delivery.delivered_at = now_utc
        delivery.receiver_confirmed = True
        order.status = models.OrderStatus.delivered
        order.delivered_at = now_utc
        db.flush()

        settle_payment(db, order)

        db.commit()
        db.refresh(delivery)
        return delivery
    except Exception:
        db.rollback()
        raise


def settle_payment(db: Session, order: models.Order) -> models.Payment:
    """
    IDEMPOTENT 3-WAY ESCROW SETTLEMENT:
      Splits total order amount into:
        - Farmer share: Gross produce value minus platform fee percentage
        - Logistics share: Agreed freight delivery cost
        - Platform revenue: Platform produce fee + logistics markup
      Enforces canonical Order -> Payment -> Dispute lock order and blocks settlement
      when disputed, on-hold, or refunded without duplicate ledger entries.
    """
    locked_order = apply_row_lock(
        db.query(models.Order).filter(models.Order.id == order.id),
        db,
    ).first()
    if locked_order is not None:
        order = locked_order

    payment = apply_row_lock(
        db.query(models.Payment).filter(models.Payment.order_id == order.id),
        db,
    ).first()

    if payment and payment.status == models.PaymentStatus.settled.value:
        return payment  # Idempotent no-op: never create duplicate settlement ledger entries

    if payment and payment.is_on_hold:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Cannot settle payment while held: {payment.hold_reason or 'Active dispute hold'}",
        )

    if payment and payment.status in (
        models.PaymentStatus.refunded.value,
        models.PaymentStatus.cancelled.value,
        models.PaymentStatus.failed.value,
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Cannot settle payment in '{payment.status}' state",
        )

    active_dispute = apply_row_lock(
        db.query(models.Dispute).filter(
            models.Dispute.order_id == order.id,
            models.Dispute.status.in_([models.DisputeStatus.open.value, models.DisputeStatus.under_review.value]),
        ),
        db,
    ).first()
    if active_dispute:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Cannot settle payment while an active dispute exists on this order",
        )

    delivery = order.delivery
    logistics_cost = delivery.delivery_cost if (delivery and delivery.delivery_cost is not None) else 0.0

    platform_fee_from_produce = round(order.total_amount * settings.platform_fee_percent / 100.0, 2)
    logistics_markup = round(logistics_cost * settings.logistics_share_percent / 100.0, 2)

    farmer_share = round(order.total_amount - platform_fee_from_produce, 2)
    logistics_share = round(logistics_cost, 2)
    platform_fee = round(platform_fee_from_produce + logistics_markup, 2)

    shares = _calculate_shares_paise(order)
    prev_status = payment.status if payment else None
    now_utc = datetime.now(timezone.utc)

    if not payment:
        payment = models.Payment(
            order_id=order.id,
            total_amount=order.total_amount,
            amount_paise=shares["amount_paise"],
            platform_fee=platform_fee,
            platform_fee_paise=shares["platform_fee_paise"],
            logistics_share=logistics_share,
            logistics_share_paise=shares["logistics_share_paise"],
            farmer_share=farmer_share,
            farmer_share_paise=shares["farmer_share_paise"],
            status=models.PaymentStatus.settled.value,
            settled_at=now_utc,
        )
        db.add(payment)
        db.flush()
    else:
        payment.total_amount = order.total_amount
        payment.amount_paise = shares["amount_paise"]
        payment.platform_fee = platform_fee
        payment.platform_fee_paise = shares["platform_fee_paise"]
        payment.logistics_share = logistics_share
        payment.logistics_share_paise = shares["logistics_share_paise"]
        payment.farmer_share = farmer_share
        payment.farmer_share_paise = shares["farmer_share_paise"]
        payment.status = models.PaymentStatus.settled.value
        payment.processing_owner = None
        payment.processing_started_at = None
        payment.next_retry_at = None
        payment.last_release_error = None
        payment.settled_at = now_utc

    order.status = models.OrderStatus.paid

    _add_ledger_entry_once(
        db,
        models.PaymentLedgerEntry(
            payment_id=payment.id,
            order_id=order.id,
            previous_status=prev_status,
            new_status=models.PaymentStatus.settled.value,
            amount=order.total_amount,
            amount_paise=shares["amount_paise"],
            currency="INR",
            actor_type="system",
            reason="Atomic 3-way escrow payment release & ledger settlement completed",
            idempotency_key=f"settle:{payment.id}",
        ),
    )

    db.flush()
    return payment


def settle_payout(db: Session, payment_id: str) -> models.Payment:
    """Idempotent helper to settle payout by payment ID with canonical Order -> Payment lock order."""
    payment_probe = db.query(models.Payment).filter(models.Payment.id == payment_id).first()
    if not payment_probe:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Payment not found")

    if payment_probe.status == models.PaymentStatus.settled.value:
        return payment_probe

    try:
        order = apply_row_lock(
            db.query(models.Order).filter(models.Order.id == payment_probe.order_id),
            db,
        ).first()
        res = settle_payment(db, order)
        db.commit()
        db.refresh(res)
        return res
    except Exception:
        db.rollback()
        raise


def _eligible_payment_filters(now_utc: datetime, stale_cutoff: datetime, max_attempts: int):
    return (
        models.Payment.status.in_([
            models.PaymentStatus.awaiting_buyer_confirmation.value,
            models.PaymentStatus.paid.value,
            models.PaymentStatus.eligible_for_release.value,
        ]),
        models.Payment.is_on_hold == False,  # noqa: E712
        models.Payment.auto_release_attempts < max_attempts,
        or_(
            models.Payment.next_retry_at.is_(None),
            models.Payment.next_retry_at <= now_utc,
        ),
        or_(
            models.Payment.processing_started_at.is_(None),
            models.Payment.processing_started_at < stale_cutoff,
        ),
    )


def _claim_next_payment_for_release(
    session_factory: Callable[[], Session],
    worker_tag: str,
    lease_seconds: int,
    max_attempts: int,
) -> Optional[tuple[str, str]]:
    """
    Atomically claim one eligible escrow payment using PostgreSQL SKIP LOCKED.
    Automatically recovers stale claims left behind by crashed workers past lease_seconds.
    """
    db = session_factory()
    try:
        now_utc = datetime.now(timezone.utc)
        stale_cutoff = now_utc - timedelta(seconds=max(1, lease_seconds))
        q = (
            db.query(models.Payment)
            .join(models.Order, models.Payment.order_id == models.Order.id)
            .filter(
                *_eligible_payment_filters(now_utc, stale_cutoff, max_attempts),
                models.Order.delivered_at.isnot(None),
                or_(
                    models.Payment.buyer_confirmation_deadline.is_(None),
                    models.Payment.buyer_confirmation_deadline <= now_utc,
                ),
            )
            .order_by(models.Payment.created_at.asc())
        )
        payment = apply_row_lock(q, db, skip_locked=True).first()
        if not payment:
            return None

        payment.processing_owner = worker_tag
        payment.processing_started_at = now_utc
        db.commit()
        return (payment.id, payment.order_id)
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def _release_single_payment(
    work_db: Session,
    pay_id: str,
    order_id: str,
    worker_tag: str,
    enforce_owner: bool,
    retry_base_seconds: int,
    summary: Dict[str, int],
) -> None:
    """Process one claimed escrow payment using canonical Order -> Payment -> Dispute locking."""
    summary["checked"] += 1
    try:
        order = apply_row_lock(
            work_db.query(models.Order).filter(models.Order.id == order_id),
            work_db,
        ).first()
        payment = apply_row_lock(
            work_db.query(models.Payment).filter(models.Payment.id == pay_id),
            work_db,
        ).first()
        if not payment:
            summary["skipped"] += 1
            return

        if enforce_owner and payment.processing_owner not in (worker_tag, None):
            summary["skipped"] += 1
            return

        if payment.status == models.PaymentStatus.settled.value:
            payment.processing_owner = None
            payment.processing_started_at = None
            work_db.commit()
            summary["skipped"] += 1
            return

        if payment.is_on_hold:
            payment.processing_owner = None
            payment.processing_started_at = None
            work_db.commit()
            summary["held_by_dispute"] += 1
            return

        if not order or not order.delivered_at:
            payment.processing_owner = None
            payment.processing_started_at = None
            work_db.commit()
            summary["skipped"] += 1
            return

        dispute = apply_row_lock(
            work_db.query(models.Dispute).filter(models.Dispute.order_id == order.id),
            work_db,
        ).first()
        if dispute and dispute.status in (models.DisputeStatus.open.value, models.DisputeStatus.under_review.value):
            payment.is_on_hold = True
            payment.hold_reason = f"Active dispute #{dispute.id[:8]} pending review"
            payment.status = models.PaymentStatus.on_hold.value
            payment.processing_owner = None
            payment.processing_started_at = None
            work_db.commit()
            summary["held_by_dispute"] += 1
            return

        now_utc = datetime.now(timezone.utc)
        deadline = _to_utc(payment.buyer_confirmation_deadline)
        if deadline is None:
            deadline = _to_utc(order.delivered_at) + timedelta(hours=settings.dispute_window_hours)

        if now_utc < deadline:
            payment.processing_owner = None
            payment.processing_started_at = None
            work_db.commit()
            summary["skipped"] += 1
            return

        if payment.status != models.PaymentStatus.eligible_for_release.value:
            prev = payment.status
            payment.status = models.PaymentStatus.eligible_for_release.value
            _add_ledger_entry_once(
                work_db,
                models.PaymentLedgerEntry(
                    payment_id=payment.id,
                    order_id=order.id,
                    previous_status=prev,
                    new_status=models.PaymentStatus.eligible_for_release.value,
                    amount=payment.total_amount,
                    amount_paise=payment.amount_paise,
                    currency="INR",
                    actor_type="system",
                    reason="24-hour dispute window elapsed; auto-marked eligible for escrow release",
                    idempotency_key=f"eligible:{payment.id}",
                ),
            )
            work_db.flush()

        payment.auto_release_attempts = (payment.auto_release_attempts or 0) + 1
        payment.last_release_attempt_at = now_utc
        settle_payment(work_db, order)
        work_db.commit()
        summary["released"] += 1

    except Exception as exc:
        work_db.rollback()
        summary["failed"] += 1
        logger.error("Automatic escrow release failed for payment %s (worker=%s): %s", pay_id, worker_tag, exc)
        try:
            err_payment = work_db.query(models.Payment).filter(models.Payment.id == pay_id).first()
            if err_payment:
                attempts = (err_payment.auto_release_attempts or 0) + 1
                err_payment.auto_release_attempts = attempts
                now_utc = datetime.now(timezone.utc)
                err_payment.last_release_attempt_at = now_utc
                err_payment.last_release_error = str(exc)[:500]
                backoff_sec = min(max(1, retry_base_seconds) * (2 ** max(0, attempts - 1)), 3600)
                err_payment.next_retry_at = now_utc + timedelta(seconds=backoff_sec)
                err_payment.processing_owner = None
                err_payment.processing_started_at = None
                work_db.commit()
        except Exception:
            work_db.rollback()


def process_eligible_escrow_releases(
    db: Optional[Session] = None,
    session_factory: Optional[Callable[[], Session]] = None,
    worker_id: Optional[str] = None,
    max_batch: int = 100,
) -> Dict[str, int]:
    """
    Restart-resilient, Multi-Worker Safe Automatic 24-Hour Escrow Release Processor.
    On PostgreSQL with session_factory, atomically claims rows via FOR UPDATE SKIP LOCKED
    with lease tracking (stale crash recovery) and bounded exponential retry backoff,
    then settles under canonical Order -> Payment -> Dispute row locks.
    """
    summary = {"checked": 0, "released": 0, "held_by_dispute": 0, "skipped": 0, "failed": 0}
    worker_tag = worker_id or settings.escrow_worker_id or f"worker-{os.getpid()}-{threading.get_ident()}"
    lease_seconds = int(getattr(settings, "escrow_claim_lease_seconds", 300))
    max_attempts = int(getattr(settings, "escrow_max_release_attempts", 10))
    retry_base_seconds = int(getattr(settings, "escrow_retry_base_seconds", 30))

    if db is not None and session_factory is None:
        now_utc = datetime.now(timezone.utc)
        stale_cutoff = now_utc - timedelta(seconds=max(1, lease_seconds))
        candidate_rows = (
            db.query(models.Payment.id, models.Payment.order_id)
            .join(models.Order, models.Payment.order_id == models.Order.id)
            .filter(
                *_eligible_payment_filters(now_utc, stale_cutoff, max_attempts),
                models.Order.delivered_at.isnot(None),
            )
            .limit(max_batch)
            .all()
        )
        for pay_id, order_id in candidate_rows:
            _release_single_payment(
                work_db=db,
                pay_id=pay_id,
                order_id=order_id,
                worker_tag=worker_tag,
                enforce_owner=False,
                retry_base_seconds=retry_base_seconds,
                summary=summary,
            )
        return summary

    if session_factory is None:
        from ..database import SessionLocal
        session_factory = SessionLocal

    processed_in_pass = 0
    seen_ids = set()
    while processed_in_pass < max_batch:
        claimed = _claim_next_payment_for_release(
            session_factory=session_factory,
            worker_tag=worker_tag,
            lease_seconds=lease_seconds,
            max_attempts=max_attempts,
        )
        if not claimed:
            break
        pay_id, order_id = claimed
        if pay_id in seen_ids:
            break
        seen_ids.add(pay_id)
        processed_in_pass += 1

        work_db = session_factory()
        try:
            _release_single_payment(
                work_db=work_db,
                pay_id=pay_id,
                order_id=order_id,
                worker_tag=worker_tag,
                enforce_owner=True,
                retry_base_seconds=retry_base_seconds,
                summary=summary,
            )
        finally:
            work_db.close()

    return summary
