"""
Dispute Management Engine
Primary Maintainer: Aparna Jha & Lakshya Raj Malviya
Phase 2 & Phase 4: Handles 24-hour post-delivery dispute submission, photo evidence uploads,
seller response workflow, private authenticated evidence storage, reviewer workflow,
and concurrency-safe payment hold/refund/release integration.
"""

import os
import uuid
from datetime import datetime, timezone, timedelta
from typing import Optional
from fastapi import HTTPException, status
from sqlalchemy.orm import Session

from .. import models, schemas
from ..config import settings
from ..database import apply_row_lock
from .payment_gateways import get_payment_gateway

ALLOWED_MIME_TYPES = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
}
ALLOWED_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp"}

TERMINAL_DISPUTE_STATUSES = {
    models.DisputeStatus.resolved_refund.value,
    models.DisputeStatus.resolved_release.value,
    models.DisputeStatus.rejected.value,
    models.DisputeStatus.cancelled.value,
}


def _ensure_upload_dir():
    """Ensure secure upload storage directory exists."""
    os.makedirs(settings.upload_dir, exist_ok=True)


def _primary_seller_for_order(order: models.Order) -> Optional[models.FarmerProfile]:
    """Return the primary farmer/seller profile associated with an order."""
    for item in order.items:
        if item.produce and item.produce.farmer:
            return item.produce.farmer
    return None


def format_dispute_out(db: Session, dispute: models.Dispute) -> schemas.DisputeOut:
    """Serialize Dispute with buyer and seller context."""
    out = schemas.DisputeOut.model_validate(dispute)
    buyer = dispute.buyer or db.query(models.BuyerProfile).filter(models.BuyerProfile.id == dispute.buyer_id).first()
    if buyer and buyer.user:
        out.buyer_name = buyer.user.name

    seller = dispute.seller
    if not seller and dispute.order:
        seller = _primary_seller_for_order(dispute.order)
    if seller:
        out.seller_id = dispute.seller_id or seller.id
        out.seller_farm_name = seller.farm_or_fpo_name
        if seller.user:
            out.seller_name = seller.user.name
    return out


def submit_dispute(
    db: Session,
    buyer: models.BuyerProfile,
    payload: schemas.DisputeCreate,
) -> models.Dispute:
    """
    Submit a dispute for a delivered order:
      1. Validates order ownership and locks Order & Payment rows.
      2. Validates order is in DELIVERED state.
      3. Validates submission occurs within 24 hours of delivery.
      4. Prevents duplicate disputes on the same order.
      5. Places associated payment on hold immediately and logs ledger entry.
    """
    order = apply_row_lock(
        db.query(models.Order).filter(models.Order.id == payload.order_id),
        db,
    ).first()
    if not order:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Order not found")

    if order.buyer_id != buyer.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You are not authorized to raise a dispute for this order",
        )

    if order.status not in (models.OrderStatus.delivered, models.OrderStatus.paid):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Disputes can only be filed after delivery. Current order status: '{order.status.value}'",
        )

    if not order.delivered_at:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Order delivery timestamp is missing. Cannot verify dispute window.",
        )

    # 24-hour server-side window calculation
    now_utc = datetime.now(timezone.utc)
    del_time = order.delivered_at
    if del_time.tzinfo is None:
        del_time = del_time.replace(tzinfo=timezone.utc)

    max_window = timedelta(hours=settings.dispute_window_hours)
    if (now_utc - del_time) > max_window:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Dispute submission window has expired. Disputes must be filed within {settings.dispute_window_hours} hours of delivery.",
        )

    existing = db.query(models.Dispute).filter(models.Dispute.order_id == order.id).first()
    if existing:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"A dispute (ID: {existing.id}) has already been filed for this order.",
        )

    seller = _primary_seller_for_order(order)

    try:
        dispute = models.Dispute(
            order_id=order.id,
            buyer_id=buyer.id,
            seller_id=seller.id if seller else None,
            reason=payload.reason.value if hasattr(payload.reason, "value") else str(payload.reason),
            description=payload.description.strip(),
            status=models.DisputeStatus.open.value,
        )
        db.add(dispute)
        db.flush()

        # Integrated Payment Protection Hold: Place related payment on hold
        payment = apply_row_lock(
            db.query(models.Payment).filter(models.Payment.order_id == order.id),
            db,
        ).first()
        if payment:
            if payment.status == models.PaymentStatus.settled.value:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Payment has already been settled and cannot be placed on hold",
                )
            payment.is_on_hold = True
            payment.hold_reason = f"Dispute #{dispute.id[:8]} filed: {dispute.reason}"
            payment.processing_owner = None
            payment.processing_started_at = None
            prev_status = payment.status
            payment.status = models.PaymentStatus.on_hold.value

            ledger_entry = models.PaymentLedgerEntry(
                payment_id=payment.id,
                order_id=order.id,
                previous_status=prev_status,
                new_status=models.PaymentStatus.on_hold.value,
                amount=payment.total_amount,
                amount_paise=payment.amount_paise,
                currency="INR",
                actor_id=buyer.user_id,
                actor_type="buyer",
                reason=f"Payment placed on hold due to dispute submission: {dispute.reason}",
                idempotency_key=f"dispute_hold:{dispute.id}",
            )
            db.add(ledger_entry)

        db.commit()
        db.refresh(dispute)
        return dispute
    except HTTPException:
        db.rollback()
        raise
    except Exception:
        db.rollback()
        raise


