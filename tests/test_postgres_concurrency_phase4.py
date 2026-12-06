"""
Phase 4 PostgreSQL Migration, Integrity Constraint & Concurrency Test Suite.
Executes against a real PostgreSQL 16 database using independent SQLAlchemy sessions
and genuine multi-threaded concurrent execution (threading.Barrier).
"""

import os
import sys
import json
import unittest
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from datetime import datetime, timezone, timedelta
from unittest.mock import patch

current_dir = os.path.dirname(os.path.abspath(__file__))
backend_dir = os.path.abspath(os.path.join(current_dir, "..", "backend"))
if backend_dir not in sys.path:
    sys.path.insert(0, backend_dir)

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, text, inspect
from sqlalchemy.orm import sessionmaker
from fastapi import HTTPException

from app import models, schemas
from app.database import Base
from app.utils.security import hash_password
from app.services.order_engine import create_order, cancel_order
from app.services.payment_engine import (
    initiate_payment,
    verify_payment,
    settle_payout,
    refund_payment,
    confirm_receiver_receipt,
    process_eligible_escrow_releases,
)
from app.services.dispute_engine import submit_dispute
from app.services.payment_gateways import get_payment_gateway

PG_TEST_URL = os.environ.get(
    "PG_TEST_DATABASE_URL",
    "postgresql+psycopg2://farmcart_user:farmcart_password@localhost:5432/farmcart_test",
)


def _pg_available() -> bool:
    try:
        eng = create_engine(PG_TEST_URL, pool_pre_ping=True)
        with eng.connect() as conn:
            conn.execute(text("SELECT 1"))
        eng.dispose()
        return True
    except Exception:
        return False


