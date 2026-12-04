
"""
Pydantic Request & Response Validation Schemas
Primary Maintainer: Swyam Shukla (Database Lead)
Extended for Phase 2: Delivery Zones, Shared Drop Points, Serviceability,
5-State Order Tracking, Disputes, and Payment Gateways.
"""

import re
from datetime import datetime
from typing import Optional, List, Dict, Any
from pydantic import BaseModel, EmailStr, Field, field_validator

from .models import (
    UserRole,
    BuyerType,
    ProduceStatus,
    OrderType,
    OrderStatus,
    VehicleType,
    DeliveryStatus,
    DeliveryMode,
    DisputeStatus,
    DisputeReason,
    PaymentStatus,
)

# Indian PIN code validator pattern: exactly 6 digits, first digit 1-9
PINCODE_REGEX = re.compile(r"^[1-9][0-9]{5}$")


def validate_pincode_str(pincode: Optional[str]) -> Optional[str]:
    if pincode is None:
        return None
    val = str(pincode).strip()
    if not PINCODE_REGEX.match(val):
        raise ValueError("Invalid Indian PIN code. Must be exactly 6 numeric digits and cannot start with 0.")
    return val


SUPPORTED_QUALITY_GRADES = {"A", "B", "C"}


def normalize_quality_grade(grade: Optional[str]) -> str:
    """Normalize and validate quality grade to canonical 'A', 'B', or 'C'."""
    if grade is None:
        return "A"
    cleaned = str(grade).strip().upper()
    if cleaned.startswith("GRADE "):
        cleaned = cleaned.replace("GRADE ", "", 1).strip()
    if cleaned not in SUPPORTED_QUALITY_GRADES:
        raise ValueError("Invalid quality grade. Supported grades are: Grade A (A), Grade B (B), Grade C (C).")
    return cleaned


# ---------- Auth / Users ----------

class UserRegister(BaseModel):
    name: str
    email: EmailStr
    phone: Optional[str] = None
    password: str = Field(min_length=6)
    role: UserRole

    # Farmer-specific attributes
    farm_or_fpo_name: Optional[str] = None
    pickup_location: Optional[str] = None
    latitude: Optional[float] = None
    longitude: Optional[float] = None

    # Buyer-specific attributes
    buyer_type: Optional[BuyerType] = None
    business_name: Optional[str] = None
    default_location: Optional[str] = None

    # Address attributes (Phase 2)
    address_line: Optional[str] = None
    pincode: Optional[str] = None
    city: Optional[str] = None
    district: Optional[str] = None
    state: Optional[str] = None

    @field_validator("pincode")
    @classmethod
    def check_pincode(cls, v):
        return validate_pincode_str(v)


class UserLogin(BaseModel):
    email: EmailStr
    password: str


class UserOut(BaseModel):
    id: str
    name: str
    email: str
    role: UserRole
    buyer_type: Optional[BuyerType] = None

    class Config:
        from_attributes = True


class Token(BaseModel):
    access_token: str
    token_type: str = "bearer"
    user: UserOut


# ---------- Delivery Zones & Drop Points (Phase 2) ----------

class DeliveryZoneCreate(BaseModel):
    name: str
    state: str
    district: str
    city: Optional[str] = None
    serviceable_pincodes: List[str]
    is_active: bool = True
    min_batch_threshold_kg: float = Field(default=25.0, ge=0)
    max_batch_weight_kg: float = Field(default=1000.0, gt=0)
    max_batch_orders: int = Field(default=50, gt=0)
    preparation_buffer_hours: float = Field(default=4.0, ge=0)
    dispatch_buffer_hours: float = Field(default=2.0, ge=0)
    allows_home_delivery: bool = True
    allows_drop_point: bool = True

    @field_validator("serviceable_pincodes")
    @classmethod
    def validate_pincodes(cls, v):
        if not v:
            raise ValueError("Zone must specify at least one serviceable PIN code.")
        cleaned = []
        for p in v:
            p_str = validate_pincode_str(p)
            if p_str:
                cleaned.append(p_str)
        return cleaned


