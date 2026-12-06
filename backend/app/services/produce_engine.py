"""
Produce Catalog Business Logic & Service Engine
Primary Maintainer: Yash Goyal (Backend Developer)
Extended for Phase 4:
  - Strict Quality Grading Validation (Grade A, B, C)
  - Harvest Date & Expected Shelf Life / Expiry Tracking
  - Cold-Chain Classification & Produce Update Support
"""

from typing import List, Optional, Tuple
from datetime import datetime, timezone, timedelta
from fastapi import HTTPException, status
from sqlalchemy.orm import Session

from .. import models, schemas

COLD_CHAIN_KEYWORDS = {
    "milk",
    "paneer",
    "curd",
    "yogurt",
    "meat",
    "fish",
    "chicken",
    "egg",
    "cream",
    "butter",
    "cheese",
    "ice",
    "seafood",
    "prawn",
}


def infer_cold_chain(product_name: Optional[str]) -> bool:
    """Infer cold-chain requirement from product name keywords."""
    name = (product_name or "").lower()
    return any(kw in name for kw in COLD_CHAIN_KEYWORDS)


def _to_utc(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def validate_harvest_and_shelf_life(
    harvest_date: Optional[datetime],
    expected_shelf_life_days: Optional[int],
) -> Tuple[datetime, int, datetime]:
    """Validate harvest date and shelf life, returning (harvest_utc, shelf_life_days, expiry_utc)."""
    now_utc = datetime.now(timezone.utc)
    h_dt = _to_utc(harvest_date) or now_utc
    if h_dt > now_utc + timedelta(days=1):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Harvest date cannot be more than 1 day in the future.",
        )

    shelf_days = expected_shelf_life_days if expected_shelf_life_days is not None else 7
    if shelf_days <= 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Expected shelf life must be a positive number of days.",
        )

    expiry_dt = h_dt + timedelta(days=shelf_days)
    return h_dt, shelf_days, expiry_dt


def validate_image_url(image_url: Optional[str]) -> Optional[str]:
    """Validate optional produce image URL or relative path."""
    if image_url is None:
        return None
    cleaned = image_url.strip()
    if not cleaned:
        return None
    lower = cleaned.lower()
    if not (lower.startswith("http://") or lower.startswith("https://") or cleaned.startswith("/")):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Product image URL must be an http(s) URL or relative path starting with '/'.",
        )
    return cleaned


def compute_produce_freshness(
    produce: models.Produce,
    reference_dt: Optional[datetime] = None,
) -> Tuple[Optional[datetime], bool, Optional[int]]:
    """Return (expiry_date, is_expired, remaining_shelf_life_days) for a produce listing."""
    now_utc = _to_utc(reference_dt) or datetime.now(timezone.utc)
    expiry = _to_utc(produce.expiry_date)
    if expiry is None:
        h_dt = _to_utc(produce.harvest_date) or _to_utc(produce.available_date) or _to_utc(produce.created_at)
        shelf_days = produce.expected_shelf_life_days or 7
        if h_dt is not None:
            expiry = h_dt + timedelta(days=shelf_days)

    if expiry is None:
        return None, False, None

    delta_seconds = (expiry - now_utc).total_seconds()
    is_expired = delta_seconds <= 0
    remaining_days = max(0, int(delta_seconds // 86400)) if not is_expired else 0
    return expiry, is_expired, remaining_days


def format_produce_out(produce: models.Produce) -> schemas.ProduceOut:
    """Serialize Produce ORM entity with computed freshness & expiry indicators."""
    expiry, is_expired, remaining_days = compute_produce_freshness(produce)
    out = schemas.ProduceOut.model_validate(produce)
    out.expiry_date = expiry
    out.is_expired = is_expired
    out.remaining_shelf_life_days = remaining_days
    return out


def create_produce(
    db: Session,
    farmer: models.FarmerProfile,
    payload: schemas.ProduceCreate,
) -> models.Produce:
    """Validate produce creation payload and persist new harvest listing."""
    if payload.price_per_unit <= 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Price per unit must be greater than zero",
        )
    if payload.quantity_available <= 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Quantity available must be greater than zero",
        )

    try:
        grade = schemas.normalize_quality_grade(payload.quality_grade)
    except ValueError as err:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(err))

    harvest_dt, shelf_days, expiry_dt = validate_harvest_and_shelf_life(
        payload.harvest_date, payload.expected_shelf_life_days
    )
    image_url = validate_image_url(payload.image_url)
    needs_cold_chain = (
        payload.requires_cold_chain
        if payload.requires_cold_chain is not None
        else infer_cold_chain(payload.product_name)
    )

    produce = models.Produce(
        farmer_id=farmer.id,
        product_name=payload.product_name.strip(),
        quantity_available=payload.quantity_available,
        unit=payload.unit or "kg",
        quality_grade=grade,
        price_per_unit=payload.price_per_unit,
        harvest_date=harvest_dt,
        expected_shelf_life_days=shelf_days,
        expiry_date=expiry_dt,
        requires_cold_chain=needs_cold_chain,
        image_url=image_url,
        available_date=payload.available_date or harvest_dt,
        pickup_location=payload.pickup_location.strip(),
        latitude=payload.latitude if payload.latitude is not None else farmer.latitude,
        longitude=payload.longitude if payload.longitude is not None else farmer.longitude,
        status=models.ProduceStatus.available,
    )
    db.add(produce)
    db.commit()
    db.refresh(produce)
    return produce