@unittest.skipUnless(_pg_available(), "PostgreSQL test server not reachable at PG_TEST_DATABASE_URL")
class TestPostgresMigrationsAndConcurrency(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.engine = create_engine(PG_TEST_URL, pool_pre_ping=True, pool_size=20, max_overflow=20)
        cls.SessionFactory = sessionmaker(autocommit=False, autoflush=False, bind=cls.engine)

        # Validate Alembic migrations against a completely fresh PostgreSQL database
        with cls.engine.begin() as conn:
            conn.execute(text("DROP SCHEMA public CASCADE; CREATE SCHEMA public;"))

        alembic_cfg = Config(os.path.join(backend_dir, "alembic.ini"))
        alembic_cfg.set_main_option("script_location", os.path.join(backend_dir, "alembic"))
        alembic_cfg.set_main_option("sqlalchemy.url", PG_TEST_URL)
        os.environ["DATABASE_URL"] = PG_TEST_URL
        command.upgrade(alembic_cfg, "head")

    @classmethod
    def tearDownClass(cls):
        cls.engine.dispose()

    def setUp(self):
        # Clean all tables between tests without dropping schema created by Alembic
        with self.engine.begin() as conn:
            table_names = [t for t in Base.metadata.tables.keys()]
            if table_names:
                conn.execute(text("TRUNCATE TABLE " + ", ".join(table_names) + " RESTART IDENTITY CASCADE;"))

        db = self.SessionFactory()
        try:
            self.zone = models.DeliveryZone(
                name="PG Test Delhi Zone",
                state="Delhi",
                district="Central",
                city="New Delhi",
                serviceable_pincodes=json.dumps(["110001"]),
                min_batch_threshold_kg=50.0,
                max_batch_weight_kg=500.0,
                max_batch_orders=3,
                is_active=True,
            )
            db.add(self.zone)

            farmer_user = models.User(
                name="PG Farmer",
                email="pg_farmer@test.com",
                hashed_password=hash_password("Pass123!"),
                role=models.UserRole.farmer,
            )
            db.add(farmer_user)
            db.flush()

            self.farmer = models.FarmerProfile(
                user_id=farmer_user.id,
                farm_or_fpo_name="PG Organic Farm",
                pickup_location="Delhi Rural",
                latitude=28.70,
                longitude=77.10,
            )
            db.add(self.farmer)
            db.flush()

            self.buyer_ids = []
            for idx in range(10):
                bu = models.User(
                    name=f"PG Buyer {idx}",
                    email=f"pg_buyer_{idx}@test.com",
                    hashed_password=hash_password("Pass123!"),
                    role=models.UserRole.buyer,
                )
                db.add(bu)
                db.flush()
                bp = models.BuyerProfile(
                    user_id=bu.id,
                    buyer_type=models.BuyerType.individual,
                    default_location="Connaught Place, Delhi",
                    pincode="110001",
                    latitude=28.63,
                    longitude=77.21,
                )
                db.add(bp)
                db.flush()
                self.buyer_ids.append((bp.id, bu.id))

            self.produce = models.Produce(
                farmer_id=self.farmer.id,
                product_name="PG Tomatoes",
                quantity_available=10.0,
                unit="kg",
                quality_grade="A",
                price_per_unit=40.0,
                harvest_date=datetime.now(timezone.utc),
                expected_shelf_life_days=7,
                expiry_date=datetime.now(timezone.utc) + timedelta(days=7),
                pickup_location="Delhi Rural",
                status=models.ProduceStatus.available,
            )
            db.add(self.produce)

            self.second_produce = models.Produce(
                farmer_id=self.farmer.id,
                product_name="PG Onions",
                quantity_available=2.0,
                unit="kg",
                quality_grade="B",
                price_per_unit=30.0,
                harvest_date=datetime.now(timezone.utc),
                expected_shelf_life_days=14,
                expiry_date=datetime.now(timezone.utc) + timedelta(days=14),
                pickup_location="Delhi Rural",
                status=models.ProduceStatus.available,
            )
            db.add(self.second_produce)

            partner = models.LogisticsPartner(
                name="PG Fleet Van",
                vehicle_type=models.VehicleType.van,
                capacity_kg=1000.0,
                cost_per_km=10.0,
                base_cost=50.0,
                is_available=True,
                supports_cold_chain=True,
                rating=4.8,
            )
            db.add(partner)
            db.commit()

            self.produce_id = self.produce.id
            self.second_produce_id = self.second_produce.id
        finally:
            db.close()

    def test_alembic_schema_matches_models(self):
        """Verify Alembic migrated PostgreSQL schema matches all SQLAlchemy models and constraints."""
        insp = inspect(self.engine)
        db_tables = set(insp.get_table_names()) - {"alembic_version"}
        model_tables = set(Base.metadata.tables.keys())
        self.assertEqual(model_tables - db_tables, set())

        produce_cks = {c["name"] for c in insp.get_check_constraints("produce")}
        self.assertIn("ck_produce_quantity_nonneg", produce_cks)
        self.assertIn("ck_produce_quality_grade", produce_cks)

    def test_concurrent_orders_never_oversell_or_go_negative(self):
        """
        10 units available; 8 concurrent buyers each request 2 units (16 total).
        Deterministic guarantee: at most 5 succeed (10 units), 3 fail, stock == 0.
        """
        n_threads = 8
        barrier = Barrier(n_threads)
        produce_id = self.produce_id
        buyer_ids = self.buyer_ids[:n_threads]

        def worker(buyer_pair):
            bp_id, _ = buyer_pair
            db = self.SessionFactory()
            try:
                buyer = db.query(models.BuyerProfile).filter(models.BuyerProfile.id == bp_id).first()
                payload = schemas.OrderCreate(
                    order_type=models.OrderType.individual,
                    delivery_mode=models.DeliveryMode.home_delivery,
                    delivery_location="Connaught Place, Delhi",
                    pincode="110001",
                    delivery_slot="2026-12-01|morning",
                    items=[schemas.OrderItemCreate(produce_id=produce_id, quantity=2.0)],
                )
                barrier.wait(timeout=10)
                order = create_order(db, buyer, payload)
                return ("ok", order.id)
            except HTTPException as exc:
                return ("rejected", exc.status_code)
            finally:
                db.close()

        with ThreadPoolExecutor(max_workers=n_threads) as pool:
            results = list(pool.map(worker, buyer_ids))

        successes = [r for r in results if r[0] == "ok"]
        rejections = [r for r in results if r[0] == "rejected"]

        self.assertEqual(len(successes), 5)
        self.assertEqual(len(rejections), 3)

        db = self.SessionFactory()
        try:
            prod = db.query(models.Produce).filter(models.Produce.id == produce_id).first()
            self.assertEqual(prod.quantity_available, 0.0)
            self.assertEqual(prod.status, models.ProduceStatus.sold_out)

            total_ordered = sum(
                oi.quantity
                for oi in db.query(models.OrderItem).filter(models.OrderItem.produce_id == produce_id).all()
            )
            self.assertEqual(total_ordered, 10.0)

            # Verify batch dual capacity (max_orders=3) was never violated concurrently
            batches = db.query(models.DeliveryBatch).all()
            self.assertGreaterEqual(len(batches), 2)
            for b in batches:
                self.assertLessEqual(b.current_order_count, 3)
        finally:
            db.close()

    def test_concurrent_race_for_last_remaining_unit(self):
        """5 concurrent buyers race for the final 1 available unit -> exactly 1 wins."""
        db = self.SessionFactory()
        try:
            prod = db.query(models.Produce).filter(models.Produce.id == self.produce_id).first()
            prod.quantity_available = 1.0
            db.commit()
        finally:
            db.close()

        n_threads = 5
        barrier = Barrier(n_threads)

        def worker(buyer_pair):
            bp_id, _ = buyer_pair
            s = self.SessionFactory()
            try:
                buyer = s.query(models.BuyerProfile).filter(models.BuyerProfile.id == bp_id).first()
                payload = schemas.OrderCreate(
                    order_type=models.OrderType.individual,
                    delivery_mode=models.DeliveryMode.home_delivery,
                    delivery_location="Connaught Place, Delhi",
                    pincode="110001",
                    delivery_slot="2026-12-01|morning",
                    items=[schemas.OrderItemCreate(produce_id=self.produce_id, quantity=1.0)],
                )
                barrier.wait(timeout=10)
                create_order(s, buyer, payload)
                return "ok"
            except HTTPException:
                return "rejected"
            finally:
                s.close()

        with ThreadPoolExecutor(max_workers=n_threads) as pool:
            results = list(pool.map(worker, self.buyer_ids[:n_threads]))

        self.assertEqual(results.count("ok"), 1)
        self.assertEqual(results.count("rejected"), 4)

    def test_rollback_on_partial_order_failure(self):
        """If item 1 has stock but item 2 fails, item 1's stock deduction is rolled back completely."""
        db = self.SessionFactory()
        try:
            buyer = db.query(models.BuyerProfile).filter(models.BuyerProfile.id == self.buyer_ids[0][0]).first()
            payload = schemas.OrderCreate(
                order_type=models.OrderType.individual,
                delivery_mode=models.DeliveryMode.home_delivery,
                delivery_location="Connaught Place, Delhi",
                pincode="110001",
                delivery_slot="2026-12-01|morning",
                items=[
                    schemas.OrderItemCreate(produce_id=self.produce_id, quantity=4.0),       # valid (10 available)
                    schemas.OrderItemCreate(produce_id=self.second_produce_id, quantity=5.0), # fails (only 2 available)
                ],
            )
            with self.assertRaises(HTTPException):
                create_order(db, buyer, payload)
        finally:
            db.close()

        verify_db = self.SessionFactory()
        try:
            p1 = verify_db.query(models.Produce).filter(models.Produce.id == self.produce_id).first()
            p2 = verify_db.query(models.Produce).filter(models.Produce.id == self.second_produce_id).first()
            self.assertEqual(p1.quantity_available, 10.0)
            self.assertEqual(p2.quantity_available, 2.0)
            self.assertEqual(verify_db.query(models.Order).count(), 0)
        finally:
            verify_db.close()

    def test_concurrent_duplicate_order_idempotency(self):
        """Simultaneous identical requests with the same idempotency_key deduct stock only once."""
        n_threads = 4
        barrier = Barrier(n_threads)
        bp_id = self.buyer_ids[0][0]
        idem_key = "pg-idem-checkout-001"

        def worker(_):
            s = self.SessionFactory()
            try:
                buyer = s.query(models.BuyerProfile).filter(models.BuyerProfile.id == bp_id).first()
                payload = schemas.OrderCreate(
                    order_type=models.OrderType.individual,
                    delivery_mode=models.DeliveryMode.home_delivery,
                    delivery_location="Connaught Place, Delhi",
                    pincode="110001",
                    delivery_slot="2026-12-01|morning",
                    idempotency_key=idem_key,
                    items=[schemas.OrderItemCreate(produce_id=self.produce_id, quantity=3.0)],
                )
                barrier.wait(timeout=10)
                order = create_order(s, buyer, payload)
                return order.id
            finally:
                s.close()

        with ThreadPoolExecutor(max_workers=n_threads) as pool:
            order_ids = list(pool.map(worker, range(n_threads)))

        self.assertEqual(len(set(order_ids)), 1)
        db = self.SessionFactory()
        try:
            prod = db.query(models.Produce).filter(models.Produce.id == self.produce_id).first()
            self.assertEqual(prod.quantity_available, 7.0)
            self.assertEqual(db.query(models.Order).count(), 1)
        finally:
            db.close()

    def test_concurrent_cancellation_restores_stock_once(self):
        """Concurrent cancel calls on the same order restore inventory exactly once."""
        db = self.SessionFactory()
        try:
            bp_id, bu_id = self.buyer_ids[0]
            buyer = db.query(models.BuyerProfile).filter(models.BuyerProfile.id == bp_id).first()
            order = create_order(
                db,
                buyer,
                schemas.OrderCreate(
                    order_type=models.OrderType.individual,
                    delivery_mode=models.DeliveryMode.home_delivery,
                    delivery_location="Connaught Place, Delhi",
                    pincode="110001",
                    delivery_slot="2026-12-01|morning",
                    items=[schemas.OrderItemCreate(produce_id=self.produce_id, quantity=4.0)],
                ),
            )
            order_id = order.id
        finally:
            db.close()

        n_threads = 3
        barrier = Barrier(n_threads)

        def cancel_worker(_):
            s = self.SessionFactory()
            try:
                actor = s.query(models.User).filter(models.User.id == bu_id).first()
                barrier.wait(timeout=10)
                cancel_order(s, order_id=order_id, actor=actor, reason="Concurrent cancel")
                return "ok"
            except HTTPException:
                return "rejected"
            finally:
                s.close()

        with ThreadPoolExecutor(max_workers=n_threads) as pool:
            outcomes = list(pool.map(cancel_worker, range(n_threads)))

        self.assertEqual(outcomes.count("ok"), 1)
        self.assertEqual(outcomes.count("rejected"), 2)

        db = self.SessionFactory()
        try:
            prod = db.query(models.Produce).filter(models.Produce.id == self.produce_id).first()
            self.assertEqual(prod.quantity_available, 10.0)
        finally:
            db.close()

    def test_concurrent_payment_verify_and_settlement_idempotency(self):
        """Concurrent verify_payment and settle_payout calls produce zero duplicate ledger entries."""
        db = self.SessionFactory()
        try:
            bp_id, _ = self.buyer_ids[0]
            buyer = db.query(models.BuyerProfile).filter(models.BuyerProfile.id == bp_id).first()
            order = create_order(
                db,
                buyer,
                schemas.OrderCreate(
                    order_type=models.OrderType.individual,
                    delivery_mode=models.DeliveryMode.home_delivery,
                    delivery_location="Connaught Place, Delhi",
                    pincode="110001",
                    delivery_slot="2026-12-01|morning",
                    items=[schemas.OrderItemCreate(produce_id=self.produce_id, quantity=5.0)],
                ),
            )
            init_resp = initiate_payment(db, order, provider_name="mock")
            pay_id = init_resp.payment_id
            gw_order_id = init_resp.gateway_order_id
            gw = get_payment_gateway("mock")
            gw_pay_id = "pay_pg_concurrent_1"
            sig = gw.generate_mock_signature(gw_order_id, gw_pay_id)
        finally:
            db.close()

        n_threads = 4
        barrier = Barrier(n_threads)

        def verify_worker(_):
            s = self.SessionFactory()
            try:
                barrier.wait(timeout=10)
                p = verify_payment(s, pay_id, gw_order_id, gw_pay_id, sig)
                return p.status
            finally:
                s.close()

        with ThreadPoolExecutor(max_workers=n_threads) as pool:
            statuses = list(pool.map(verify_worker, range(n_threads)))

        self.assertTrue(all(st == "paid" for st in statuses))

        db = self.SessionFactory()
        try:
            paid_entries = (
                db.query(models.PaymentLedgerEntry)
                .filter(
                    models.PaymentLedgerEntry.payment_id == pay_id,
                    models.PaymentLedgerEntry.new_status == "paid",
                )
                .count()
            )
            self.assertEqual(paid_entries, 1)

            # Settle concurrently across multiple workers -> single settled ledger row
            barrier2 = Barrier(n_threads)

            def settle_worker(_):
                s = self.SessionFactory()
                try:
                    barrier2.wait(timeout=10)
                    p = settle_payout(s, pay_id)
                    return p.status
                finally:
                    s.close()

            with ThreadPoolExecutor(max_workers=n_threads) as pool:
                s_statuses = list(pool.map(settle_worker, range(n_threads)))

            self.assertTrue(all(st == "settled" for st in s_statuses))
            settled_entries = (
                db.query(models.PaymentLedgerEntry)
                .filter(
                    models.PaymentLedgerEntry.payment_id == pay_id,
                    models.PaymentLedgerEntry.new_status == "settled",
                )
                .count()
            )
            self.assertEqual(settled_entries, 1)
        finally:
            db.close()

    def test_concurrent_multi_item_order_all_or_nothing(self):
        """
        Scenario 3: Concurrent multi-item order where item 2 becomes insufficient concurrently.
        Enforces all-or-nothing inventory reservation with zero partial stock deduction.
        """
        # Produce 1 has 10 units; second_produce has 2 units.
        # Thread A wants 2 units of second_produce; Thread B wants 4 units of produce1 + 2 units of second_produce.
        barrier = Barrier(2)
        p1_id = self.produce_id
        p2_id = self.second_produce_id
        b_a, _ = self.buyer_ids[0]
        b_b, _ = self.buyer_ids[1]

        def order_second_only():
            s = self.SessionFactory()
            try:
                buyer = s.query(models.BuyerProfile).filter(models.BuyerProfile.id == b_a).first()
                payload = schemas.OrderCreate(
                    order_type=models.OrderType.individual,
                    delivery_mode=models.DeliveryMode.home_delivery,
                    delivery_location="CP, Delhi",
                    pincode="110001",
                    delivery_slot="2026-12-01|morning",
                    items=[schemas.OrderItemCreate(produce_id=p2_id, quantity=2.0)],
                )
                barrier.wait(timeout=10)
                create_order(s, buyer, payload)
                return ("single", "ok")
            except HTTPException:
                return ("single", "rejected")
            finally:
                s.close()

        def order_multi_item():
            s = self.SessionFactory()
            try:
                buyer = s.query(models.BuyerProfile).filter(models.BuyerProfile.id == b_b).first()
                payload = schemas.OrderCreate(
                    order_type=models.OrderType.individual,
                    delivery_mode=models.DeliveryMode.home_delivery,
                    delivery_location="CP, Delhi",
                    pincode="110001",
                    delivery_slot="2026-12-01|morning",
                    items=[
                        schemas.OrderItemCreate(produce_id=p1_id, quantity=4.0),
                        schemas.OrderItemCreate(produce_id=p2_id, quantity=2.0),
                    ],
                )
                barrier.wait(timeout=10)
                create_order(s, buyer, payload)
                return ("multi", "ok")
            except HTTPException:
                return ("multi", "rejected")
            finally:
                s.close()

        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(order_second_only)
            f2 = pool.submit(order_multi_item)
            outcomes = dict([f1.result(), f2.result()])

        self.assertEqual(list(outcomes.values()).count("ok"), 1)
        self.assertEqual(list(outcomes.values()).count("rejected"), 1)

        db = self.SessionFactory()
        try:
            p1 = db.query(models.Produce).filter(models.Produce.id == p1_id).first()
            p2 = db.query(models.Produce).filter(models.Produce.id == p2_id).first()
            self.assertEqual(p2.quantity_available, 0.0)
            if outcomes["multi"] == "rejected":
                # Zero partial deduction allowed on item 1 when multi-item order fails on item 2
                self.assertEqual(p1.quantity_available, 10.0)
            else:
                self.assertEqual(p1.quantity_available, 6.0)
        finally:
            db.close()

    def test_rollback_on_injected_mid_transaction_failure(self):
        """
        Scenario 4: Intentional exception raised AFTER inventory UPDATE executes inside create_order.
        Verifies complete PostgreSQL transaction rollback (no stock loss, no orphaned order/items).
        """
        db = self.SessionFactory()
        try:
            buyer = db.query(models.BuyerProfile).filter(models.BuyerProfile.id == self.buyer_ids[0][0]).first()
            payload = schemas.OrderCreate(
                order_type=models.OrderType.individual,
                delivery_mode=models.DeliveryMode.home_delivery,
                delivery_location="CP, Delhi",
                pincode="110001",
                delivery_slot="2026-12-01|morning",
                items=[schemas.OrderItemCreate(produce_id=self.produce_id, quantity=5.0)],
            )
            with patch("app.services.order_engine.try_batch_individual_order", side_effect=RuntimeError("Simulated batch DB outage")):
                with self.assertRaises(RuntimeError):
                    create_order(db, buyer, payload)
        finally:
            db.close()

        verify_db = self.SessionFactory()
        try:
            p1 = verify_db.query(models.Produce).filter(models.Produce.id == self.produce_id).first()
            self.assertEqual(p1.quantity_available, 10.0)
            self.assertEqual(verify_db.query(models.Order).count(), 0)
            self.assertEqual(verify_db.query(models.OrderItem).count(), 0)
        finally:
            verify_db.close()

    def test_concurrent_cancellation_and_new_purchase(self):
        """
        Scenario 5: Cancel an existing 4-unit order concurrently while 4 buyers place new 2-unit orders.
        Verifies exact inventory conservation: 10 - active_ordered == quantity_available, never negative.
        """
        db = self.SessionFactory()
        try:
            bp0_id, bu0_id = self.buyer_ids[0]
            buyer0 = db.query(models.BuyerProfile).filter(models.BuyerProfile.id == bp0_id).first()
            orig_order = create_order(
                db,
                buyer0,
                schemas.OrderCreate(
                    order_type=models.OrderType.individual,
                    delivery_mode=models.DeliveryMode.home_delivery,
                    delivery_location="CP, Delhi",
                    pincode="110001",
                    delivery_slot="2026-12-01|morning",
                    items=[schemas.OrderItemCreate(produce_id=self.produce_id, quantity=4.0)],
                ),
            )
            orig_order_id = orig_order.id
        finally:
            db.close()

        barrier = Barrier(5)

        def cancel_existing():
            s = self.SessionFactory()
            try:
                actor = s.query(models.User).filter(models.User.id == bu0_id).first()
                barrier.wait(timeout=10)
                cancel_order(s, order_id=orig_order_id, actor=actor, reason="Simultaneous cancel")
                return "cancelled"
            except HTTPException:
                return "cancel_rejected"
            finally:
                s.close()

        def buy_two(buyer_pair):
            bp_id, _ = buyer_pair
            s = self.SessionFactory()
            try:
                buyer = s.query(models.BuyerProfile).filter(models.BuyerProfile.id == bp_id).first()
                payload = schemas.OrderCreate(
                    order_type=models.OrderType.individual,
                    delivery_mode=models.DeliveryMode.home_delivery,
                    delivery_location="CP, Delhi",
                    pincode="110001",
                    delivery_slot="2026-12-01|morning",
                    items=[schemas.OrderItemCreate(produce_id=self.produce_id, quantity=2.0)],
                )
                barrier.wait(timeout=10)
                create_order(s, buyer, payload)
                return "bought"
            except HTTPException:
                return "buy_rejected"
            finally:
                s.close()

        with ThreadPoolExecutor(max_workers=5) as pool:
            f_cancel = pool.submit(cancel_existing)
            f_buys = [pool.submit(buy_two, self.buyer_ids[idx]) for idx in range(1, 5)]
            cancel_res = f_cancel.result()
            buy_res = [f.result() for f in f_buys]

        self.assertEqual(cancel_res, "cancelled")

        verify_db = self.SessionFactory()
        try:
            p = verify_db.query(models.Produce).filter(models.Produce.id == self.produce_id).first()
            self.assertGreaterEqual(p.quantity_available, 0.0)
            self.assertLessEqual(p.quantity_available, 10.0)

            active_qty = sum(
                oi.quantity
                for oi in verify_db.query(models.OrderItem)
                .join(models.Order, models.OrderItem.order_id == models.Order.id)
                .filter(
                    models.OrderItem.produce_id == self.produce_id,
                    models.Order.status != models.OrderStatus.cancelled,
                )
                .all()
            )
            self.assertEqual(active_qty, buy_res.count("bought") * 2.0)
            self.assertEqual(p.quantity_available, 10.0 - active_qty)
        finally:
            verify_db.close()

    def test_concurrent_inventory_restoration_and_refund_idempotency(self):
        """
        Scenario 6: Order with held payment is cancelled & refunded concurrently.
        Stock must restore exactly once (back to 10.0) and ledger contains single refund/cancel trace.
        """
        db = self.SessionFactory()
        try:
            admin_user = models.User(
                name="PG Admin",
                email="pg_admin@test.com",
                hashed_password=hash_password("Pass123!"),
                role=models.UserRole.admin,
            )
            db.add(admin_user)
            db.flush()
            admin_id = admin_user.id

            bp_id, bu_id = self.buyer_ids[0]
            buyer = db.query(models.BuyerProfile).filter(models.BuyerProfile.id == bp_id).first()
            order = create_order(
                db,
                buyer,
                schemas.OrderCreate(
                    order_type=models.OrderType.individual,
                    delivery_mode=models.DeliveryMode.home_delivery,
                    delivery_location="CP, Delhi",
                    pincode="110001",
                    delivery_slot="2026-12-01|morning",
                    items=[schemas.OrderItemCreate(produce_id=self.produce_id, quantity=6.0)],
                ),
            )
            init_resp = initiate_payment(db, order, provider_name="mock")
            gw = get_payment_gateway("mock")
            verify_payment(
                db,
                init_resp.payment_id,
                init_resp.gateway_order_id,
                "pay_pg_restore_1",
                gw.generate_mock_signature(init_resp.gateway_order_id, "pay_pg_restore_1"),
            )
            order_id = order.id
            pay_id = init_resp.payment_id
        finally:
            db.close()

        # Cancel concurrently 3 times -> exactly 1 cancel restores +6 units cleanly
        n_threads = 3
        barrier = Barrier(n_threads)

        def cancel_task(_):
            s = self.SessionFactory()
            try:
                actor = s.query(models.User).filter(models.User.id == bu_id).first()
                barrier.wait(timeout=10)
                cancel_order(s, order_id=order_id, actor=actor, reason="Restore test")
                return "ok"
            except HTTPException:
                return "rejected"
            finally:
                s.close()

        with ThreadPoolExecutor(max_workers=n_threads) as pool:
            c_res = list(pool.map(cancel_task, range(n_threads)))
        self.assertEqual(c_res.count("ok"), 1)

        # Concurrent refund_payment calls remain idempotent (payment already refunded by cancel)
        barrier2 = Barrier(n_threads)

        def refund_task(_):
            s = self.SessionFactory()
            try:
                actor = s.query(models.User).filter(models.User.id == admin_id).first()
                barrier2.wait(timeout=10)
                p = refund_payment(s, pay_id, actor, reason="Duplicate check")
                return p.status
            finally:
                s.close()

        with ThreadPoolExecutor(max_workers=n_threads) as pool:
            r_res = list(pool.map(refund_task, range(n_threads)))
        self.assertTrue(all(st == "refunded" for st in r_res))

        verify_db = self.SessionFactory()
        try:
            prod = verify_db.query(models.Produce).filter(models.Produce.id == self.produce_id).first()
            self.assertEqual(prod.quantity_available, 10.0)
            refund_ledger = (
                verify_db.query(models.PaymentLedgerEntry)
                .filter(
                    models.PaymentLedgerEntry.payment_id == pay_id,
                    models.PaymentLedgerEntry.new_status == "refunded",
                )
                .count()
            )
            self.assertEqual(refund_ledger, 1)
        finally:
            verify_db.close()

    def test_concurrent_multi_worker_escrow_release_skip_locked(self):
        """
        Scenario 7 & Multi-Worker Safety: 4 concurrent worker threads run process_eligible_escrow_releases
        across 3 eligible delivered payments using PostgreSQL SKIP LOCKED lease claiming.
        Total settlements across all workers must equal exactly 3, with zero duplicates.
        """
        gw = get_payment_gateway("mock")
        pay_ids = []
        db = self.SessionFactory()
        try:
            past_time = datetime.now(timezone.utc) - timedelta(hours=30)
            for idx in range(3):
                bp_id, bu_id = self.buyer_ids[idx]
                buyer = db.query(models.BuyerProfile).filter(models.BuyerProfile.id == bp_id).first()
                buyer_user = db.query(models.User).filter(models.User.id == bu_id).first()
                order = create_order(
                    db,
                    buyer,
                    schemas.OrderCreate(
                        order_type=models.OrderType.individual,
                        delivery_mode=models.DeliveryMode.home_delivery,
                        delivery_location="CP, Delhi",
                        pincode="110001",
                        delivery_slot="2026-12-01|morning",
                        items=[schemas.OrderItemCreate(produce_id=self.produce_id, quantity=2.0)],
                    ),
                )
                init_r = initiate_payment(db, order, provider_name="mock")
                verify_payment(
                    db,
                    init_r.payment_id,
                    init_r.gateway_order_id,
                    f"pay_mw_{idx}",
                    gw.generate_mock_signature(init_r.gateway_order_id, f"pay_mw_{idx}"),
                )
                deliv = models.Delivery(
                    order_id=order.id,
                    logistics_partner_id=db.query(models.LogisticsPartner).first().id,
                    delivery_mode="home_delivery",
                    delivery_cost=40.0,
                    status=models.DeliveryStatus.in_transit,
                )
                db.add(deliv)
                db.commit()
                confirm_receiver_receipt(db, deliv.id, buyer_user)
                # Age delivery & deadline past 24h window
                order.delivered_at = past_time
                pay = db.query(models.Payment).filter(models.Payment.id == init_r.payment_id).first()
                pay.buyer_confirmation_deadline = past_time + timedelta(hours=24)
                db.commit()
                pay_ids.append(pay.id)
        finally:
            db.close()

        n_workers = 4
        barrier = Barrier(n_workers)

        def escrow_worker(w_idx):
            barrier.wait(timeout=10)
            return process_eligible_escrow_releases(
                session_factory=self.SessionFactory,
                worker_id=f"pg-worker-{w_idx}",
            )

        with ThreadPoolExecutor(max_workers=n_workers) as pool:
            summaries = list(pool.map(escrow_worker, range(n_workers)))

        total_released = sum(s["released"] for s in summaries)
        total_failed = sum(s["failed"] for s in summaries)
        self.assertEqual(total_failed, 0)
        self.assertEqual(total_released, 3)

        verify_db = self.SessionFactory()
        try:
            for pid in pay_ids:
                p = verify_db.query(models.Payment).filter(models.Payment.id == pid).first()
                self.assertEqual(p.status, "settled")
                self.assertIsNone(p.processing_owner)
                settled_cnt = (
                    verify_db.query(models.PaymentLedgerEntry)
                    .filter(
                        models.PaymentLedgerEntry.payment_id == pid,
                        models.PaymentLedgerEntry.new_status == "settled",
                    )
                    .count()
                )
                self.assertEqual(settled_cnt, 1)
        finally:
            verify_db.close()

    def test_concurrent_dispute_vs_auto_release_race(self):
        """
        Scenario 8: Dispute filing races directly against automatic escrow release right at window boundary.
        Outcome must be mutually exclusive: either dispute holds payment OR settlement completes cleanly;
        never held + settled, zero deadlocks, zero contradictory ledger entries.
        """
        gw = get_payment_gateway("mock")
        for round_idx in range(3):
            # Restore produce stock between rounds
            setup_db = self.SessionFactory()
            try:
                p = setup_db.query(models.Produce).filter(models.Produce.id == self.produce_id).first()
                p.quantity_available = 10.0
                p.status = models.ProduceStatus.available
                bp_id, bu_id = self.buyer_ids[round_idx]
                buyer = setup_db.query(models.BuyerProfile).filter(models.BuyerProfile.id == bp_id).first()
                buyer_user = setup_db.query(models.User).filter(models.User.id == bu_id).first()
                order = create_order(
                    setup_db,
                    buyer,
                    schemas.OrderCreate(
                        order_type=models.OrderType.individual,
                        delivery_mode=models.DeliveryMode.home_delivery,
                        delivery_location="CP, Delhi",
                        pincode="110001",
                        delivery_slot="2026-12-01|morning",
                        items=[schemas.OrderItemCreate(produce_id=self.produce_id, quantity=2.0)],
                    ),
                )
                init_r = initiate_payment(setup_db, order, provider_name="mock")
                verify_payment(
                    setup_db,
                    init_r.payment_id,
                    init_r.gateway_order_id,
                    f"pay_race_{round_idx}",
                    gw.generate_mock_signature(init_r.gateway_order_id, f"pay_race_{round_idx}"),
                )
                deliv = models.Delivery(
                    order_id=order.id,
                    logistics_partner_id=setup_db.query(models.LogisticsPartner).first().id,
                    delivery_mode="home_delivery",
                    delivery_cost=40.0,
                    status=models.DeliveryStatus.in_transit,
                )
                setup_db.add(deliv)
                setup_db.commit()
                confirm_receiver_receipt(setup_db, deliv.id, buyer_user)

                # Delivered 23.9h ago for dispute validity while deadline is artificially expired for race condition test
                order.delivered_at = datetime.now(timezone.utc) - timedelta(hours=23)
                pay = setup_db.query(models.Payment).filter(models.Payment.id == init_r.payment_id).first()
                pay.buyer_confirmation_deadline = datetime.now(timezone.utc) - timedelta(seconds=5)
                setup_db.commit()
                order_id = order.id
                pay_id = pay.id
            finally:
                setup_db.close()

            barrier = Barrier(2)

            def file_dispute():
                s = self.SessionFactory()
                try:
                    b = s.query(models.BuyerProfile).filter(models.BuyerProfile.id == bp_id).first()
                    barrier.wait(timeout=10)
                    d = submit_dispute(
                        s,
                        b,
                        schemas.DisputeCreate(
                            order_id=order_id,
                            reason=schemas.DisputeReason.quality_issue,
                            description="Race window quality claim",
                        ),
                    )
                    return ("dispute_ok", d.id)
                except HTTPException as exc:
                    return ("dispute_rejected", exc.status_code)
                finally:
                    s.close()

            def run_release():
                barrier.wait(timeout=10)
                return process_eligible_escrow_releases(
                    session_factory=self.SessionFactory,
                    worker_id=f"race-worker-{round_idx}",
                )

            with ThreadPoolExecutor(max_workers=2) as pool:
                fd = pool.submit(file_dispute)
                fr = pool.submit(run_release)
                d_outcome = fd.result()
                r_outcome = fr.result()

            self.assertEqual(r_outcome["failed"], 0)

            check_db = self.SessionFactory()
            try:
                p = check_db.query(models.Payment).filter(models.Payment.id == pay_id).first()
                dispute_row = check_db.query(models.Dispute).filter(models.Dispute.order_id == order_id).first()
                settled_cnt = check_db.query(models.PaymentLedgerEntry).filter(
                    models.PaymentLedgerEntry.payment_id == pay_id,
                    models.PaymentLedgerEntry.new_status == "settled",
                ).count()
                hold_cnt = check_db.query(models.PaymentLedgerEntry).filter(
                    models.PaymentLedgerEntry.payment_id == pay_id,
                    models.PaymentLedgerEntry.new_status == "on_hold",
                ).count()

                if d_outcome[0] == "dispute_ok":
                    self.assertEqual(p.status, "on_hold")
                    self.assertTrue(p.is_on_hold)
                    self.assertIsNotNone(dispute_row)
                    self.assertEqual(settled_cnt, 0)
                    self.assertEqual(hold_cnt, 1)
                else:
                    self.assertEqual(p.status, "settled")
                    self.assertFalse(p.is_on_hold)
                    self.assertIsNone(dispute_row)
                    self.assertEqual(settled_cnt, 1)
                    self.assertEqual(hold_cnt, 0)
            finally:
                check_db.close()

    def test_concurrent_bidirectional_multi_item_contention_no_deadlock(self):
        """
        Scenario 9: Overlapping orders request [A, B] vs [B, A] simultaneously.
        Deterministic sorted produce_id row locking must prevent PostgreSQL deadlocks.
        """
        setup_db = self.SessionFactory()
        try:
            p2 = setup_db.query(models.Produce).filter(models.Produce.id == self.second_produce_id).first()
            p2.quantity_available = 10.0
            setup_db.commit()
        finally:
            setup_db.close()

        n_threads = 6
        barrier = Barrier(n_threads)

        def contend_worker(idx):
            bp_id, _ = self.buyer_ids[idx]
            s = self.SessionFactory()
            try:
                buyer = s.query(models.BuyerProfile).filter(models.BuyerProfile.id == bp_id).first()
                items = (
                    [
                        schemas.OrderItemCreate(produce_id=self.produce_id, quantity=2.0),
                        schemas.OrderItemCreate(produce_id=self.second_produce_id, quantity=2.0),
                    ]
                    if idx % 2 == 0
                    else [
                        schemas.OrderItemCreate(produce_id=self.second_produce_id, quantity=2.0),
                        schemas.OrderItemCreate(produce_id=self.produce_id, quantity=2.0),
                    ]
                )
                payload = schemas.OrderCreate(
                    order_type=models.OrderType.individual,
                    delivery_mode=models.DeliveryMode.home_delivery,
                    delivery_location="CP, Delhi",
                    pincode="110001",
                    delivery_slot="2026-12-01|morning",
                    items=items,
                )
                barrier.wait(timeout=10)
                create_order(s, buyer, payload)
                return "ok"
            except HTTPException:
                return "rejected"
            finally:
                s.close()

        with ThreadPoolExecutor(max_workers=n_threads) as pool:
            outcomes = list(pool.map(contend_worker, range(n_threads)))

        self.assertEqual(outcomes.count("ok"), 5)
        self.assertEqual(outcomes.count("rejected"), 1)

        verify_db = self.SessionFactory()
        try:
            p1 = verify_db.query(models.Produce).filter(models.Produce.id == self.produce_id).first()
            p2 = verify_db.query(models.Produce).filter(models.Produce.id == self.second_produce_id).first()
            self.assertEqual(p1.quantity_available, 0.0)
            self.assertEqual(p2.quantity_available, 0.0)
        finally:
            verify_db.close()

    def test_escrow_restart_recovery_and_stale_lease_reclaim_postgres(self):
        """
        Issue 3 Restart & Crash Recovery on PostgreSQL:
          1. Complete order -> payment held -> delivery confirmed -> 24h elapsed -> app restart (fresh engine/pool).
          2. Simulate a crashed worker that left a stale processing_owner & old processing_started_at.
          3. Simulate 1 transient failure triggering bounded next_retry_at backoff.
          4. Verify surviving worker reclaims stale lease, honors retry schedule, and settles exactly once.
        """
        gw = get_payment_gateway("mock")
        db = self.SessionFactory()
        try:
            bp_id, bu_id = self.buyer_ids[0]
            buyer = db.query(models.BuyerProfile).filter(models.BuyerProfile.id == bp_id).first()
            buyer_user = db.query(models.User).filter(models.User.id == bu_id).first()
            order = create_order(
                db,
                buyer,
                schemas.OrderCreate(
                    order_type=models.OrderType.individual,
                    delivery_mode=models.DeliveryMode.home_delivery,
                    delivery_location="CP, Delhi",
                    pincode="110001",
                    delivery_slot="2026-12-01|morning",
                    items=[schemas.OrderItemCreate(produce_id=self.produce_id, quantity=3.0)],
                ),
            )
            init_r = initiate_payment(db, order, provider_name="mock")
            verify_payment(
                db,
                init_r.payment_id,
                init_r.gateway_order_id,
                "pay_restart_pg",
                gw.generate_mock_signature(init_r.gateway_order_id, "pay_restart_pg"),
            )
            deliv = models.Delivery(
                order_id=order.id,
                logistics_partner_id=db.query(models.LogisticsPartner).first().id,
                delivery_mode="home_delivery",
                delivery_cost=35.0,
                status=models.DeliveryStatus.in_transit,
            )
            db.add(deliv)
            db.commit()
            confirm_receiver_receipt(db, deliv.id, buyer_user)

            past_time = datetime.now(timezone.utc) - timedelta(hours=30)
            order.delivered_at = past_time
            pay = db.query(models.Payment).filter(models.Payment.id == init_r.payment_id).first()
            pay.buyer_confirmation_deadline = past_time + timedelta(hours=24)
            # Simulate a crashed worker that held lease 10 minutes ago (> lease_seconds=300)
            pay.processing_owner = "crashed-worker-pid999"
            pay.processing_started_at = datetime.now(timezone.utc) - timedelta(minutes=10)
            db.commit()
            pay_id = pay.id
        finally:
            db.close()

        # Simulate application process restart with a fresh SQLAlchemy engine & SessionFactory
        fresh_engine = create_engine(PG_TEST_URL, pool_pre_ping=True, pool_size=10, max_overflow=10)
        FreshSession = sessionmaker(autocommit=False, autoflush=False, bind=fresh_engine)
        try:
            # First run suffers a transient settlement exception -> records attempt + next_retry_at backoff
            with patch("app.services.payment_engine.settle_payment", side_effect=RuntimeError("Transient PG blip")):
                s1 = process_eligible_escrow_releases(session_factory=FreshSession, worker_id="restarted-worker-1")
            self.assertEqual(s1["failed"], 1)

            chk = FreshSession()
            try:
                p_after_fail = chk.query(models.Payment).filter(models.Payment.id == pay_id).first()
                self.assertEqual(p_after_fail.auto_release_attempts, 1)
                self.assertIsNotNone(p_after_fail.next_retry_at)
                self.assertIsNone(p_after_fail.processing_owner)
                self.assertIn("Transient PG blip", p_after_fail.last_release_error)

                # Immediate poll while backoff active must NOT rapid-retry
                s2 = process_eligible_escrow_releases(session_factory=FreshSession, worker_id="restarted-worker-1")
                self.assertEqual(s2["checked"], 0)

                # Once backoff window elapses, next cycle recovers and settles once
                p_after_fail.next_retry_at = datetime.now(timezone.utc) - timedelta(seconds=1)
                chk.commit()
            finally:
                chk.close()

            s3 = process_eligible_escrow_releases(session_factory=FreshSession, worker_id="restarted-worker-2")
            self.assertEqual(s3["released"], 1)

            fin = FreshSession()
            try:
                p_final = fin.query(models.Payment).filter(models.Payment.id == pay_id).first()
                self.assertEqual(p_final.status, "settled")
                self.assertIsNone(p_final.last_release_error)
                self.assertIsNone(p_final.processing_owner)
                self.assertEqual(
                    fin.query(models.PaymentLedgerEntry)
                    .filter(
                        models.PaymentLedgerEntry.payment_id == pay_id,
                        models.PaymentLedgerEntry.new_status == "settled",
                    )
                    .count(),
                    1,
                )
            finally:
                fin.close()
        finally:
            fresh_engine.dispose()

    def test_repeatability_stress_across_iterations(self):
        """
        Repeatability Evidence: Execute 3 repeated synchronized concurrent oversell waves on PostgreSQL
        verifying zero deadlocks, zero oversells, and exact persisted consistency on every run.
        """
        for wave in range(3):
            setup_db = self.SessionFactory()
            try:
                prod = setup_db.query(models.Produce).filter(models.Produce.id == self.produce_id).first()
                prod.quantity_available = 10.0
                prod.status = models.ProduceStatus.available
                setup_db.commit()
            finally:
                setup_db.close()

            n_threads = 6
            barrier = Barrier(n_threads)

            def wave_buyer(idx):
                bp_id, _ = self.buyer_ids[idx]
                s = self.SessionFactory()
                try:
                    buyer = s.query(models.BuyerProfile).filter(models.BuyerProfile.id == bp_id).first()
                    payload = schemas.OrderCreate(
                        order_type=models.OrderType.individual,
                        delivery_mode=models.DeliveryMode.home_delivery,
                        delivery_location="CP, Delhi",
                        pincode="110001",
                        delivery_slot=f"2026-12-0{wave + 2}|morning",
                        items=[schemas.OrderItemCreate(produce_id=self.produce_id, quantity=3.0)],
                    )
                    barrier.wait(timeout=10)
                    create_order(s, buyer, payload)
                    return "ok"
                except HTTPException:
                    return "rejected"
                finally:
                    s.close()

            with ThreadPoolExecutor(max_workers=n_threads) as pool:
                res = list(pool.map(wave_buyer, range(n_threads)))

            # 10 units / 3 per buyer -> max 3 orders succeed (9 units), remaining 1 unit left, 3 rejected
            self.assertEqual(res.count("ok"), 3)
            self.assertEqual(res.count("rejected"), 3)

            chk = self.SessionFactory()
            try:
                prod = chk.query(models.Produce).filter(models.Produce.id == self.produce_id).first()
                self.assertEqual(prod.quantity_available, 1.0)
            finally:
                chk.close()


if __name__ == "__main__":
    unittest.main()
