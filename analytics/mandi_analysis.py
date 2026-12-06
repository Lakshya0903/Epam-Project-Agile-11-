"""
Mandi Price Market Analysis & Spread Computation Module
Analyzes wholesale agricultural prices, computes modal price trends,
percentile intervals, and comparative farmer realization margins.
"""

from typing import List, Dict, Any, Optional, Tuple
import math


def calculate_mandi_metrics(records: List[Dict[str, Any]], commodity: str) -> Dict[str, Any]:
    """Calculate price spread, moving averages, and descriptive trends for a commodity."""
    filtered = [r for r in records if r.get("commodity", "").lower() == commodity.lower()]
    if not filtered:
        return {"error": f"No records found for commodity: {commodity}"}

    filtered.sort(key=lambda x: str(x.get("arrival_date") or x.get("date")))
    modal_prices = [float(r["modal_price"]) for r in filtered]
    n = len(modal_prices)

    avg_modal = sum(modal_prices) / n
    min_observed = min(float(r["min_price"]) for r in filtered)
    max_observed = max(float(r["max_price"]) for r in filtered)
    spread = max_observed - min_observed
    spread_pct = (spread / avg_modal) * 100 if avg_modal > 0 else 0.0

    # Trend movement: % change between earliest and latest modal price
    earliest_p = modal_prices[0]
    latest_p = modal_prices[-1]
    pct_change = round(((latest_p - earliest_p) / earliest_p) * 100.0, 2) if earliest_p > 0 else 0.0

    if pct_change > 1.0:
        trend_direction = "upward"
    elif pct_change < -1.0:
        trend_direction = "downward"
    else:
        trend_direction = "stable"

    # 7-day moving average (latest available observations)
    window = modal_prices[-7:] if n >= 7 else modal_prices
    ma_7 = sum(window) / len(window)

    # Conversion to INR per kg (INR / Quintal divided by 100)
    modal_per_kg = round(latest_p / 100.0, 2)
    ma_7_per_kg = round(ma_7 / 100.0, 2)
    min_per_kg = round(min_observed / 100.0, 2)
    max_per_kg = round(max_observed / 100.0, 2)

    return {
        "commodity": commodity,
        "sample_size": n,
        "latest_date": str(filtered[-1].get("arrival_date") or filtered[-1].get("date")),
        "latest_market": filtered[-1].get("market") or filtered[-1].get("mandi"),
        "latest_modal_quintal": round(latest_p, 2),
        "latest_modal_kg": modal_per_kg,
        "ma_7_kg": ma_7_per_kg,
        "min_price_quintal": round(min_observed, 2),
        "max_price_quintal": round(max_observed, 2),
        "min_price_kg": min_per_kg,
        "max_price_kg": max_per_kg,
        "price_change_pct": pct_change,
        "trend_direction": trend_direction,
        "spread_percentage": round(spread_pct, 2),
    }


def calculate_percentiles_q1_q3(prices: List[float]) -> Tuple[float, float]:
    """Calculate 25th percentile (Q1) and 75th percentile (Q3) of a price array."""
    if not prices:
        return 0.0, 0.0
    sorted_p = sorted(prices)
    n = len(sorted_p)
    if n == 1:
        return sorted_p[0], sorted_p[0]

    def _percentile(p_list, p):
        k = (len(p_list) - 1) * p
        f = math.floor(k)
        c = math.ceil(k)
        if f == c:
            return p_list[int(k)]
        d0 = p_list[int(f)] * (c - k)
        d1 = p_list[int(c)] * (k - f)
        return d0 + d1

    q1 = _percentile(sorted_p, 0.25)
    q3 = _percentile(sorted_p, 0.75)
    return round(q1, 2), round(q3, 2)


def compare_farmer_realization(
    mandi_modal_per_kg: float,
    farmcart_price_per_kg: float,
    mandi_deductions_pct: float = 12.0,
    platform_fee_pct: float = 8.0,
) -> Dict[str, float]:
    """
    Compare net farmer realization between traditional Mandi sales and FarmCart.
    Traditional Mandi deductions typically include:
      - 5-6% Commission Agent (Arhtiya) Fee
      - 2% APMC market cess
      - 4% Handling, loading & yard spoilage
    FarmCart has 0% agent fee and transparent 8% flat platform fee with direct pickup.
    """
    mandi_net = mandi_modal_per_kg * (1.0 - mandi_deductions_pct / 100.0)
    farmcart_net = farmcart_price_per_kg * (1.0 - platform_fee_pct / 100.0)
    absolute_gain = farmcart_net - mandi_net
    percentage_gain = (absolute_gain / mandi_net * 100.0) if mandi_net > 0 else 0.0

    return {
        "mandi_gross_kg": round(mandi_modal_per_kg, 2),
        "mandi_net_realized_kg": round(mandi_net, 2),
        "farmcart_gross_kg": round(farmcart_price_per_kg, 2),
        "farmcart_net_realized_kg": round(farmcart_net, 2),
        "farmer_surplus_kg": round(absolute_gain, 2),
        "percentage_gain": round(percentage_gain, 2),
    }
