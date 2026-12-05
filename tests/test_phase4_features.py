"""
Phase 4 Comprehensive Test Suite:
  - Produce Quality Grading (A, B, C), Harvest Date & Shelf Life Validation
  - Escrow 24h Window, Automatic Release Processor (Restart-Resilient & Retries)
  - Dispute Lifecycle, Seller Responses, Duplicate Resolution Guard
  - Perishability-Aware Batch Priority, Expired Produce Rejection, Strict Cold-Chain
  - Mandi vs. FarmCart Price Comparison & Provenance Accuracy
  - End-to-End FastAPI HTTP API Integration Tests (Auth, RBAC, Orders, Escrow, Logistics)
"""

import json
import os
import sys
import unittest
from datetime import datetime, timezone, timedelta
from unittest.mock import patch

current_dir = os.path.dirname(os.path.abspath(__file__))
backend_dir = os.path.abspath(os.path.join(current_dir, "..", "backend"))
if backend_dir not in sys.path:
    sys.path.insert(0, backend_dir)

from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import models, schemas
from app.database import Base, get_db
from app.main import app
from app.utils.security import hash_password
from app.services.produce_engine import create_produce, update_produce
from app.services.order_engine import create_order, transition_order_status
from app.services.batch_engine import check_and_evaluate_cutoff_batches
from app.services.payment_engine import (
    initiate_payment,
    verify_payment,
    confirm_receiver_receipt,
    process_eligible_escrow_releases,
    settle_payout,
)
from app.services.dispute_engine import submit_dispute, submit_seller_response, resolve_dispute
from app.services.mandi_data_service import compare_mandi_and_farmcart_prices, get_mandi_summary_analytics
from app.services.ogd_client import OGDTimeoutError


