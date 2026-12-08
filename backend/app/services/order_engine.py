"""
Smart Order Engine
Primary Maintainer: Lakshya Raj Malviya (Backend Lead)
Extended for Phase 2 & Phase 4:
  - 5-State Canonical Order Lifecycle (PLACED -> CONFIRMED -> PROCESSING -> SHIPPED -> DELIVERED)
  - Role-based transition validation & immutable OrderStatusHistory
  - Server-side PIN code serviceability & Shared Drop Point capacity validation
  - Concurrency-Safe Atomic SQL Inventory Deductions + Row-Level Locking (SELECT FOR UPDATE)
  - Order Idempotency Protection & Transactional Rollback Safeguards
  - Cancellation with automatic inventory, batch capacity & payment rollback
  - Order tracking with 24h dispute eligibility computation
"""

from typing import List, Optional, Any, Dict
from datetime import datetime, timezone, timedelta
from fastapi import HTTPException, status
from sqlalchemy import update, case
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .. import models, schemas
from ..config import settings
from ..database import apply_row_lock
from ..utils.geo import clean_pincode
from .logistics_engine import assign_logistics_for_order
from .batch_engine import try_batch_individual_order, parse_slot_details
from .payment_engine import _add_ledger_entry_once
from .produce_engine import compute_produce_freshness
from .serviceability_engine import evaluate_serviceability

# Valid state transition rules
VALID_TRANSITIONS = {
    # Phase 2 Canonical transitions
    models.OrderStatus.placed: [models.OrderStatus.confirmed, models.OrderStatus.matched, models.OrderStatus.batched, models.OrderStatus.cancelled],
    models.OrderStatus.confirmed: [models.OrderStatus.processing, models.OrderStatus.cancelled],
    models.OrderStatus.processing: [models.OrderStatus.shipped, models.OrderStatus.cancelled],
    models.OrderStatus.shipped: [models.OrderStatus.delivered],
    # Phase 1 Legacy transitions
    models.OrderStatus.matched: [models.OrderStatus.confirmed, models.OrderStatus.batched, models.OrderStatus.out_for_delivery, models.OrderStatus.shipped, models.OrderStatus.cancelled],
    models.OrderStatus.batched: [models.OrderStatus.confirmed, models.OrderStatus.processing, models.OrderStatus.out_for_delivery, models.OrderStatus.shipped, models.OrderStatus.cancelled],
    models.OrderStatus.out_for_delivery: [models.OrderStatus.delivered, models.OrderStatus.shipped],
    models.OrderStatus.delivered: [models.OrderStatus.paid],
    models.OrderStatus.paid: [],
    models.OrderStatus.cancelled: [],
}


def _normalize_status(val: Any) -> models.OrderStatus:
    """Normalize lowercase or uppercase status input to canonical OrderStatus."""
    if isinstance(val, models.OrderStatus):
        return val
    clean = (val.value if hasattr(val, "value") else str(val)).lower().strip()
    try:
        return models.OrderStatus(clean)
    except ValueError:
        for s in models.OrderStatus:
            if s.value.lower() == clean:
                return s
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Unknown order status: '{val}'",
        )