def update_produce(
    db: Session,
    farmer: models.FarmerProfile,
    produce_id: str,
    payload: schemas.ProduceUpdate,
) -> models.Produce:
    """Update an existing produce listing owned by the authenticated farmer."""
    produce = get_produce_by_id(db, produce_id)
    if produce.farmer_id != farmer.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You are not authorized to modify this produce listing",
        )

    if payload.product_name is not None:
        produce.product_name = payload.product_name.strip()
    if payload.quantity_available is not None:
        if payload.quantity_available < 0:
            raise HTTPException(status_code=400, detail="Quantity cannot be negative")
        produce.quantity_available = payload.quantity_available
        if payload.quantity_available == 0:
            produce.status = models.ProduceStatus.sold_out
        elif produce.status == models.ProduceStatus.sold_out:
            produce.status = models.ProduceStatus.available
    if payload.unit is not None:
        produce.unit = payload.unit.strip()
    if payload.quality_grade is not None:
        try:
            produce.quality_grade = schemas.normalize_quality_grade(payload.quality_grade)
        except ValueError as err:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(err))
    if payload.price_per_unit is not None:
        if payload.price_per_unit <= 0:
            raise HTTPException(status_code=400, detail="Price per unit must be greater than zero")
        produce.price_per_unit = payload.price_per_unit

    if payload.harvest_date is not None or payload.expected_shelf_life_days is not None:
        h_dt, shelf_days, expiry_dt = validate_harvest_and_shelf_life(
            payload.harvest_date if payload.harvest_date is not None else produce.harvest_date,
            payload.expected_shelf_life_days if payload.expected_shelf_life_days is not None else produce.expected_shelf_life_days,
        )
        produce.harvest_date = h_dt
        produce.expected_shelf_life_days = shelf_days
        produce.expiry_date = expiry_dt

    if payload.requires_cold_chain is not None:
        produce.requires_cold_chain = payload.requires_cold_chain
    if payload.image_url is not None:
        produce.image_url = validate_image_url(payload.image_url)
    if payload.pickup_location is not None:
        produce.pickup_location = payload.pickup_location.strip()
    if payload.status is not None:
        produce.status = payload.status

    db.commit()
    db.refresh(produce)
    return produce


def search_marketplace(
    db: Session,
    product_name: Optional[str] = None,
    include_expired: bool = False,
) -> List[models.Produce]:
    """Retrieve all available produce matching optional name query."""
    query = db.query(models.Produce).filter(
        models.Produce.status == models.ProduceStatus.available,
        models.Produce.quantity_available > 0,
    )
    if product_name:
        query = query.filter(models.Produce.product_name.ilike(f"%{product_name.strip()}%"))
    items = query.order_by(models.Produce.created_at.desc()).all()
    if include_expired:
        return items
    return [item for item in items if not compute_produce_freshness(item)[1]]


def list_farmer_produce(
    db: Session,
    farmer_id: str,
) -> List[models.Produce]:
    """List all produce items listed by a specific farmer."""
    return (
        db.query(models.Produce)
        .filter(models.Produce.farmer_id == farmer_id)
        .order_by(models.Produce.created_at.desc())
        .all()
    )


def get_produce_by_id(
    db: Session,
    produce_id: str,
) -> models.Produce:
    """Retrieve produce item by ID; raise HTTP 404 if not found."""
    produce = db.query(models.Produce).filter(models.Produce.id == produce_id).first()
    if not produce:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Produce item not found",
        )
    return produce