class DeliveryZoneUpdate(BaseModel):
    name: Optional[str] = None
    state: Optional[str] = None
    district: Optional[str] = None
    city: Optional[str] = None
    serviceable_pincodes: Optional[List[str]] = None
    is_active: Optional[bool] = None
    min_batch_threshold_kg: Optional[float] = None
    max_batch_weight_kg: Optional[float] = None
    max_batch_orders: Optional[int] = None
    preparation_buffer_hours: Optional[float] = None
    dispatch_buffer_hours: Optional[float] = None
    allows_home_delivery: Optional[bool] = None
    allows_drop_point: Optional[bool] = None


class DeliveryZoneOut(BaseModel):
    id: str
    name: str
    state: str
    district: str
    city: Optional[str] = None
    serviceable_pincodes: str
    is_active: bool
    min_batch_threshold_kg: float
    max_batch_weight_kg: float
    max_batch_orders: int
    preparation_buffer_hours: float
    dispatch_buffer_hours: float
    allows_home_delivery: bool
    allows_drop_point: bool
    created_at: datetime

    class Config:
        from_attributes = True


class SharedDropPointCreate(BaseModel):
    zone_id: str
    name: str
    address_line: str
    locality: Optional[str] = None
    city: str
    district: str
    state: str
    pincode: str
    operating_hours: str = "08:00 - 20:00"
    contact_phone: Optional[str] = None
    capacity_orders: int = 100
    is_active: bool = True
    latitude: Optional[float] = None
    longitude: Optional[float] = None

    @field_validator("pincode")
    @classmethod
    def check_pincode(cls, v):
        return validate_pincode_str(v)


class SharedDropPointUpdate(BaseModel):
    name: Optional[str] = None
    address_line: Optional[str] = None
    locality: Optional[str] = None
    operating_hours: Optional[str] = None
    contact_phone: Optional[str] = None
    capacity_orders: Optional[int] = None
    is_active: Optional[bool] = None


class SharedDropPointOut(BaseModel):
    id: str
    zone_id: str
    name: str
    address_line: str
    locality: Optional[str] = None
    city: str
    district: str
    state: str
    pincode: str
    operating_hours: str
    contact_phone: Optional[str] = None
    capacity_orders: int
    is_active: bool
    latitude: Optional[float] = None
    longitude: Optional[float] = None
    created_at: datetime

    class Config:
        from_attributes = True


class ServiceabilityCheckRequest(BaseModel):
    pincode: str
    delivery_mode: Optional[DeliveryMode] = DeliveryMode.home_delivery
    order_weight_kg: Optional[float] = None

    @field_validator("pincode")
    @classmethod
    def check_pincode(cls, v):
        return validate_pincode_str(v)


class ServiceabilityCheckResponse(BaseModel):
    serviceable: bool
    pincode: str
    zone_id: Optional[str] = None
    zone_name: Optional[str] = None
    state: Optional[str] = None
    district: Optional[str] = None
    allows_home_delivery: bool = False
    allows_drop_point: bool = False
    available_drop_points: List[SharedDropPointOut] = []
    available_slots: List[str] = ["morning", "afternoon", "evening"]
    reasons: List[str] = []


# ---------- Produce ----------

class ProduceCreate(BaseModel):
    product_name: str = Field(min_length=1)
    quantity_available: float = Field(gt=0)
    unit: str = "kg"
    quality_grade: str = "A"
    price_per_unit: float = Field(gt=0)
    harvest_date: Optional[datetime] = None
    expected_shelf_life_days: int = Field(default=7, gt=0, le=3650)
    requires_cold_chain: Optional[bool] = None
    image_url: Optional[str] = None
    available_date: Optional[datetime] = None
    pickup_location: str = Field(min_length=1)
    latitude: Optional[float] = None
    longitude: Optional[float] = None

    @field_validator("quality_grade")
    @classmethod
    def check_quality_grade(cls, v):
        return normalize_quality_grade(v)


