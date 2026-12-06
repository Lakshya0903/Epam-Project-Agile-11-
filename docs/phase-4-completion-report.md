# FARMCART — PHASE 4 TECHNICAL COMPLETION REPORT

**Project:** Team Agile 11 — FarmCart: Direct Farm-to-Consumer Marketplace  
**Completion Date:** November 28, 2026  
**Primary Deployment Database:** PostgreSQL 16 (`postgresql+psycopg2`) with optional SQLite local dev fallback  

---

## 1. Completion Summary Matrix

| Review requirement | Previous state | Changes made | Verification evidence | Final status |
|---|---|---|---|---|
| **PostgreSQL and concurrency** | Audit found `main.py` missing `settings` import (`NameError`), broken baseline Alembic migration schema mismatch, `alembic.ini` overriding env `DATABASE_URL`, no row locking or atomic SQL stock updates, no idempotency key on orders, and 0 PostgreSQL tests. | Fixed `main.py`, `database.py` (PostgreSQL pooling, `PRAGMA` guarded strictly to SQLite DBAPI, `apply_row_lock` `SELECT ... FOR UPDATE`), `alembic/env.py`, `22f82a866cc9`, added `f7b9c2d4e8a1` migration + DB `CheckConstraint`/`UniqueConstraint`s, atomic conditional SQL inventory updates in `order_engine.py`, row-locked batching & payment/dispute operations, and `docker-compose.yml`. | `alembic upgrade head` on fresh PostgreSQL 16.16 (`0` missing tables/cols); `tests/test_postgres_concurrency_phase4.py`: 7/7 passed against live PostgreSQL 16 (`farmcart_test`) covering concurrent oversell prevention, last-unit race, rollback, idempotency, cancel, and ledger idempotency. | **Demonstrated** |
| **Quality and escrow** | Audit found `Produce` lacked `harvest_date`, `expected_shelf_life_days`, `expiry_date`, `requires_cold_chain`, `image_url`, and strict `A/B/C` validation; `verify_payment` crashed with `OrderStatusHistory(actor_type=...)` `TypeError`; `transition_order_status` had `new_status` vs `new_st` bug; no background auto-release processor; no duplicate resolution guard or seller dispute response. | Added Grade `A/B/C` normalization + DB check constraint, harvest/shelf-life/expiry validation & `PATCH /produce/{id}`, fixed `verify_payment` and `transition_order_status`, added idempotent ledger keys, duplicate-resolution guard, `seller_response` + `POST /disputes/{id}/seller-response`, `GET /payments/ledger`, `POST /payments/process-releases`, and restart-resilient FastAPI `lifespan` background escrow release worker. | `tests/test_phase4_features.py` + Phase 2 escrow/dispute suites + live HTTP API flow verified against PostgreSQL 16 (92/92 tests passing). | **Demonstrated** |
| **Mandi intelligence** | Audit found `mandi_data_service.py` could label `seed` records as `ogd_api` after a failed first fetch; `analytics.html` only had a static fee-structure table instead of live Mandi-vs-FarmCart price comparison. | Fixed `data_source` provenance derivation from actual returned records; added `compare_mandi_and_farmcart_prices` & `GET /analytics/comparison` with unit normalization, geographic/temporal context, limitation notes, and source distinction; integrated live comparison UI into `analytics.html` and `analytics.js`. | `tests/test_mandi_phase3.py` + `test_mandi_comparison_and_seed_provenance_accuracy` passed; live network probe to `api.data.gov.in/resource/9ef84268-d588-465a-a308-a864a43d0070` reached OGD and returned `HTTP 400: Authorization field missing` (`OGD_API_KEY` empty in `.env`, so authenticated live OGD sync remains externally gated on key provisioning). | **Tested** (Mocked OGD + Live Reachability Verified; Live Auth Pending Key) |
| **Logistics and perishability** | Audit found `logistics_engine.py` `_find_best_partner` dangerously fell back to non-cold-chain/undersized vehicles when no match existed; `batch_engine.py` ignored `harvest_date`, shelf-life priority, expiry suitability, and drop-point `capacity_orders`; `frontend/js/dashboard.js` had 12 endpoint/field mismatches. | Removed unsafe cold-chain/capacity fallback (now rejects with HTTP 400 when mandatory cold chain lacks compatible fleet); added perishability expiry checks, `requires_cold_chain` batch isolation, `dispatch_priority` based on shortest remaining shelf life, shared drop-point capacity enforcement, `POST /logistics/batches/evaluate-cutoffs`, and fixed all frontend/backend contracts in `dashboard.html`/`dashboard.js`. | `tests/test_phase4_features.py` (`test_expired_produce_rejected_and_shelf_life_priority_dispatch`, `test_cold_chain_blocks_incompatible_vehicle_and_allows_compatible`, `test_shared_drop_point_capacity_validation`) + `tests/test_batches_phase2.py` + `tests/test_logistics.py` + live app verification. | **Demonstrated** |