def submit_seller_response(
    db: Session,
    dispute_id: str,
    actor: models.User,
    response_text: str,
) -> models.Dispute:
    """Allow the seller (farmer) associated with the disputed order to record a response."""
    dispute = apply_row_lock(
        db.query(models.Dispute).filter(models.Dispute.id == dispute_id),
        db,
    ).first()
    if not dispute:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Dispute not found")

    if dispute.status in TERMINAL_DISPUTE_STATUSES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Cannot submit seller response to a resolved dispute ({dispute.status})",
        )

    if actor.role != models.UserRole.admin:
        farmer = db.query(models.FarmerProfile).filter(models.FarmerProfile.user_id == actor.id).first()
        order = dispute.order
        order_farmer_ids = {i.produce.farmer_id for i in order.items if i.produce} if order else set()
        if dispute.seller_id:
            order_farmer_ids.add(dispute.seller_id)
        if not farmer or farmer.id not in order_farmer_ids:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Only the seller for this order or an admin can submit a seller response",
            )

    dispute.seller_response = response_text.strip()
    dispute.seller_responded_at = datetime.now(timezone.utc)
    db.commit()
    db.refresh(dispute)
    return dispute


def attach_dispute_evidence(
    db: Session,
    dispute_id: str,
    actor: models.User,
    file_bytes: bytes,
    filename: str,
    mime_type: str,
) -> models.DisputeEvidence:
    """
    Validates and securely persists photographic evidence for a dispute:
      1. Verifies dispute exists and actor is authorized.
      2. Validates image extension and MIME type (JPEG, PNG, WebP).
      3. Validates file size against configurable limit (default 5MB).
      4. Generates secure UUID-based filename.
      5. Writes file to private storage outside the public web root.
    """
    dispute = db.query(models.Dispute).filter(models.Dispute.id == dispute_id).first()
    if not dispute:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Dispute not found")

    buyer = db.query(models.BuyerProfile).filter(models.BuyerProfile.id == dispute.buyer_id).first()
    if actor.role != models.UserRole.admin and (not buyer or buyer.user_id != actor.id):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not authorized to attach evidence to this dispute")

    clean_mime = mime_type.lower().strip()
    if clean_mime not in ALLOWED_MIME_TYPES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Unsupported file format '{clean_mime}'. Accepted formats: JPEG, PNG, WebP.",
        )

    _, ext = os.path.splitext(filename.lower())
    if ext not in ALLOWED_EXTENSIONS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Unsupported file extension '{ext}'. Accepted: .jpg, .jpeg, .png, .webp.",
        )

    max_bytes = settings.max_upload_size_mb * 1024 * 1024
    if len(file_bytes) > max_bytes:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"File exceeds maximum permissible size of {settings.max_upload_size_mb} MB",
        )

    _ensure_upload_dir()
    secure_filename = f"{uuid.uuid4()}{ext}"
    storage_path = os.path.join(settings.upload_dir, secure_filename)

    with open(storage_path, "wb") as f:
        f.write(file_bytes)

    evidence = models.DisputeEvidence(
        dispute_id=dispute.id,
        file_path=storage_path,
        file_name=os.path.basename(filename),
        mime_type=clean_mime,
        file_size_bytes=len(file_bytes),
    )
    db.add(evidence)
    db.commit()
    db.refresh(evidence)
    return evidence


def get_dispute_by_id(db: Session, dispute_id: str, actor: models.User) -> models.Dispute:
    """Retrieve dispute with privacy & access control (buyer, seller, admin, reviewer)."""
    dispute = db.query(models.Dispute).filter(models.Dispute.id == dispute_id).first()
    if not dispute:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Dispute not found")

    if actor.role in (models.UserRole.admin, models.UserRole.reviewer):
        return dispute

    buyer = db.query(models.BuyerProfile).filter(models.BuyerProfile.id == dispute.buyer_id).first()
    if buyer and buyer.user_id == actor.id:
        return dispute

    if actor.role == models.UserRole.farmer:
        farmer = db.query(models.FarmerProfile).filter(models.FarmerProfile.user_id == actor.id).first()
        order = dispute.order
        order_farmer_ids = {i.produce.farmer_id for i in order.items if i.produce} if order else set()
        if dispute.seller_id:
            order_farmer_ids.add(dispute.seller_id)
        if farmer and farmer.id in order_farmer_ids:
            return dispute

    raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access denied")