class ProduceUpdate(BaseModel):
    product_name: Optional[str] = None
    quantity_available: Optional[float] = Field(default=None, ge=0)
    unit: Optional[str] = None
    quality_grade: Optional[str] = None
    price_per_unit: Optional[float] = Field(default=None, gt=0)
    harvest_date: Optional[datetime] = None
    expected_shelf_life_days: Optional[int] = Field(default=None, gt=0, le=3650)
    requires_cold_chain: Optional[bool] = None
    image_url: Optional[str] = None
    pickup_location: Optional[str] = None
    status: Optional[ProduceStatus] = None

    @field_validator("quality_grade")
    @classmethod
    def check_quality_grade(cls, v):
        if v is None:
            return None
        return normalize_quality_grade(v)


class ProduceOut(BaseModel):
    id: str
    farmer_id: str
    product_name: str
    quantity_available: float
    unit: str
    quality_grade: str
    price_per_unit: float
    harvest_date: Optional[datetime] = None
    expected_shelf_life_days: int = 7
    expiry_date: Optional[datetime] = None
    requires_cold_chain: bool = False
    image_url: Optional[str] = None
    is_expired: bool = False
    remaining_shelf_life_days: Optional[int] = None
    available_date: datetime
    pickup_location: str
    status: ProduceStatus

    class Config:
        from_attributes = True


# ---------- Orders ----------

class OrderItemCreate(BaseModel):
    produce_id: str
    quantity: float = Field(gt=0)


class OrderCreate(BaseModel):
    order_type: OrderType
    delivery_mode: DeliveryMode = DeliveryMode.home_delivery
    delivery_location: str
    address_line: Optional[str] = None
    pincode: Optional[str] = None
    city: Optional[str] = None
    district: Optional[str] = None
    state: Optional[str] = None
    drop_point_id: Optional[str] = None
    latitude: Optional[float] = None
    longitude: Optional[float] = None
    delivery_slot: str  # Format: "YYYY-MM-DD|slot" or "YYYY-MM-DD|morning"
    idempotency_key: Optional[str] = None
    items: List[OrderItemCreate]

    @field_validator("pincode")
    @classmethod
    def check_pincode(cls, v):
        if v is not None:
            return validate_pincode_str(v)
        return v


class OrderItemOut(BaseModel):
    id: str
    produce_id: str
    quantity: float
    unit_price: float
    subtotal: float

    class Config:
        from_attributes = True


class OrderStatusHistoryOut(BaseModel):
    id: str
    previous_status: Optional[str] = None
    new_status: str
    actor_id: Optional[str] = None
    actor_role: Optional[str] = None
    reason: Optional[str] = None
    created_at: datetime

    class Config:
        from_attributes = True


class DeliveryBatchOut(BaseModel):
    id: str
    zone_id: Optional[str] = None
    area_key: str
    delivery_mode: Optional[str] = "home_delivery"
    drop_point_id: Optional[str] = None
    delivery_date: Optional[str] = None
    delivery_slot: str
    slot_start: Optional[datetime] = None
    slot_end: Optional[datetime] = None
    cutoff_time: Optional[datetime] = None
    min_threshold_kg: Optional[float] = 25.0
    max_weight_kg: Optional[float] = 1000.0
    max_orders: Optional[int] = 50
    status: str
    total_weight_kg: float
    current_order_count: Optional[int] = 0
    requires_cold_chain: bool = False
    min_remaining_shelf_life_days: Optional[int] = None
    dispatch_priority: int = 0

    class Config:
        from_attributes = True