def create_order(db: Session, buyer: models.BuyerProfile, payload: schemas.OrderCreate) -> models.Order:
    """
    Implements:
      IDEMPOTENCY CHECK -> SERVICEABILITY & DROP-POINT VALIDATION ->
      ROW-LOCKED ATOMIC INVENTORY RESERVATION -> BATCH/LOGISTICS -> COMMIT
    Guaranteed single atomic transaction with full rollback on any failure.
    """
    if not payload.items:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Order must contain at least one item",
        )

    # 0. Idempotency check to prevent duplicate order creation on retries/double-clicks
    idem_key = payload.idempotency_key.strip() if payload.idempotency_key else None
    if idem_key:
        existing_order = (
            db.query(models.Order)
            .filter(models.Order.buyer_id == buyer.id, models.Order.idempotency_key == idem_key)
            .first()
        )
        if existing_order:
            return existing_order

    # Aggregate duplicate produce_id lines and validate positive quantities
    aggregated_qty: Dict[str, float] = {}
    for item in payload.items:
        if item.quantity <= 0:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Quantity must be greater than zero",
            )
        aggregated_qty[item.produce_id] = aggregated_qty.get(item.produce_id, 0.0) + float(item.quantity)

    # 1. Clean & Validate Address / Serviceability
    pincode = clean_pincode(payload.pincode) or clean_pincode(buyer.pincode)
    mode = payload.delivery_mode.value if hasattr(payload.delivery_mode, "value") else str(payload.delivery_mode)

    zone = None
    if pincode:
        service_eval = evaluate_serviceability(db, pincode=pincode, delivery_mode=mode)
        if not service_eval.serviceable:
            reasons_text = "; ".join(service_eval.reasons) or "Location not serviceable"
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Delivery is not serviceable for PIN {pincode}: {reasons_text}",
            )
        if service_eval.zone_id:
            zone = db.query(models.DeliveryZone).filter(models.DeliveryZone.id == service_eval.zone_id).first()

    # If shared drop point requested, verify drop point exists, is active, and matches zone
    drop_point = None
    if mode == "shared_drop_point":
        if not payload.drop_point_id:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="A valid drop_point_id is required for shared drop-point delivery",
            )
        drop_point = apply_row_lock(
            db.query(models.SharedDropPoint).filter(models.SharedDropPoint.id == payload.drop_point_id),
            db,
        ).first()
        if not drop_point or not drop_point.is_active:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Selected shared drop point is invalid or inactive",
            )
        if zone and drop_point.zone_id != zone.id:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Selected drop point does not belong to the serviceable zone for this PIN code",
            )
        if drop_point.capacity_orders is not None:
            active_dp_orders = (
                db.query(models.Order)
                .filter(
                    models.Order.drop_point_id == drop_point.id,
                    models.Order.delivery_slot == payload.delivery_slot,
                    models.Order.status != models.OrderStatus.cancelled,
                )
                .count()
            )
            if active_dp_orders + 1 > drop_point.capacity_orders:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Selected shared drop point '{drop_point.name}' has reached capacity for slot {payload.delivery_slot}.",
                )

    _, _, _, slot_end = parse_slot_details(payload.delivery_slot)
    now_utc = datetime.now(timezone.utc)

    try:
        order = models.Order(
            buyer_id=buyer.id,
            order_type=payload.order_type,
            delivery_mode=mode,
            delivery_location=payload.delivery_location,
            address_line=payload.address_line,
            pincode=pincode,
            city=payload.city or (drop_point.city if drop_point else None),
            district=payload.district or (drop_point.district if drop_point else None),
            state=payload.state or (drop_point.state if drop_point else None),
            drop_point_id=drop_point.id if drop_point else None,
            zone_id=zone.id if zone else None,
            latitude=payload.latitude or (drop_point.latitude if drop_point else None),
            longitude=payload.longitude or (drop_point.longitude if drop_point else None),
            delivery_slot=payload.delivery_slot,
            idempotency_key=idem_key,
            status=models.OrderStatus.placed,
        )
        db.add(order)
        db.flush()

        total_amount = 0.0
        total_weight = 0.0

        # Lock produce rows in deterministic sorted order to prevent deadlocks
        for produce_id in sorted(aggregated_qty.keys()):
            req_qty = aggregated_qty[produce_id]

            produce_q = db.query(models.Produce).filter(models.Produce.id == produce_id)
            produce = apply_row_lock(produce_q, db).first()

            if not produce:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=f"Produce item {produce_id} not found",
                )
            if produce.status == models.ProduceStatus.sold_out:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"{produce.product_name} is currently sold out",
                )

            # Perishability check before allocating inventory
            expiry_dt, is_expired, _ = compute_produce_freshness(produce, reference_dt=now_utc)
            if is_expired:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"{produce.product_name} has expired and cannot be ordered",
                )
            if slot_end is not None and expiry_dt is not None:
                slot_end_utc = slot_end if slot_end.tzinfo is not None else slot_end.replace(tzinfo=timezone.utc)
                if expiry_dt < slot_end_utc:
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail=f"{produce.product_name} expires ({expiry_dt.date().isoformat()}) before requested delivery slot",
                    )

            # Atomic conditional SQL UPDATE (prevents race conditions & negative stock)
            upd = (
                update(models.Produce)
                .where(
                    models.Produce.id == produce.id,
                    models.Produce.quantity_available >= req_qty,
                    models.Produce.status != models.ProduceStatus.sold_out,
                )
                .values(
                    quantity_available=models.Produce.quantity_available - req_qty,
                    status=case(
                        (models.Produce.quantity_available - req_qty <= 0, models.ProduceStatus.sold_out),
                        else_=models.Produce.status,
                    ),
                )
            )
            result = db.execute(upd)
            if result.rowcount == 0:
                db.refresh(produce)
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Only {produce.quantity_available} {produce.unit} of {produce.product_name} available",
                )

            db.expire(produce)

            subtotal = round(req_qty * produce.price_per_unit, 2)
            order_item = models.OrderItem(
                order_id=order.id,
                produce_id=produce.id,
                quantity=req_qty,
                unit_price=produce.price_per_unit,
                subtotal=subtotal,
            )
            db.add(order_item)

            total_amount += subtotal
            total_weight += req_qty

        order.total_amount = round(total_amount, 2)
        db.flush()

        # Initial order status history
        history = models.OrderStatusHistory(
            order_id=order.id,
            previous_status=None,
            new_status=models.OrderStatus.placed.value,
            actor_id=buyer.user_id,
            actor_role="buyer",
            reason="Order placed successfully",
        )
        db.add(history)

        # Branch according to order type
        if payload.order_type == models.OrderType.bulk:
            order.status = models.OrderStatus.confirmed
            order.confirmed_at = datetime.now(timezone.utc)
            assign_logistics_for_order(db, order, total_weight)
        else:
            # Individual order: smart batching
            try_batch_individual_order(db, order, total_weight)

        db.commit()
        db.refresh(order)
        return order

    except IntegrityError as int_err:
        db.rollback()
        if idem_key:
            existing_order = (
                db.query(models.Order)
                .filter(models.Order.buyer_id == buyer.id, models.Order.idempotency_key == idem_key)
                .first()
            )
            if existing_order:
                return existing_order
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Order integrity conflict: {int_err}",
        )
    except HTTPException:
        db.rollback()
        raise
    except Exception:
        db.rollback()
        raise