def resolve_dispute(
    db: Session,
    dispute_id: str,
    reviewer: models.User,
    payload: schemas.DisputeResolution,
) -> models.Dispute:
    """
    Reviewer/Admin Dispute Resolution Workflow:
      - Validates reviewer permissions (Admin or Reviewer).
      - Row-locks Dispute & Payment and prevents duplicate resolution.
      - Records resolution decision & notes.
      - Resolves payment hold atomically:
          - 'REFUND': Triggers gateway refund & refund ledger entry.
          - 'RELEASE': Releases payment hold, making it eligible for settlement.
          - 'REJECTED': Rejects dispute claim and releases hold.
    """
    if reviewer.role not in (models.UserRole.admin, models.UserRole.reviewer):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only platform administrators or designated reviewers can resolve disputes",
        )

    dispute_probe = db.query(models.Dispute).filter(models.Dispute.id == dispute_id).first()
    if not dispute_probe:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Dispute not found")

    if dispute_probe.status in TERMINAL_DISPUTE_STATUSES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Dispute has already been resolved with status '{dispute_probe.status}'",
        )

    decision = payload.decision.upper().strip()
    if decision not in ("REFUND", "RELEASE", "REJECTED"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Decision must be one of: 'REFUND', 'RELEASE', 'REJECTED'",
        )

    try:
        # Canonical lock order: Order -> Dispute -> Payment (matches settle_payment / escrow worker)
        apply_row_lock(
            db.query(models.Order).filter(models.Order.id == dispute_probe.order_id),
            db,
        ).first()
        dispute = apply_row_lock(
            db.query(models.Dispute).filter(models.Dispute.id == dispute_id),
            db,
        ).first()
        if dispute.status in TERMINAL_DISPUTE_STATUSES:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Dispute has already been resolved with status '{dispute.status}'",
            )

        now_utc = datetime.now(timezone.utc)
        dispute.resolution_decision = decision
        dispute.resolution_notes = payload.notes.strip()
        dispute.resolved_by_id = reviewer.id
        dispute.resolved_at = now_utc

        payment = apply_row_lock(
            db.query(models.Payment).filter(models.Payment.order_id == dispute.order_id),
            db,
        ).first()

        if decision == "REFUND":
            dispute.status = models.DisputeStatus.resolved_refund.value
            if payment:
                gateway = get_payment_gateway(payment.gateway_provider)
                refund_resp = gateway.create_refund(
                    gateway_payment_id=payment.gateway_payment_id or "mock_pay_id",
                    amount_inr=payment.total_amount,
                    notes={"reason": payload.notes.strip(), "dispute_id": dispute.id},
                )
                payment.gateway_refund_id = refund_resp.get("gateway_refund_id")
                payment.is_on_hold = False
                prev_status = payment.status
                payment.status = models.PaymentStatus.refunded.value
                payment.refunded_amount_paise = payment.amount_paise

                ledger_entry = models.PaymentLedgerEntry(
                    payment_id=payment.id,
                    order_id=dispute.order_id,
                    previous_status=prev_status,
                    new_status=models.PaymentStatus.refunded.value,
                    amount=payment.total_amount,
                    amount_paise=payment.amount_paise,
                    currency="INR",
                    actor_id=reviewer.id,
                    actor_type="reviewer",
                    reason=f"Dispute resolved with full refund: {payload.notes}",
                    gateway_reference=payment.gateway_refund_id,
                    idempotency_key=f"dispute_refund:{dispute.id}",
                )
                db.add(ledger_entry)

        elif decision == "RELEASE":
            dispute.status = models.DisputeStatus.resolved_release.value
            if payment:
                payment.is_on_hold = False
                payment.hold_reason = None
                prev_status = payment.status
                payment.status = models.PaymentStatus.eligible_for_release.value

                ledger_entry = models.PaymentLedgerEntry(
                    payment_id=payment.id,
                    order_id=dispute.order_id,
                    previous_status=prev_status,
                    new_status=models.PaymentStatus.eligible_for_release.value,
                    amount=payment.total_amount,
                    amount_paise=payment.amount_paise,
                    currency="INR",
                    actor_id=reviewer.id,
                    actor_type="reviewer",
                    reason=f"Dispute resolved in favor of release: {payload.notes}",
                    idempotency_key=f"dispute_release:{dispute.id}",
                )
                db.add(ledger_entry)

        elif decision == "REJECTED":
            dispute.status = models.DisputeStatus.rejected.value
            if payment:
                payment.is_on_hold = False
                payment.hold_reason = None
                prev_status = payment.status
                payment.status = models.PaymentStatus.eligible_for_release.value

                ledger_entry = models.PaymentLedgerEntry(
                    payment_id=payment.id,
                    order_id=dispute.order_id,
                    previous_status=prev_status,
                    new_status=models.PaymentStatus.eligible_for_release.value,
                    amount=payment.total_amount,
                    amount_paise=payment.amount_paise,
                    currency="INR",
                    actor_id=reviewer.id,
                    actor_type="reviewer",
                    reason=f"Dispute rejected by reviewer: {payload.notes}",
                    idempotency_key=f"dispute_reject_release:{dispute.id}",
                )
                db.add(ledger_entry)

        db.commit()
        db.refresh(dispute)
        return dispute
    except Exception:
        db.rollback()
        raise