class OrderOut(BaseModel):
    id: str
    buyer_id: str
    order_type: OrderType
    delivery_mode: Optional[str] = "home_delivery"
    delivery_location: str
    address_line: Optional[str] = None
    pincode: Optional[str] = None
    city: Optional[str] = None
    district: Optional[str] = None
    state: Optional[str] = None
    delivery_slot: str
    status: OrderStatus
    total_amount: float
    idempotency_key: Optional[str] = None
    batch_id: Optional[str] = None
    zone_id: Optional[str] = None
    drop_point_id: Optional[str] = None
    batch: Optional[DeliveryBatchOut] = None
    drop_point: Optional[SharedDropPointOut] = None
    items: List[OrderItemOut] = []
    confirmed_at: Optional[datetime] = None
    processing_at: Optional[datetime] = None
    shipped_at: Optional[datetime] = None
    delivered_at: Optional[datetime] = None
    is_dispute_eligible: Optional[bool] = False
    created_at: datetime

    class Config:
        from_attributes = True

class OrderStatusUpdate(BaseModel):
    status: OrderStatus
    reason: Optional[str] = None


class OrderTrackingOut(BaseModel):
    order_id: str
    current_status: OrderStatus
    delivery_mode: str
    delivery_slot: str
    delivery_location: str
    pincode: Optional[str] = None
    drop_point: Optional[SharedDropPointOut] = None
    batch: Optional[DeliveryBatchOut] = None
    status_history: List[OrderStatusHistoryOut] = []
    receiver_confirmation_pending: bool = False
    dispute_eligible: bool = False
    dispute_remaining_hours: Optional[float] = None
    active_dispute: Optional["DisputeOut"] = None
    payment_status: Optional[str] = None
    payment_held: bool = False


# ---------- Logistics ----------

class LogisticsPartnerCreate(BaseModel):
    name: str
    vehicle_type: VehicleType
    capacity_kg: float = Field(gt=0)
    cost_per_km: float = Field(ge=0)
    base_cost: float = Field(default=0.0, ge=0)
    supports_cold_chain: bool = False
    current_location: Optional[str] = None


class LogisticsPartnerOut(BaseModel):
    id: str
    name: str
    vehicle_type: VehicleType
    capacity_kg: float
    cost_per_km: float
    base_cost: float = 0.0
    is_available: bool
    supports_cold_chain: bool = False
    current_location: Optional[str] = None
    rating: float

    class Config:
        from_attributes = True


class DeliveryOut(BaseModel):
    id: str
    order_id: str
    logistics_partner_id: Optional[str] = None
    delivery_mode: Optional[str] = "home_delivery"
    drop_point_id: Optional[str] = None
    distance_km: Optional[float] = None
    delivery_cost: Optional[float] = None
    status: DeliveryStatus
    otp: Optional[str] = None  # Legacy support
    receiver_confirmed: bool = False
    confirmed_at: Optional[datetime] = None
    route_sequence: Optional[str] = None
    delivered_at: Optional[datetime] = None

    class Config:
        from_attributes = True


class DeliveryConfirm(BaseModel):
    otp: str


class ReceiverReceiptConfirm(BaseModel):
    notes: Optional[str] = None


# ---------- Disputes (Phase 2) ----------

class DisputeCreate(BaseModel):
    order_id: str
    reason: DisputeReason
    description: str = Field(min_length=10)


class DisputeResolution(BaseModel):
    decision: str  # "REFUND" | "RELEASE" | "REJECTED"
    notes: str = Field(min_length=5)


class DisputeSellerResponse(BaseModel):
    response: str = Field(min_length=5)


class DisputeEvidenceOut(BaseModel):
    id: str
    file_name: str
    mime_type: str
    file_size_bytes: int
    uploaded_at: datetime

    class Config:
        from_attributes = True