def transition_order_status(
    db: Session,
    order: Optional[models.Order] = None,
    target_status: str = "",
    actor: Optional[models.User] = None,
    reason: Optional[str] = None,
    order_id: Optional[str] = None,
    new_status: Optional[Any] = None,
) -> models.Order:
    """
    Centralized State Transition Validation & Enforcement:
      PLACED -> CONFIRMED -> PROCESSING -> SHIPPED -> DELIVERED
    Enforces role permissions, ownership checks, and maintains audit history.
    """
    target_id = order.id if order is not None else order_id
    if target_id:
        order = apply_row_lock(
            db.query(models.Order).filter(models.Order.id == target_id),
            db,
        ).first()
    if not order:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Order not found")

    if actor is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Authentication required")

    target = target_status or new_status or ""
    new_st = _normalize_status(target)
    curr_status = order.status

    if curr_status == new_st:
        return order  # Idempotent no-op

    # Check validity of transition
    valid_targets = VALID_TRANSITIONS.get(curr_status, [])
    if new_st not in valid_targets and actor.role != models.UserRole.admin:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Invalid order transition from '{curr_status.value}' to '{new_st.value}'",
        )

    now_utc = datetime.now(timezone.utc)

    # Ownership check for farmers
    if actor.role == models.UserRole.farmer:
        farmer_profile = db.query(models.FarmerProfile).filter(models.FarmerProfile.user_id == actor.id).first()
        order_farmer_ids = {
            item.produce.farmer_id
            for item in order.items
            if item.produce is not None
        }
        if not farmer_profile or (order_farmer_ids and farmer_profile.id not in order_farmer_ids):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Farmers can only transition orders containing their own produce",
            )

    if new_st == models.OrderStatus.confirmed:
        if actor.role not in (models.UserRole.farmer, models.UserRole.admin):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Only farmers or admins can confirm an order")
        order.confirmed_at = now_utc

    elif new_st == models.OrderStatus.processing:
        if actor.role not in (models.UserRole.farmer, models.UserRole.admin):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Only farmers or admins can mark an order as processing")
        order.processing_at = now_utc

    elif new_st == models.OrderStatus.shipped:
        if actor.role not in (models.UserRole.logistics, models.UserRole.admin):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Only logistics partners or admins can mark an order as shipped")
        order.shipped_at = now_utc

        delivery = db.query(models.Delivery).filter(models.Delivery.order_id == order.id).first()
        if not delivery:
            delivery = models.Delivery(
                order_id=order.id,
                delivery_mode=order.delivery_mode or "home_delivery",
                drop_point_id=order.drop_point_id,
                status=models.DeliveryStatus.in_transit,
            )
            db.add(delivery)
        else:
            delivery.status = models.DeliveryStatus.in_transit

    elif new_st == models.OrderStatus.delivered:
        if actor.role != models.UserRole.admin:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Delivery state must be confirmed by the authorized receiver via the delivery confirmation endpoint",
            )
        order.delivered_at = now_utc

    elif new_st == models.OrderStatus.cancelled:
        return cancel_order(db, order, actor, reason=reason)

    try:
        history = models.OrderStatusHistory(
            order_id=order.id,
            previous_status=curr_status.value,
            new_status=new_st.value,
            actor_id=actor.id,
            actor_role=actor.role.value,
            reason=reason or f"Transitioned to {new_st.value}",
        )
        db.add(history)
        order.status = new_st
        db.commit()
        db.refresh(order)
        return order
    except Exception:
        db.rollback()
        raise