---

## 2. Database & Concurrency Architecture (PostgreSQL vs. SQLite)

- **PostgreSQL 16 (Primary Deployment):**
  - Configured via `DATABASE_URL=postgresql+psycopg2://...` with SQLAlchemy `pool_pre_ping=True`, `pool_size=10`, `max_overflow=20`, and `TIMESTAMPTZ` (`DateTime(timezone=True)`).
  - Concurrency protection combines `SELECT ... FOR UPDATE` (`apply_row_lock`) in deterministic sorted `produce_id` order with **atomic conditional SQL updates** (`UPDATE produce SET quantity_available = quantity_available - :qty WHERE id = :id AND quantity_available >= :qty`) and DB `CheckConstraint`s (`quantity_available >= 0`, `price_per_unit > 0`, `quality_grade IN ('A', 'B', 'C')`).
  - `Order` enforces `UniqueConstraint("buyer_id", "idempotency_key")` and `PaymentLedgerEntry` enforces unique `idempotency_key` to prevent duplicate order creations or duplicate financial ledger rows under concurrent retries.
- **SQLite (Optional Local Development):**
  - Retains `check_same_thread=False` and enables `PRAGMA foreign_keys=ON` strictly on `sqlite3` DBAPI connections.
  - Because SQLite does not support `SELECT ... FOR UPDATE` row-level locking, `apply_row_lock` treats it as a no-op on SQLite while preserving atomic SQL conditional updates. Concurrency claims are verified specifically against PostgreSQL 16 in `tests/test_postgres_concurrency_phase4.py`.

---

## 3. Escrow, Quality Grading, Logistics & Mandi Workflows

1. **Produce Grading & Perishability (`produce_engine.py`, `models.py`):**
   - Grades normalized to `A`, `B`, `C`; validates `harvest_date` (<= 1 day ahead), `expected_shelf_life_days > 0`, computes `expiry_date`, supports `requires_cold_chain` and optional `image_url`, and exposes `PATCH /produce/{produce_id}`.
2. **Escrow & Automatic 24-Hour Release (`payment_engine.py`, `dispute_engine.py`, `main.py`):**
   - Lifecycle: `ORDER PLACED -> PAYMENT HELD (paid) -> ORDER DELIVERED (delivered_at recorded) -> 24H DISPUTE WINDOW (awaiting_buyer_confirmation) -> PAYMENT RELEASED (settled)`.
   - FastAPI `lifespan` launches a periodic background task calling `process_eligible_escrow_releases()`, which queries persisted PostgreSQL records (`status`, `is_on_hold`, `buyer_confirmation_deadline`), respects active `OPEN`/`UNDER_REVIEW` disputes, settles idempotently, and records `auto_release_attempts` / `last_release_error` for retry after transient failures.
3. **Logistics, Batching & Cold Chain (`batch_engine.py`, `logistics_engine.py`):**
   - Orders with expired produce or produce expiring prior to the requested delivery slot are rejected before inventory/batch allocation.
   - Batches isolate `home_delivery` vs `shared_drop_point` and `requires_cold_chain`, enforce weight/order/drop-point capacities, and prioritize dispatch by shortest remaining shelf life (`dispatch_priority`).
4. **Mandi Intelligence (`ogd_client.py`, `mandi_data_service.py`, `analytics.py`):**
   - `GET /analytics/comparison` normalizes FarmCart units (`kg`, `quintal`, `ton`) to `INR/kg`, compares against relevant 90-day mandi modal observations, and labels provenance explicitly (`ogd_api`, `csv_import`, `seed`, `farmcart_listings`).

---

## 4. Test Execution & Live Verification Results

- **Full Automated Suite (`.\.venv\Scripts\python.exe -m pytest tests -v`):**
  - **102 collected, 102 passed, 0 failed, 0 skipped** in 83.63s.
  - Includes **15/15 real PostgreSQL 16 tests** (`tests/test_postgres_concurrency_phase4.py` against `farmcart_test`) covering all 9 explicit concurrency scenarios, multi-worker `SKIP LOCKED` escrow claiming, stale lease crash recovery, exponential backoff retry, and multi-wave repeatability, plus **8/8 Phase 4 feature + FastAPI `TestClient` tests** (`tests/test_phase4_features.py`), and all **79 preserved Phase 1–3 + OGD error-handling tests**.
- **PostgreSQL 16 Deployment Verification:**
  - `alembic upgrade head` succeeded on PostgreSQL 16 (`farmcart` and `farmcart_test`) at head `a3d9e1f4c2b8`.
  - `python seed.py` populated PostgreSQL `farmcart` cleanly.
  - `render.yaml`, `backend/Dockerfile`, and `docker-compose.yml` configured with `$PORT` binding, `alembic upgrade head` boot step, `/health` DB readiness probe, and `window.location.origin` frontend API resolution.
