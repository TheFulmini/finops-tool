# core/pricer.py
# ============================================================
# Pricer — Enrich Resources with Pricing Data
# ============================================================
# Takes a list of resource dicts (from extractor.py or loaded
# from an existing CSV) and adds pricing columns to each row.
#
# For each resource it calls provider.get_price() and merges
# the returned pricing fields into the resource dict.
#
# This module is also provider-agnostic — pricing logic lives
# entirely inside the provider's pricing module.
# ============================================================

from typing import List, Dict, Any

from providers.base import BaseProvider
from core.console import header, success, warn, error, info, dim


# Statuses whose cost columns hold a real number. Anything else is
# "we don't know" and its cost cells stay blank (None), never 0.
COSTED_STATUSES = {"priced", "no_direct_cost"}

PRICE_FIELDS = ("unit", "quantity", "unit_price_usd", "estimated_cost_usd",
                "price_status", "price_note")


def _normalise(price_data: Dict[str, Any]) -> Dict[str, Any]:
    """
    Turn whatever the provider returned into the canonical price fields.

    Providers that predate price_status (or test doubles) return only the
    four numeric fields: a numeric estimated_cost_usd is treated as priced,
    a missing/None one as unpriced.
    """
    status = price_data.get("price_status")
    cost   = price_data.get("estimated_cost_usd")
    if not status:
        status = "priced" if isinstance(cost, (int, float)) else "no_price_found"

    out = {
        "unit":               price_data.get("unit") or "NDF",
        "quantity":           price_data.get("quantity"),
        "unit_price_usd":     price_data.get("unit_price_usd"),
        "estimated_cost_usd": cost,
        "price_status":       status,
        "price_note":         price_data.get("price_note") or "",
    }
    if status not in COSTED_STATUSES:
        out["quantity"] = out["unit_price_usd"] = out["estimated_cost_usd"] = None
    else:
        for k in ("quantity", "unit_price_usd", "estimated_cost_usd"):
            if out[k] is None:
                out[k] = 0
    return out


def enrich(
    resources: List[Dict[str, Any]],
    provider: BaseProvider,
) -> List[Dict[str, Any]]:
    """
    Add pricing columns to each resource dict.

    For each resource, calls provider.get_price() and creates a new enriched
    dict with pricing data. Returns a new list; does not modify input in-place.

    Unpriced rows (unsupported type, failed lookup, no matching price…) keep
    their cost fields as None so they are exported as blank cells and can't
    be mistaken for $0. price_status says which case applies.

    Args:
        resources: List of resource dicts from extractor or CSV import.
        provider:  An authenticated (or at least initialised) BaseProvider.
                   Note: Azure pricing does not require auth, but the
                   provider instance is still needed for dispatch.

    Returns:
        A new list of dicts, each containing original keys plus:
            unit               — e.g. "1 Hour", "1 GB/Month"
            quantity           — estimated units consumed per month
            unit_price_usd     — retail price per unit in USD
            estimated_cost_usd — unit_price * quantity
            price_status       — priced / no_direct_cost / unsupported_type /
                                 missing_input / no_price_found /
                                 lookup_failed / invalid_price / error
            price_note         — human-readable reason when not priced
    """
    total = len(resources)
    enriched_resources = []
    status_counts: Dict[str, int] = {}

    header(f"[PRICER] Enriching {total} resource(s) with pricing data...")

    for i, resource in enumerate(resources, start=1):
        rtype = resource.get("resource_type", "unknown")
        rname = resource.get("resource_name", "unknown")

        # Show progress every 10 items or on the last item
        if i % 10 == 0 or i == total:
            dim(f"  [{i}/{total}] {rname} ({rtype})")

        try:
            price = _normalise(provider.get_price(resource) or {})
        except Exception as e:
            # Never let a single pricing failure stop the whole run.
            warn(f"  [WARN] Pricing failed for {rname}: {e}")
            price = _normalise({"price_status": "error",
                                "price_note": f"{type(e).__name__}: {e}"})

        enriched = resource.copy()
        enriched.update(price)
        enriched_resources.append(enriched)
        status_counts[price["price_status"]] = status_counts.get(price["price_status"], 0) + 1

    costed   = sum(n for s, n in status_counts.items() if s in COSTED_STATUSES)
    unpriced = total - costed
    breakdown = ", ".join(f"{s}: {n}" for s, n in sorted(status_counts.items())
                          if s not in COSTED_STATUSES)
    msg = f"\n[PRICER] Done. Costed: {costed}  |  Unpriced: {unpriced}"
    if unpriced:
        warn(msg + f"  ({breakdown})\n")
    else:
        success(msg + "\n")
    return enriched_resources