class DisputeOut(BaseModel):
    id: str
    order_id: str
    buyer_id: str
    seller_id: Optional[str] = None
    reason: str
    description: str
    seller_response: Optional[str] = None
    seller_responded_at: Optional[datetime] = None
    buyer_name: Optional[str] = None
    seller_name: Optional[str] = None
    seller_farm_name: Optional[str] = None
    status: str
    assigned_reviewer_id: Optional[str] = None
    resolution_decision: Optional[str] = None
    resolution_notes: Optional[str] = None
    resolved_by_id: Optional[str] = None
    resolved_at: Optional[datetime] = None
    created_at: datetime
    evidence_items: List[DisputeEvidenceOut] = []

    class Config:
        from_attributes = True


# ---------- Payments & Gateway (Phase 2) ----------

class PaymentInitiateRequest(BaseModel):
    provider: Optional[str] = None  # None uses configured default ("mock" or "razorpay")
    idempotency_key: Optional[str] = None


class PaymentInitiateResponse(BaseModel):
    payment_id: str
    order_id: str
    amount_inr: float
    amount_paise: int
    currency: str = "INR"
    gateway_provider: str
    gateway_order_id: str
    key_id: Optional[str] = None
    checkout_options: Dict[str, Any] = {}


class PaymentVerifyRequest(BaseModel):
    gateway_order_id: str
    gateway_payment_id: str
    gateway_signature: str


class PaymentVerifyResponse(BaseModel):
    verified: bool
    status: str
    payment_id: str
    message: str


class PaymentRefundRequest(BaseModel):
    amount_inr: Optional[float] = None
    reason: str = Field(min_length=5)


class PaymentLedgerEntryOut(BaseModel):
    id: str
    payment_id: str
    order_id: str
    previous_status: Optional[str] = None
    new_status: str
    amount: float
    currency: str
    actor_type: str
    reason: str
    gateway_reference: Optional[str] = None
    created_at: datetime

    class Config:
        from_attributes = True


class PaymentOut(BaseModel):
    id: str
    order_id: str
    total_amount: float
    platform_fee: float
    logistics_share: float
    farmer_share: float
    status: str
    gateway_provider: Optional[str] = "mock"
    gateway_order_id: Optional[str] = None
    gateway_payment_id: Optional[str] = None
    gateway_status: Optional[str] = None
    is_on_hold: bool = False
    hold_reason: Optional[str] = None
    buyer_confirmation_deadline: Optional[datetime] = None
    settled_at: Optional[datetime] = None

    class Config:
        from_attributes = True


# ---------- Mandi Benchmark Data ----------

class MandiPriceCreate(BaseModel):
    state: str
    district: str
    market: str
    commodity: str
    variety: str = "Common"
    arrival_date: str
    min_price: float
    max_price: float
    modal_price: float
    arrivals_ton: float = 0.0
    source: str = "manual_import"


class MandiPriceRecordOut(BaseModel):
    id: str
    state: str
    district: str
    market: str
    commodity: str
    variety: str
    arrival_date: str
    min_price: float
    max_price: float
    modal_price: float
    arrivals_ton: float
    modal_price_kg: Optional[float] = None
    min_price_kg: Optional[float] = None
    max_price_kg: Optional[float] = None
    source: Optional[str] = "seed"
    fetched_at: Optional[datetime] = None
    created_at: Optional[datetime] = None

    class Config:
        from_attributes = True


class MandiPriceHistoryOut(BaseModel):
    records: List[MandiPriceRecordOut]
    total_count: int
    commodity: str
    state: Optional[str] = None
    district: Optional[str] = None
    market: Optional[str] = None
    earliest_date: Optional[str] = None
    latest_date: Optional[str] = None
    is_stale: bool = False
    source: str = "ogd_api"
    last_fetched_at: Optional[datetime] = None
    last_successful_fetch_at: Optional[datetime] = None
    last_attempted_at: Optional[datetime] = None


class MandiDailyPoint(BaseModel):
    date: str
    modal_price_quintal: float
    modal_price_kg: float
    min_price_quintal: float
    max_price_quintal: float
    arrivals_ton: float = 0.0