class TestPhase4FeaturesAndAPI(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        # StaticPool keeps shared in-memory SQLite across TestClient requests and helper calls
        cls.engine = create_engine(
            "sqlite:///:memory:",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        cls.TestSession = sessionmaker(autocommit=False, autoflush=False, bind=cls.engine)
        Base.metadata.create_all(bind=cls.engine)

    def setUp(self):
        Base.metadata.drop_all(bind=self.engine)
        Base.metadata.create_all(bind=self.engine)
        self.db = self.TestSession()

        def override_get_db():
            s = self.TestSession()
            try:
                yield s
            except Exception:
                s.rollback()
                raise
            finally:
                s.close()

        app.dependency_overrides[get_db] = override_get_db
        self.client = TestClient(app)

        # Users
        self.farmer_user = models.User(
            name="Farmer Ravi", email="ravi@farm.test",
            hashed_password=hash_password("Pass123!"), role=models.UserRole.farmer
        )
        self.buyer_user = models.User(
            name="Buyer Meera", email="meera@buyer.test",
            hashed_password=hash_password("Pass123!"), role=models.UserRole.buyer
        )
        self.logistics_user = models.User(
            name="Fleet Ops", email="fleet@ops.test",
            hashed_password=hash_password("Pass123!"), role=models.UserRole.logistics
        )
        self.admin_user = models.User(
            name="Admin Ops", email="admin@ops.test",
            hashed_password=hash_password("Pass123!"), role=models.UserRole.admin
        )
        self.db.add_all([self.farmer_user, self.buyer_user, self.logistics_user, self.admin_user])
        self.db.flush()

        self.farmer = models.FarmerProfile(
            user_id=self.farmer_user.id,
            farm_or_fpo_name="Ravi Fresh Farms",
            pickup_location="Delhi Rural",
            district="North",
            state="Delhi",
            latitude=28.70,
            longitude=77.10,
        )
        self.buyer = models.BuyerProfile(
            user_id=self.buyer_user.id,
            buyer_type=models.BuyerType.individual,
            default_location="Connaught Place, Delhi",
            pincode="110001",
            latitude=28.63,
            longitude=77.21,
        )
        self.db.add_all([self.farmer, self.buyer])

        self.zone = models.DeliveryZone(
            name="Delhi Central",
            state="Delhi",
            district="Central",
            city="New Delhi",
            serviceable_pincodes=json.dumps(["110001", "110002"]),
            min_batch_threshold_kg=25.0,
            max_batch_weight_kg=500.0,
            max_batch_orders=10,
            is_active=True,
        )
        self.other_zone = models.DeliveryZone(
            name="Mumbai West",
            state="Maharashtra",
            district="Mumbai Suburban",
            city="Mumbai",
            serviceable_pincodes=json.dumps(["400058"]),
            min_batch_threshold_kg=25.0,
            max_batch_weight_kg=500.0,
            max_batch_orders=10,
            is_active=True,
        )
        self.db.add_all([self.zone, self.other_zone])
        self.db.flush()

        self.drop_point = models.SharedDropPoint(
            zone_id=self.zone.id,
            name="CP Hub",
            address_line="Inner Circle, CP",
            city="New Delhi",
            district="Central",
            state="Delhi",
            pincode="110001",
            capacity_orders=2,
            is_active=True,
        )
        self.db.add(self.drop_point)

        self.ambient_partner = models.LogisticsPartner(
            name="Ambient Mini Truck",
            vehicle_type=models.VehicleType.mini_truck,
            capacity_kg=500.0,
            cost_per_km=10.0,
            base_cost=50.0,
            is_available=True,
            supports_cold_chain=False,
            rating=4.5,
        )
        self.db.add(self.ambient_partner)
        self.db.commit()

    def tearDown(self):
        app.dependency_overrides.clear()
        self.db.close()
        Base.metadata.drop_all(bind=self.engine)

    # ---------- 1. Quality Grading & Perishability ----------

    def test_quality_grade_normalization_and_validation(self):
        p = create_produce(
            self.db,
            self.farmer,
            schemas.ProduceCreate(
                product_name="Tomatoes",
                quantity_available=50.0,
                quality_grade="Grade B",
                price_per_unit=30.0,
                expected_shelf_life_days=4,
                pickup_location="Delhi Rural",
            ),
        )
        self.assertEqual(p.quality_grade, "B")
        self.assertEqual(p.expected_shelf_life_days, 4)
        self.assertIsNotNone(p.expiry_date)

        with self.assertRaises(Exception):
            schemas.ProduceCreate(
                product_name="Tomatoes",
                quantity_available=10.0,
                quality_grade="Grade Z",
                price_per_unit=20.0,
                pickup_location="Delhi",
            )

        with self.assertRaises(HTTPException) as ctx:
            create_produce(
                self.db,
                self.farmer,
                schemas.ProduceCreate(
                    product_name="Tomatoes",
                    quantity_available=10.0,
                    quality_grade="A",
                    price_per_unit=20.0,
                    harvest_date=datetime.now(timezone.utc) + timedelta(days=5),
                    pickup_location="Delhi",
                ),
            )
        self.assertEqual(ctx.exception.status_code, 400)

    # ---------- 2. Perishability Batch Priority & Expired Rejection ----------

    def test_expired_produce_rejected_and_shelf_life_priority_dispatch(self):
        now_utc = datetime.now(timezone.utc)
        expired = models.Produce(
            farmer_id=self.farmer.id,
            product_name="Expired Spinach",
            quantity_available=20.0,
            unit="kg",
            quality_grade="A",
            price_per_unit=25.0,
            harvest_date=now_utc - timedelta(days=10),
            expected_shelf_life_days=3,
            expiry_date=now_utc - timedelta(days=7),
            pickup_location="Delhi Rural",
            status=models.ProduceStatus.available,
        )
        short_shelf = create_produce(
            self.db,
            self.farmer,
            schemas.ProduceCreate(
                product_name="Fresh Coriander",
                quantity_available=50.0,
                quality_grade="A",
                price_per_unit=40.0,
                harvest_date=now_utc,
                expected_shelf_life_days=2,
                pickup_location="Delhi Rural",
            ),
        )
        long_shelf = create_produce(
            self.db,
            self.farmer,
            schemas.ProduceCreate(
                product_name="Dry Potatoes",
                quantity_available=50.0,
                quality_grade="A",
                price_per_unit=20.0,
                harvest_date=now_utc,
                expected_shelf_life_days=20,
                pickup_location="Delhi Rural",
            ),
        )
        self.db.add(expired)
        self.db.commit()

        # Expired produce must be rejected
        with self.assertRaises(HTTPException) as ctx:
            create_order(
                self.db,
                self.buyer,
                schemas.OrderCreate(
                    order_type=models.OrderType.individual,
                    delivery_mode=models.DeliveryMode.home_delivery,
                    delivery_location="CP, Delhi",
                    pincode="110001",
                    delivery_slot=(now_utc + timedelta(days=1)).strftime("%Y-%m-%d") + "|morning",
                    items=[schemas.OrderItemCreate(produce_id=expired.id, quantity=2.0)],
                ),
            )
        self.assertEqual(ctx.exception.status_code, 400)
        self.assertIn("expired", ctx.exception.detail.lower())

        slot_tomorrow = (now_utc + timedelta(days=1)).strftime("%Y-%m-%d") + "|morning"
        o_long = create_order(
            self.db,
            self.buyer,
            schemas.OrderCreate(
                order_type=models.OrderType.individual,
                delivery_mode=models.DeliveryMode.home_delivery,
                delivery_location="CP, Delhi",
                pincode="110001",
                delivery_slot=slot_tomorrow,
                items=[schemas.OrderItemCreate(produce_id=long_shelf.id, quantity=5.0)],
            ),
        )
        slot_evening = (now_utc + timedelta(days=1)).strftime("%Y-%m-%d") + "|evening"
        o_short = create_order(
            self.db,
            self.buyer,
            schemas.OrderCreate(
                order_type=models.OrderType.individual,
                delivery_mode=models.DeliveryMode.home_delivery,
                delivery_location="CP, Delhi",
                pincode="110001",
                delivery_slot=slot_evening,
                items=[schemas.OrderItemCreate(produce_id=short_shelf.id, quantity=5.0)],
            ),
        )

        self.assertGreater(o_short.batch.dispatch_priority, o_long.batch.dispatch_priority)

    # ---------- 3. Cold-Chain Compatibility & Drop-Point Capacity ----------

    def test_cold_chain_blocks_incompatible_vehicle_and_allows_compatible(self):
        milk = create_produce(
            self.db,
            self.farmer,
            schemas.ProduceCreate(
                product_name="Fresh Farm Milk",
                quantity_available=50.0,
                unit="litre",
                quality_grade="A",
                price_per_unit=60.0,
                expected_shelf_life_days=3,
                requires_cold_chain=True,
                pickup_location="Delhi Rural",
            ),
        )
        slot = (datetime.now(timezone.utc) + timedelta(days=1)).strftime("%Y-%m-%d") + "|morning"

        # Only ambient_partner exists -> cold-chain order must be rejected (no unsafe fallback!)
        with self.assertRaises(HTTPException) as ctx:
            create_order(
                self.db,
                self.buyer,
                schemas.OrderCreate(
                    order_type=models.OrderType.individual,
                    delivery_mode=models.DeliveryMode.home_delivery,
                    delivery_location="CP, Delhi",
                    pincode="110001",
                    delivery_slot=slot,
                    items=[schemas.OrderItemCreate(produce_id=milk.id, quantity=5.0)],
                ),
            )
        self.assertEqual(ctx.exception.status_code, 400)
        self.assertIn("cold-chain", ctx.exception.detail.lower())

        # Add cold-chain partner -> order succeeds and selects cold-chain batch
        cold_van = models.LogisticsPartner(
            name="Arctic Van",
            vehicle_type=models.VehicleType.van,
            capacity_kg=300.0,
            cost_per_km=15.0,
            base_cost=80.0,
            is_available=True,
            supports_cold_chain=True,
            rating=4.9,
        )
        self.db.add(cold_van)
        self.db.commit()

        order = create_order(
            self.db,
            self.buyer,
            schemas.OrderCreate(
                order_type=models.OrderType.individual,
                delivery_mode=models.DeliveryMode.home_delivery,
                delivery_location="CP, Delhi",
                pincode="110001",
                delivery_slot=slot,
                items=[schemas.OrderItemCreate(produce_id=milk.id, quantity=5.0)],
            ),
        )
        self.assertTrue(order.batch.requires_cold_chain)

    def test_shared_drop_point_capacity_validation(self):
        tomato = create_produce(
            self.db,
            self.farmer,
            schemas.ProduceCreate(
                product_name="Tomatoes",
                quantity_available=100.0,
                quality_grade="A",
                price_per_unit=30.0,
                expected_shelf_life_days=7,
                pickup_location="Delhi Rural",
            ),
        )
        slot = (datetime.now(timezone.utc) + timedelta(days=1)).strftime("%Y-%m-%d") + "|morning"
        # drop_point.capacity_orders is 2 -> 2 orders succeed, 3rd fails
        for _ in range(2):
            create_order(
                self.db,
                self.buyer,
                schemas.OrderCreate(
                    order_type=models.OrderType.individual,
                    delivery_mode=models.DeliveryMode.shared_drop_point,
                    drop_point_id=self.drop_point.id,
                    delivery_location="CP Hub",
                    pincode="110001",
                    delivery_slot=slot,
                    items=[schemas.OrderItemCreate(produce_id=tomato.id, quantity=2.0)],
                ),
            )
        with self.assertRaises(HTTPException) as ctx:
            create_order(
                self.db,
                self.buyer,
                schemas.OrderCreate(
                    order_type=models.OrderType.individual,
                    delivery_mode=models.DeliveryMode.shared_drop_point,
                    drop_point_id=self.drop_point.id,
                    delivery_location="CP Hub",
                    pincode="110001",
                    delivery_slot=slot,
                    items=[schemas.OrderItemCreate(produce_id=tomato.id, quantity=2.0)],
                ),
            )
        self.assertEqual(ctx.exception.status_code, 400)
        self.assertIn("capacity", ctx.exception.detail.lower())

    # ---------- 4. Escrow Auto-Release & Dispute Seller Response ----------

    def test_automatic_escrow_release_respects_24h_and_disputes_and_retries(self):
        tomato = create_produce(
            self.db,
            self.farmer,
            schemas.ProduceCreate(
                product_name="Tomatoes",
                quantity_available=50.0,
                quality_grade="A",
                price_per_unit=40.0,
                expected_shelf_life_days=7,
                pickup_location="Delhi Rural",
            ),
        )
        slot = (datetime.now(timezone.utc) + timedelta(days=1)).strftime("%Y-%m-%d") + "|morning"
        order = create_order(
            self.db,
            self.buyer,
            schemas.OrderCreate(
                order_type=models.OrderType.individual,
                delivery_mode=models.DeliveryMode.home_delivery,
                delivery_location="CP, Delhi",
                pincode="110001",
                delivery_slot=slot,
                items=[schemas.OrderItemCreate(produce_id=tomato.id, quantity=5.0)],
            ),
        )

        init_resp = initiate_payment(self.db, order, provider_name="mock")
        verify_payment(
            self.db,
            init_resp.payment_id,
            init_resp.gateway_order_id,
            "pay_auto_1",
            "valid_mock_signature",
        )
        transition_order_status(self.db, order, target_status="processing", actor=self.farmer_user)
        transition_order_status(self.db, order, target_status="shipped", actor=self.logistics_user)

        delivery = self.db.query(models.Delivery).filter(models.Delivery.order_id == order.id).first()
        confirm_receiver_receipt(self.db, delivery.id, actor=self.buyer_user)

        # Within 24h window -> auto-release must NOT release
        res_early = process_eligible_escrow_releases(session_factory=self.TestSession)
        self.assertEqual(res_early["released"], 0)

        # Simulate 25 hours elapsed -> temporary failure on first attempt, then recovery on retry
        payment = self.db.query(models.Payment).filter(models.Payment.id == init_resp.payment_id).first()
        payment.buyer_confirmation_deadline = datetime.now(timezone.utc) - timedelta(hours=1)
        self.db.commit()

        with patch("app.services.payment_engine.settle_payment", side_effect=RuntimeError("Simulated DB blip")):
            res_fail = process_eligible_escrow_releases(session_factory=self.TestSession)
            self.assertEqual(res_fail["failed"], 1)

        self.db.refresh(payment)
        self.assertEqual(payment.auto_release_attempts, 1)
        self.assertIn("Simulated DB blip", payment.last_release_error)
        self.assertIsNotNone(payment.next_retry_at)

        # Backoff suppresses rapid retry; once retry schedule elapses, retry succeeds cleanly
        payment.next_retry_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        self.db.commit()
        res_ok = process_eligible_escrow_releases(session_factory=self.TestSession)
        self.assertEqual(res_ok["released"], 1)

        self.db.refresh(payment)
        self.assertEqual(payment.status, "settled")
        self.assertIsNone(payment.last_release_error)

        # Idempotent re-run does nothing
        res_again = process_eligible_escrow_releases(session_factory=self.TestSession)
        self.assertEqual(res_again["released"], 0)

    def test_dispute_seller_response_and_duplicate_resolution_guard(self):
        tomato = create_produce(
            self.db,
            self.farmer,
            schemas.ProduceCreate(
                product_name="Tomatoes",
                quantity_available=50.0,
                quality_grade="A",
                price_per_unit=40.0,
                expected_shelf_life_days=7,
                pickup_location="Delhi Rural",
            ),
        )
        slot = (datetime.now(timezone.utc) + timedelta(days=1)).strftime("%Y-%m-%d") + "|morning"
        order = create_order(
            self.db,
            self.buyer,
            schemas.OrderCreate(
                order_type=models.OrderType.individual,
                delivery_mode=models.DeliveryMode.home_delivery,
                delivery_location="CP, Delhi",
                pincode="110001",
                delivery_slot=slot,
                items=[schemas.OrderItemCreate(produce_id=tomato.id, quantity=5.0)],
            ),
        )
        init_resp = initiate_payment(self.db, order, provider_name="mock")
        verify_payment(self.db, init_resp.payment_id, init_resp.gateway_order_id, "pay_disp_1", "valid_mock_signature")
        transition_order_status(self.db, order, target_status="processing", actor=self.farmer_user)
        transition_order_status(self.db, order, target_status="shipped", actor=self.logistics_user)
        delivery = self.db.query(models.Delivery).filter(models.Delivery.order_id == order.id).first()
        confirm_receiver_receipt(self.db, delivery.id, actor=self.buyer_user)

        dispute = submit_dispute(
            self.db,
            self.buyer,
            schemas.DisputeCreate(
                order_id=order.id,
                reason=models.DisputeReason.quality_issue,
                description="Tomatoes bruised during transit.",
            ),
        )
        self.assertEqual(dispute.seller_id, self.farmer.id)

        # Seller responds
        updated_disp = submit_seller_response(
            self.db, dispute.id, self.farmer_user, "Packed fresh Grade A tomatoes in ventilated crates."
        )
        self.assertIn("ventilated crates", updated_disp.seller_response)

        # Open dispute blocks automatic release even after 24h
        payment = self.db.query(models.Payment).filter(models.Payment.id == init_resp.payment_id).first()
        payment.buyer_confirmation_deadline = datetime.now(timezone.utc) - timedelta(hours=2)
        self.db.commit()
        res_blocked = process_eligible_escrow_releases(session_factory=self.TestSession)
        self.assertEqual(res_blocked["released"], 0)

        # Admin resolves with REFUND
        resolve_dispute(
            self.db,
            dispute.id,
            self.admin_user,
            schemas.DisputeResolution(decision="REFUND", notes="Approved refund after photo review."),
        )
        # Duplicate resolution rejected
        with self.assertRaises(HTTPException) as ctx:
            resolve_dispute(
                self.db,
                dispute.id,
                self.admin_user,
                schemas.DisputeResolution(decision="RELEASE", notes="Attempt duplicate resolve"),
            )
        self.assertEqual(ctx.exception.status_code, 400)

    # ---------- 5. Mandi vs FarmCart Comparison & Provenance ----------

    @patch("app.services.mandi_data_service.fetch_ogd_records")
    def test_mandi_comparison_and_seed_provenance_accuracy(self, mock_fetch):
        mock_fetch.side_effect = OGDTimeoutError("Upstream offline")
        today_str = datetime.now(timezone.utc).date().strftime("%Y-%m-%d")

        # Seed Mandi record (2500 INR/quintal = 25 INR/kg)
        self.db.add(
            models.MandiPriceRecord(
                state="Delhi",
                district="North",
                market="Azadpur",
                commodity="Tomato",
                variety="Hybrid",
                arrival_date=today_str,
                min_price=2200.0,
                max_price=2800.0,
                modal_price=2500.0,
                arrivals_ton=200.0,
                source="seed",
            )
        )
        # FarmCart Tomato listing at 30 INR/kg in Delhi
        create_produce(
            self.db,
            self.farmer,
            schemas.ProduceCreate(
                product_name="Fresh Farm Tomatoes",
                quantity_available=100.0,
                quality_grade="A",
                price_per_unit=30.0,
                expected_shelf_life_days=6,
                pickup_location="Delhi Rural",
            ),
        )
        self.db.commit()

        # Even after failed OGD fetch, provenance MUST report 'seed', NOT 'ogd_api'
        summary = get_mandi_summary_analytics(self.db, state="Delhi", district="North", market="Azadpur", commodity="Tomato")
        self.assertEqual(summary["data_source"], "seed")
        self.assertTrue(summary["is_stale"])

        cmp_res = compare_mandi_and_farmcart_prices(
            self.db, commodity="Tomato", state="Delhi", district="North", market="Azadpur"
        )
        self.assertTrue(cmp_res["mandi_available"])
        self.assertEqual(cmp_res["mandi_modal_price_kg"], 25.0)
        self.assertEqual(cmp_res["farmcart_avg_price_kg"], 30.0)
        self.assertEqual(cmp_res["price_difference_kg"], 5.0)
        self.assertEqual(cmp_res["price_difference_pct"], 20.0)
        self.assertEqual(cmp_res["mandi_source"], "seed")
        self.assertEqual(cmp_res["farmcart_source"], "farmcart_listings")

    # ---------- 6. End-to-End HTTP API Integration Test ----------

    def test_end_to_end_http_api_workflow(self):
        # Register a new buyer and login as farmer/admin via API
        reg_resp = self.client.post(
            "/auth/register",
            json={
                "name": "API Buyer",
                "email": "apibuyer@test.com",
                "password": "Password123!",
                "role": "buyer",
                "buyer_type": "individual",
                "pincode": "110001",
                "default_location": "CP, Delhi",
            },
        )
        self.assertEqual(reg_resp.status_code, 201, reg_resp.text)
        buyer_token = reg_resp.json()["access_token"]

        # Login farmer
        farmer_login = self.client.post(
            "/auth/login",
            data={"username": "ravi@farm.test", "password": "Pass123!"},
        )
        self.assertEqual(farmer_login.status_code, 200)
        farmer_token = farmer_login.json()["access_token"]

        # Login logistics & admin
        log_token = self.client.post("/auth/login", data={"username": "fleet@ops.test", "password": "Pass123!"}).json()["access_token"]
        admin_token = self.client.post("/auth/login", data={"username": "admin@ops.test", "password": "Pass123!"}).json()["access_token"]

        # Unauthorized produce creation as buyer -> 403
        bad_prod = self.client.post(
            "/produce",
            headers={"Authorization": f"Bearer {buyer_token}"},
            json={
                "product_name": "Tomatoes",
                "quantity_available": 10,
                "quality_grade": "A",
                "price_per_unit": 30,
                "pickup_location": "Delhi",
            },
        )
        self.assertEqual(bad_prod.status_code, 403)

        # Farmer creates graded produce with shelf life
        prod_resp = self.client.post(
            "/produce",
            headers={"Authorization": f"Bearer {farmer_token}"},
            json={
                "product_name": "Desi Tomatoes",
                "quantity_available": 40,
                "unit": "kg",
                "quality_grade": "Grade A",
                "price_per_unit": 35,
                "expected_shelf_life_days": 5,
                "pickup_location": "Delhi Rural",
            },
        )
        self.assertEqual(prod_resp.status_code, 201, prod_resp.text)
        produce_id = prod_resp.json()["id"]

        # Buyer checks serviceability & places order
        svc = self.client.get("/logistics/serviceability?pincode=110001&delivery_mode=home_delivery")
        self.assertEqual(svc.status_code, 200)
        self.assertTrue(svc.json()["serviceable"])

        slot = (datetime.now(timezone.utc) + timedelta(days=1)).strftime("%Y-%m-%d") + "|morning"
        ord_resp = self.client.post(
            "/orders",
            headers={"Authorization": f"Bearer {buyer_token}"},
            json={
                "order_type": "individual",
                "delivery_mode": "home_delivery",
                "delivery_location": "Block A, CP, Delhi",
                "pincode": "110001",
                "delivery_slot": slot,
                "idempotency_key": "api-idem-1",
                "items": [{"produce_id": produce_id, "quantity": 10}],
            },
        )
        self.assertEqual(ord_resp.status_code, 201, ord_resp.text)
        order_id = ord_resp.json()["id"]

        # Buyer initiates & verifies payment
        init_r = self.client.post(
            f"/payments/orders/{order_id}/initiate",
            headers={"Authorization": f"Bearer {buyer_token}"},
            json={"provider": "mock"},
        )
        self.assertEqual(init_r.status_code, 200, init_r.text)
        pay_data = init_r.json()
        ver_r = self.client.post(
            f"/payments/{pay_data['payment_id']}/verify",
            headers={"Authorization": f"Bearer {buyer_token}"},
            json={
                "gateway_order_id": pay_data["gateway_order_id"],
                "gateway_payment_id": "pay_api_123",
                "gateway_signature": "valid_mock_signature",
            },
        )
        self.assertEqual(ver_r.status_code, 200, ver_r.text)
        self.assertEqual(ver_r.json()["status"], "paid")

        # Farmer marks processing, logistics marks shipped
        p_r = self.client.patch(
            f"/orders/{order_id}/status",
            headers={"Authorization": f"Bearer {farmer_token}"},
            json={"status": "processing", "reason": "Packed"},
        )
        self.assertEqual(p_r.status_code, 200, p_r.text)

        s_r = self.client.patch(
            f"/orders/{order_id}/status",
            headers={"Authorization": f"Bearer {log_token}"},
            json={"status": "shipped", "reason": "Dispatched"},
        )
        self.assertEqual(s_r.status_code, 200, s_r.text)

        # Buyer retrieves delivery & confirms receipt
        del_r = self.client.get(f"/orders/{order_id}/delivery", headers={"Authorization": f"Bearer {buyer_token}"})
        self.assertEqual(del_r.status_code, 200)
        delivery_id = del_r.json()["id"]

        conf_r = self.client.post(
            f"/logistics/deliveries/{delivery_id}/confirm-receipt",
            headers={"Authorization": f"Bearer {buyer_token}"},
            json={"notes": "Received fresh!"},
        )
        self.assertEqual(conf_r.status_code, 200, conf_r.text)

        # Admin checks ledger & comparison endpoint
        led_r = self.client.get("/payments/ledger", headers={"Authorization": f"Bearer {admin_token}"})
        self.assertEqual(led_r.status_code, 200)
        self.assertGreaterEqual(len(led_r.json()), 3)

        cmp_r = self.client.get("/analytics/comparison?commodity=Tomato")
        self.assertEqual(cmp_r.status_code, 200)
        self.assertEqual(cmp_r.json()["canonical_commodity"], "Tomato")

        health_r = self.client.get("/health")
        self.assertEqual(health_r.status_code, 200)
        self.assertEqual(health_r.json()["status"], "ok")
        self.assertEqual(health_r.json()["database"], "connected")


if __name__ == "__main__":
    unittest.main()