def cancel_order(
    db: Session,
    order: Optional[models.Order] = None,
    actor: Optional[models.User] = None,
    reason: Optional[str] = None,
    order_id: Optional[str] = None,
) -> models.Order:
    """
    Atomically cancels order, rolling back inventory, releasing batch capacity,
    and voiding/refunding any held payment cleanly.
    """
    target_id = order.id if order is not None else order_id
    if target_id:
        order = apply_row_lock(
            db.query(models.Order).filter(models.Order.id == target_id),
            db,
        ).first()
    if not order:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Order not found")

    if actor is not None and actor.role == models.UserRole.buyer:
        buyer_profile = db.query(models.BuyerProfile).filter(models.BuyerProfile.user_id == actor.id).first()
        if not buyer_profile or order.buyer_id != buyer_profile.id:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="You can only cancel your own orders")

    if order.status == models.OrderStatus.cancelled:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Order has already been cancelled.",
        )

    if order.status in (models.OrderStatus.shipped, models.OrderStatus.delivered, models.OrderStatus.paid):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Cannot cancel order in '{order.status.value}' state.",
        )

    try:
        # Atomically roll back reserved inventory in deterministic order
        for item in sorted(order.items, key=lambda i: i.produce_id):
            db.execute(
                update(models.Produce)
                .where(models.Produce.id == item.produce_id)
                .values(
                    quantity_available=models.Produce.quantity_available + item.quantity,
                    status=models.ProduceStatus.available,
                )
            )
            if item.produce:
                db.expire(item.produce)

        # Release batch capacity if assigned
        if order.batch_id:
            batch = apply_row_lock(
                db.query(models.DeliveryBatch).filter(models.DeliveryBatch.id == order.batch_id),
                db,
            ).first()
            if batch:
                order_weight = sum(i.quantity for i in order.items)
                batch.total_weight_kg = max(0.0, batch.total_weight_kg - order_weight)
                if batch.current_order_count and batch.current_order_count > 0:
                    batch.current_order_count -= 1
                if batch.status == "full":
                    batch.status = "open"

        # Handle any existing payment record consistently
        payment = apply_row_lock(
            db.query(models.Payment).filter(models.Payment.order_id == order.id),
            db,
        ).first()
        if payment and payment.status not in (
            models.PaymentStatus.refunded.value,
            models.PaymentStatus.cancelled.value,
        ):
            prev_pay_status = payment.status
            if prev_pay_status in (
                models.PaymentStatus.paid.value,
                models.PaymentStatus.awaiting_buyer_confirmation.value,
                models.PaymentStatus.eligible_for_release.value,
                models.PaymentStatus.on_hold.value,
            ):
                new_pay_status = models.PaymentStatus.refunded.value
                payment.refunded_amount_paise = payment.amount_paise
                pay_reason = f"Order cancelled; held payment refunded ({reason or 'Cancelled'})"
            else:
                new_pay_status = models.PaymentStatus.cancelled.value
                pay_reason = f"Order cancelled; pending payment voided ({reason or 'Cancelled'})"

            payment.is_on_hold = False
            payment.status = new_pay_status
            _add_ledger_entry_once(
                db,
                models.PaymentLedgerEntry(
                    payment_id=payment.id,
                    order_id=order.id,
                    previous_status=prev_pay_status,
                    new_status=new_pay_status,
                    amount=payment.total_amount,
                    amount_paise=payment.amount_paise,
                    currency="INR",
                    actor_id=actor.id if actor else None,
                    actor_type=actor.role.value if actor else "system",
                    reason=pay_reason,
                    idempotency_key=f"cancel:{payment.id}",
                ),
            )

        prev = order.status.value
        order.status = models.OrderStatus.cancelled

        history = models.OrderStatusHistory(
            order_id=order.id,
            previous_status=prev,
            new_status=models.OrderStatus.cancelled.value,
            actor_id=actor.id if actor else None,
            actor_role=actor.role.value if actor else "system",
            reason=reason or "Order cancelled",
        )
        db.add(history)

        db.commit()
        db.refresh(order)
        return order
    except Exception:
        db.rollback()
        raise