class MandiSummaryOut(BaseModel):
    commodity: str
    canonical_commodity: str
    state: Optional[str] = None
    district: Optional[str] = None
    market: Optional[str] = None
    latest_arrival_date: Optional[str] = None
    latest_modal_quintal: float
    latest_modal_kg: float
    latest_min_quintal: float
    latest_min_kg: float
    latest_max_quintal: float
    latest_max_kg: float
    moving_average_kg: float
    moving_average_label: str = "7-observation moving average"
    historical_min_quintal: float
    historical_max_quintal: float
    historical_min_kg: float
    historical_max_kg: float
    price_change_pct: float
    trend_direction: str  # "upward", "downward", "stable"
    sample_days: int
    date_range_start: Optional[str] = None
    date_range_end: Optional[str] = None
    daily_series: List[MandiDailyPoint] = []
    is_stale: bool = False
    data_source: str = "ogd_api"
    last_fetched_at: Optional[datetime] = None
    last_successful_fetch_at: Optional[datetime] = None
    last_attempted_at: Optional[datetime] = None


class SellingPriceGuidanceOut(BaseModel):
    commodity: str
    canonical_commodity: str
    state: Optional[str] = None
    district: Optional[str] = None
    market: Optional[str] = None
    is_sufficient: bool
    reason_if_insufficient: Optional[str] = None
    sample_observations: int = 0
    date_window_days: int = 90
    earliest_observation: Optional[str] = None
    latest_observation: Optional[str] = None
    q1_quintal: Optional[float] = None
    q3_quintal: Optional[float] = None
    suggested_min_price_kg: Optional[float] = None
    suggested_max_price_kg: Optional[float] = None
    prevailing_modal_price_kg: Optional[float] = None
    disclaimer: str = "Indicative market-based price guidance — not a guaranteed selling price. Farmer retains complete control."


class MandiCSVImportResult(BaseModel):
    success: bool
    filename: str
    total_rows: int
    inserted: int
    updated: int
    skipped: int
    rejected: int
    errors: List[str] = []
    imported_at: datetime


class MandiStatusOut(BaseModel):
    ogd_configured: bool
    ogd_resource_uuid: str
    cache_ttl_hours: float
    total_records: int
    commodity_counts: Dict[str, int]
    recent_fetches: List[Dict[str, Any]] = []


class FarmCartListingComparisonItem(BaseModel):
    produce_id: str
    product_name: str
    quality_grade: str
    farmer_location: str
    unit: str
    raw_price_per_unit: float
    normalized_price_per_kg: Optional[float] = None
    unit_compatible: bool = True
    price_diff_vs_mandi_kg: Optional[float] = None
    price_diff_pct: Optional[float] = None
    source: str = "farmcart_listings"


class MandiFarmCartComparisonOut(BaseModel):
    commodity: str
    canonical_commodity: Optional[str] = None
    unit: str = "INR/kg"
    mandi_available: bool = False
    mandi_state: Optional[str] = None
    mandi_district: Optional[str] = None
    mandi_market: Optional[str] = None
    mandi_arrival_date: Optional[str] = None
    mandi_modal_price_quintal: Optional[float] = None
    mandi_modal_price_kg: Optional[float] = None
    mandi_source: Optional[str] = None
    mandi_is_stale: bool = True
    farmcart_listing_count: int = 0
    farmcart_compatible_count: int = 0
    farmcart_avg_price_kg: Optional[float] = None
    farmcart_min_price_kg: Optional[float] = None
    farmcart_max_price_kg: Optional[float] = None
    farmcart_source: str = "farmcart_listings"
    price_difference_kg: Optional[float] = None
    price_difference_pct: Optional[float] = None
    geographic_context: str = ""
    limitation_note: Optional[str] = None
    listings: List[FarmCartListingComparisonItem] = []
