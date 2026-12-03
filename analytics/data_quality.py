"""
Agricultural Mandi Data Quality & Hygiene Engine
Audits agricultural pricing feeds for date validity, nomenclature standardization,
outlier detection via Interquartile Range (IQR), and duplicate entry detection.
"""

from typing import List, Dict, Any, Tuple
from datetime import datetime
import re

import sys
import os

# If running within backend context or standalone
backend_services = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "backend", "app", "services")
if os.path.exists(backend_services) and backend_services not in sys.path:
    sys.path.insert(0, backend_services)

try:
    from app.services.mandi_normalizer import (
        CANONICAL_COMMODITIES,
        COMMODITY_ALIASES,
        normalize_commodity,
        parse_arrival_date,
        validate_mandi_record,
    )
except ImportError:
    # Standalone fallback definitions
    CANONICAL_COMMODITIES = {"Tomato", "Onion", "Potato", "Wheat", "Rice"}
    COMMODITY_ALIASES = {
        "tomato": "Tomato", "tamatar": "Tomato", "tomatoes": "Tomato",
        "onion": "Onion", "pyaz": "Onion", "kanda": "Onion", "onions": "Onion",
        "potato": "Potato", "aloo": "Potato", "batata": "Potato", "potatoes": "Potato",
        "wheat": "Wheat", "gehun": "Wheat", "gehu": "Wheat",
        "rice": "Rice", "chawal": "Rice", "dhan": "Rice", "paddy": "Rice",
    }
    def normalize_commodity(name):
        if not name: return None
        return COMMODITY_ALIASES.get(str(name).strip().lower())
    def parse_arrival_date(d):
        for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y"):
            try: return datetime.strptime(str(d).strip(), fmt).strftime("%Y-%m-%d")
            except: pass
        return None
    def validate_mandi_record(raw):
        comm = normalize_commodity(raw.get("commodity"))
        if not comm: return None, "Unsupported commodity"
        d = parse_arrival_date(raw.get("arrival_date") or raw.get("date"))
        if not d: return None, "Invalid date"
        try:
            min_p, max_p, mod_p = float(raw["min_price"]), float(raw["max_price"]), float(raw["modal_price"])
            if min_p <= 0 or max_p <= 0 or mod_p <= 0 or not (min_p <= mod_p <= max_p):
                return None, "Invalid price bounds"
            return {"commodity": comm, "arrival_date": d, "min_price": min_p, "max_price": max_p, "modal_price": mod_p}, None
        except Exception as e:
            return None, str(e)


def audit_mandi_dataset(records: List[Dict[str, Any]]) -> Dict[str, Any]:
    """
    Perform complete data quality audit on a list of mandi records.
    Returns audit statistics, anomalous records, and clean dataset.
    """
    total_records = len(records)
    valid_records = []
    issues = {
        "invalid_date": [],
        "unrecognized_commodity": [],
        "invalid_price_bounds": [],
        "outliers": [],
        "duplicates": [],
    }

    seen_keys = set()

    for idx, r in enumerate(records):
        norm_rec, error_reason = validate_mandi_record(r)
        if error_reason:
            if "date" in error_reason.lower():
                issues["invalid_date"].append({"index": idx, "record": r, "reason": error_reason})
            elif "commodity" in error_reason.lower():
                issues["unrecognized_commodity"].append({"index": idx, "record": r, "reason": error_reason})
            elif "price" in error_reason.lower() or "spread" in error_reason.lower():
                issues["invalid_price_bounds"].append({"index": idx, "record": r, "reason": error_reason})
            else:
                issues["invalid_price_bounds"].append({"index": idx, "record": r, "reason": error_reason})
            continue

        # Duplicate check on (state, district, market, commodity, arrival_date)
        dedup_key = (
            str(norm_rec.get("state", "")).strip().lower(),
            str(norm_rec.get("district", "")).strip().lower(),
            str(norm_rec.get("market", "")).strip().lower(),
            str(norm_rec.get("commodity", "")).strip().lower(),
            str(norm_rec.get("arrival_date", "")).strip(),
        )
        if dedup_key in seen_keys:
            issues["duplicates"].append({"index": idx, "record": r, "reason": "Duplicate observation key"})
            continue

        seen_keys.add(dedup_key)
        valid_records.append(norm_rec)

    # Outlier Detection via IQR on modal_price per commodity
    commodities = set(r.get("commodity", "") for r in valid_records if "commodity" in r)
    for comm in commodities:
        comm_records = [r for r in valid_records if r.get("commodity") == comm]
        prices = sorted(r["modal_price"] for r in comm_records)
        n = len(prices)
        if n >= 4:
            q1 = prices[n // 4]
            q3 = prices[(3 * n) // 4]
            iqr = q3 - q1
            lower_bound = max(0.0, q1 - 1.5 * iqr)
            upper_bound = q3 + 1.5 * iqr

            for r in comm_records:
                if r["modal_price"] < lower_bound or r["modal_price"] > upper_bound:
                    issues["outliers"].append({
                        "commodity": comm,
                        "price": r["modal_price"],
                        "bounds": (round(lower_bound, 2), round(upper_bound, 2)),
                        "market": r.get("market"),
                    })

    clean_count = len(valid_records)
    error_count = (
        len(issues["invalid_date"])
        + len(issues["unrecognized_commodity"])
        + len(issues["invalid_price_bounds"])
        + len(issues["duplicates"])
    )
    quality_score = round((clean_count / total_records) * 100, 2) if total_records > 0 else 0.0

    return {
        "total_records": total_records,
        "clean_records": clean_count,
        "total_errors": error_count,
        "quality_score_pct": quality_score,
        "issues": issues,
        "clean_dataset": valid_records,
    }