def get_order_tracking(db: Session, order: models.Order) -> schemas.OrderTrackingOut:
    """
    Synthesize complete order progress, delivery mode, drop point,
    history, payment status, dispute details, and dispute eligibility.
    """
    now_utc = datetime.now(timezone.utc)
    is_dispute_eligible = False
    remaining_hours = None

    if order.delivered_at:
        del_time = order.delivered_at
        if del_time.tzinfo is None:
            del_time = del_time.replace(tzinfo=timezone.utc)
        elapsed = now_utc - del_time
        max_window = timedelta(hours=settings.dispute_window_hours)
        if elapsed <= max_window and not order.dispute:
            is_dispute_eligible = True
            remaining_hours = round(max(0.0, (max_window - elapsed).total_seconds() / 3600.0), 1)

    receiver_pending = (
        order.status in (models.OrderStatus.shipped, models.OrderStatus.out_for_delivery)
        and (not order.delivery or not order.delivery.receiver_confirmed)
    )

    batch_out = schemas.DeliveryBatchOut.model_validate(order.batch) if order.batch else None
    drop_point_out = schemas.SharedDropPointOut.model_validate(order.drop_point) if order.drop_point else None
    history_outs = [schemas.OrderStatusHistoryOut.model_validate(h) for h in order.status_history]
    dispute_out = schemas.DisputeOut.model_validate(order.dispute) if order.dispute else None

    return schemas.OrderTrackingOut(
        order_id=order.id,
        current_status=order.status,
        delivery_mode=order.delivery_mode or "home_delivery",
        delivery_slot=order.delivery_slot,
        delivery_location=order.delivery_location,
        pincode=order.pincode,
        drop_point=drop_point_out,
        batch=batch_out,
        status_history=history_outs,
        receiver_confirmation_pending=receiver_pending,
        dispute_eligible=is_dispute_eligible,
        dispute_remaining_hours=remaining_hours,
        active_dispute=dispute_out,
        payment_status=order.payment.status if order.payment else None,
        payment_held=bool(order.payment and order.payment.is_on_hold),
    )
