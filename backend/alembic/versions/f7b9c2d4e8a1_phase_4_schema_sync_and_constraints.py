"""phase_4_schema_sync_and_constraints

Revision ID: f7b9c2d4e8a1
Revises: e4a2b9f1d07c
Create Date: 2026-11-28 20:15:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.engine.reflection import Inspector


# revision identifiers, used by Alembic.
revision: str = 'f7b9c2d4e8a1'
down_revision: Union[str, Sequence[str], None] = 'e4a2b9f1d07c'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _col_names(inspector, table_name: str) -> set:
    return {c["name"] for c in inspector.get_columns(table_name)}


def _uq_names(inspector, table_name: str) -> set:
    return {c["name"] for c in inspector.get_unique_constraints(table_name) if c.get("name")}


def _ck_names(inspector, table_name: str) -> set:
    return {c["name"] for c in inspector.get_check_constraints(table_name) if c.get("name")}


def _ix_names(inspector, table_name: str) -> set:
    return {i["name"] for i in inspector.get_indexes(table_name) if i.get("name")}


def upgrade() -> None:
    """
    Phase 4 Migration:
      - Perishability, quality grade, cold-chain, and image fields on produce
      - Order idempotency & non-negative total constraints
      - OrderItem uniqueness & positive quantity constraints
      - DeliveryBatch cold-chain & shelf-life priority fields + non-negative constraints
      - Payment auto-release retry metadata & ledger idempotency key
      - Dispute seller details & response fields
      - Mandi cache unique scope update (state, district, market, commodity) and nullable last_fetched_at
    """
    conn = op.get_bind()
    inspector = Inspector.from_engine(conn)
    existing_tables = set(inspector.get_table_names())

    # 1. produce
    if "produce" in existing_tables:
        cols = _col_names(inspector, "produce")
        cks = _ck_names(inspector, "produce")
        ixs = _ix_names(inspector, "produce")
        with op.batch_alter_table("produce") as batch_op:
            if "harvest_date" not in cols:
                batch_op.add_column(sa.Column("harvest_date", sa.DateTime(timezone=True), nullable=True))
            if "expected_shelf_life_days" not in cols:
                batch_op.add_column(sa.Column("expected_shelf_life_days", sa.Integer(), server_default="7", nullable=False))
            if "expiry_date" not in cols:
                batch_op.add_column(sa.Column("expiry_date", sa.DateTime(timezone=True), nullable=True))
            if "requires_cold_chain" not in cols:
                batch_op.add_column(sa.Column("requires_cold_chain", sa.Boolean(), server_default=sa.false(), nullable=False))
            if "image_url" not in cols:
                batch_op.add_column(sa.Column("image_url", sa.String(), nullable=True))
            if "ck_produce_quantity_nonneg" not in cks:
                batch_op.create_check_constraint("ck_produce_quantity_nonneg", "quantity_available >= 0")
            if "ck_produce_price_positive" not in cks:
                batch_op.create_check_constraint("ck_produce_price_positive", "price_per_unit > 0")
            if "ck_produce_shelf_life_positive" not in cks:
                batch_op.create_check_constraint("ck_produce_shelf_life_positive", "expected_shelf_life_days > 0")
            if "ck_produce_quality_grade" not in cks:
                batch_op.create_check_constraint("ck_produce_quality_grade", "quality_grade IN ('A', 'B', 'C')")
            if "ix_produce_farmer_id" not in ixs:
                batch_op.create_index("ix_produce_farmer_id", ["farmer_id"], unique=False)
            if "ix_produce_product_name" not in ixs:
                batch_op.create_index("ix_produce_product_name", ["product_name"], unique=False)

    # 2. orders
    if "orders" in existing_tables:
        cols = _col_names(inspector, "orders")
        uqs = _uq_names(inspector, "orders")
        cks = _ck_names(inspector, "orders")
        ixs = _ix_names(inspector, "orders")
        with op.batch_alter_table("orders") as batch_op:
            if "idempotency_key" not in cols:
                batch_op.add_column(sa.Column("idempotency_key", sa.String(), nullable=True))
            if "uq_order_buyer_idempotency" not in uqs:
                batch_op.create_unique_constraint("uq_order_buyer_idempotency", ["buyer_id", "idempotency_key"])
            if "ck_order_total_nonneg" not in cks:
                batch_op.create_check_constraint("ck_order_total_nonneg", "total_amount >= 0")
            if "ix_orders_buyer_id" not in ixs:
                batch_op.create_index("ix_orders_buyer_id", ["buyer_id"], unique=False)
            if "ix_orders_idempotency_key" not in ixs:
                batch_op.create_index("ix_orders_idempotency_key", ["idempotency_key"], unique=False)

    # 3. order_items
    if "order_items" in existing_tables:
        uqs = _uq_names(inspector, "order_items")
        cks = _ck_names(inspector, "order_items")
        ixs = _ix_names(inspector, "order_items")
        with op.batch_alter_table("order_items") as batch_op:
            if "uq_order_item_order_produce" not in uqs:
                batch_op.create_unique_constraint("uq_order_item_order_produce", ["order_id", "produce_id"])
            if "ck_order_item_qty_positive" not in cks:
                batch_op.create_check_constraint("ck_order_item_qty_positive", "quantity > 0")
            if "ck_order_item_price_nonneg" not in cks:
                batch_op.create_check_constraint("ck_order_item_price_nonneg", "unit_price >= 0")
            if "ix_order_items_order_id" not in ixs:
                batch_op.create_index("ix_order_items_order_id", ["order_id"], unique=False)
            if "ix_order_items_produce_id" not in ixs:
                batch_op.create_index("ix_order_items_produce_id", ["produce_id"], unique=False)

    # 4. delivery_batches
    if "delivery_batches" in existing_tables:
        cols = _col_names(inspector, "delivery_batches")
        cks = _ck_names(inspector, "delivery_batches")
        with op.batch_alter_table("delivery_batches") as batch_op:
            if "requires_cold_chain" not in cols:
                batch_op.add_column(sa.Column("requires_cold_chain", sa.Boolean(), server_default=sa.false(), nullable=False))
            if "min_remaining_shelf_life_days" not in cols:
                batch_op.add_column(sa.Column("min_remaining_shelf_life_days", sa.Integer(), nullable=True))
            if "dispatch_priority" not in cols:
                batch_op.add_column(sa.Column("dispatch_priority", sa.Integer(), server_default="0", nullable=False))
            if "ck_batch_weight_nonneg" not in cks:
                batch_op.create_check_constraint("ck_batch_weight_nonneg", "total_weight_kg >= 0")
            if "ck_batch_order_count_nonneg" not in cks:
                batch_op.create_check_constraint("ck_batch_order_count_nonneg", "current_order_count >= 0")

    # 5. payments
    if "payments" in existing_tables:
        cols = _col_names(inspector, "payments")
        with op.batch_alter_table("payments") as batch_op:
            if "auto_release_attempts" not in cols:
                batch_op.add_column(sa.Column("auto_release_attempts", sa.Integer(), server_default="0", nullable=False))
            if "last_release_error" not in cols:
                batch_op.add_column(sa.Column("last_release_error", sa.Text(), nullable=True))
            if "last_release_attempt_at" not in cols:
                batch_op.add_column(sa.Column("last_release_attempt_at", sa.DateTime(timezone=True), nullable=True))

    # 6. payment_ledger_entries
    if "payment_ledger_entries" in existing_tables:
        cols = _col_names(inspector, "payment_ledger_entries")
        uqs = _uq_names(inspector, "payment_ledger_entries")
        with op.batch_alter_table("payment_ledger_entries") as batch_op:
            if "idempotency_key" not in cols:
                batch_op.add_column(sa.Column("idempotency_key", sa.String(), nullable=True))
            if "uq_ledger_idempotency_key" not in uqs:
                batch_op.create_unique_constraint("uq_ledger_idempotency_key", ["idempotency_key"])

    # 7. disputes
    if "disputes" in existing_tables:
        cols = _col_names(inspector, "disputes")
        with op.batch_alter_table("disputes") as batch_op:
            if "seller_id" not in cols:
                batch_op.add_column(sa.Column("seller_id", sa.String(), sa.ForeignKey("farmer_profiles.id", name="fk_disputes_seller_id"), nullable=True))
            if "seller_response" not in cols:
                batch_op.add_column(sa.Column("seller_response", sa.Text(), nullable=True))
            if "seller_responded_at" not in cols:
                batch_op.add_column(sa.Column("seller_responded_at", sa.DateTime(timezone=True), nullable=True))

    # 8. mandi_cache_metadata (sync unique scope with state and nullable last_fetched_at)
    if "mandi_cache_metadata" in existing_tables:
        uqs = _uq_names(inspector, "mandi_cache_metadata")
        with op.batch_alter_table("mandi_cache_metadata") as batch_op:
            batch_op.alter_column("last_fetched_at", existing_type=sa.DateTime(timezone=True), nullable=True)
            if "uq_mandi_cache_scope" in uqs:
                batch_op.drop_constraint("uq_mandi_cache_scope", type_="unique")
            batch_op.create_unique_constraint("uq_mandi_cache_scope", ["state", "district", "market", "commodity"])


def downgrade() -> None:
    """Downgrade Phase 4 schema changes."""
    conn = op.get_bind()
    inspector = Inspector.from_engine(conn)
    existing_tables = set(inspector.get_table_names())

    if "disputes" in existing_tables and conn.dialect.name != "sqlite":
        cols = _col_names(inspector, "disputes")
        with op.batch_alter_table("disputes") as batch_op:
            for col in ("seller_responded_at", "seller_response", "seller_id"):
                if col in cols:
                    batch_op.drop_column(col)

    if "payments" in existing_tables and conn.dialect.name != "sqlite":
        cols = _col_names(inspector, "payments")
        with op.batch_alter_table("payments") as batch_op:
            for col in ("last_release_attempt_at", "last_release_error", "auto_release_attempts"):
                if col in cols:
                    batch_op.drop_column(col)

    if "delivery_batches" in existing_tables and conn.dialect.name != "sqlite":
        cols = _col_names(inspector, "delivery_batches")
        with op.batch_alter_table("delivery_batches") as batch_op:
            for col in ("dispatch_priority", "min_remaining_shelf_life_days", "requires_cold_chain"):
                if col in cols:
                    batch_op.drop_column(col)

    if "produce" in existing_tables and conn.dialect.name != "sqlite":
        cols = _col_names(inspector, "produce")
        with op.batch_alter_table("produce") as batch_op:
            for col in ("image_url", "requires_cold_chain", "expiry_date", "expected_shelf_life_days", "harvest_date"):
                if col in cols:
                    batch_op.drop_column(col)
