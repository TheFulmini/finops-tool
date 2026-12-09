# core/billing.py
# ============================================================
# Cost of record: billed cost first, list-price estimate second
# ============================================================
# The pricer fills the list-price estimate columns
# (unit_price_usd, estimated_cost_usd: list price x 730 h etc.).
# This module adds the number people should actually use:
#
#   cost            billed cost if the provider has it, otherwise
#                   the list-price estimate, otherwise blank
#   currency        billing currency (e.g. EUR) or USD for estimates
#   cost_basis      amortized | actual | list_estimate | none
#   cost_note       why the row fell back to an estimate, if it did
#   billing_period  the date range billed costs cover
#
# Billed rows whose resource is not in the inventory (disks,
# public IPs, bandwidth, types not in resources.yaml, deleted
# resources) are appended as rows of their own, so the total
# matches what was billed rather than only what was scanned.
#
# Provider-agnostic: talks only to BaseProvider.get_billed_costs().
# ============================================================

import calendar
from datetime import date, timedelta
from typing import Any, Dict, Iterable, List, Optional, Tuple

from core.console import header, info, success, warn
from core.exporter import COSTED_STATUSES, NDF
from providers.base import BaseProvider, BillingUnavailable

PERIODS = ("last-month", "month-to-date")
METRICS = ("amortized", "actual")

BASIS_ESTIMATE = "list_estimate"
BASIS_NONE     = "none"

COST_OF_RECORD_FIELDS = ("cost", "currency", "cost_basis", "cost_note",
                         "billing_period")


# ── Periods ────────────────────────────────────────────────

def billing_period(kind: str, today: Optional[date] = None) -> Tuple[date, date]:
    """
    Inclusive (start, end) dates.

    last-month     the previous full calendar month: complete data that
                   is comparable to the monthly list-price estimate
    month-to-date  the 1st of this month to today: fresher, but partial,
                   so it is NOT comparable to a full-month estimate
    """
    today = today or date.today()
    if kind == "last-month":
        end   = today.replace(day=1) - timedelta(days=1)
        start = end.replace(day=1)
        return start, end
    if kind == "month-to-date":
        return today.replace(day=1), today
    raise ValueError(f"period must be one of {PERIODS}")


def _period_label(start: date, end: date) -> str:
    return f"{start.isoformat()}..{end.isoformat()}"


def _is_full_month(start: date, end: date) -> bool:
    return (start.day == 1 and start.year == end.year and start.month == end.month
            and end.day == calendar.monthrange(end.year, end.month)[1])


# ── Estimate fallback ──────────────────────────────────────

def estimate_fallback(row: Dict[str, Any], note: str = "") -> Dict[str, Any]:
    """
    Cost-of-record fields taken from the row's list-price estimate.
    Blank (not 0) when the estimate itself is unknown.
    """
    status   = row.get("price_status")
    estimate = _number(row.get("estimated_cost_usd"))
    legacy   = status in (None, "", NDF)          # CSVs from before price_status
    if estimate is not None and (status in COSTED_STATUSES or legacy):
        return {"cost": estimate, "currency": "USD", "cost_basis": BASIS_ESTIMATE,
                "cost_note": note, "billing_period": ""}
    reason = row.get("price_note") or status or "no estimate"
    return {"cost": None, "currency": "", "cost_basis": BASIS_NONE,
            "cost_note": "; ".join(x for x in (note, f"estimate unavailable: {reason}") if x),
            "billing_period": ""}


def ensure_cost_of_record(rows: Iterable[Dict[str, Any]], note: str = "") -> None:
    """Fill cost-of-record fields from the estimate where they are missing."""
    for row in rows:
        if row.get("cost_basis") in (None, "", NDF):
            row.update(estimate_fallback(row, note))


# ── Billed costs ───────────────────────────────────────────

def apply_billed_costs(
    resources: List[Dict[str, Any]],
    provider: BaseProvider,
    start: date,
    end: date,
    metric: str = "amortized",
    add_unmatched: bool = True,
    subscriptions: Optional[List[Dict[str, str]]] = None,
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """
    Add cost-of-record fields to every row, using billed cost where the
    provider has it and the list-price estimate otherwise.

    Args:
        resources:     Rows from the pricer (estimate columns filled).
        provider:      Any BaseProvider.
        start, end:    Inclusive billing period.
        metric:        "amortized" or "actual".
        add_unmatched: Append billed resources that are not in `resources`.
        subscriptions: Every subscription in scope, as [{"id", "name"}].
                       Those with no scanned resource are queried too, so
                       spend that sits entirely in unscanned types (disks,
                       IPs, ...) still reaches the totals. Without it, only
                       subscriptions that appear in `resources` are read.

    Returns:
        (new row list, stats) where stats has per-basis counts,
        "unavailable" {subscription_id: (kind, message)} and
        "transient_failures" (count of subscriptions that may succeed
        on a re-run).
    """
    if metric not in METRICS:
        raise ValueError(f"metric must be one of {METRICS}")

    label  = _period_label(start, end)
    rows   = [dict(r) for r in resources]
    by_sub = _group_by_subscription(rows)
    sub_names: Dict[str, str] = {}
    for sub in subscriptions or []:
        sid = str(sub.get("id") or "").strip()
        if not sid:
            continue
        sub_names[sid.lower()] = str(sub.get("name") or sid)
        # Empty group: nothing to match, but billed items are still added
        by_sub.setdefault(sid.lower(), [])
    stats: Dict[str, Any] = {"unavailable": {}, "transient_failures": 0,
                             "unmatched_rows": 0}

    header(f"[BILLING] Reading billed ({metric}) costs for {label}...")
    if not _is_full_month(start, end):
        warn("[BILLING] Partial month: billed costs cover fewer days than the "
             "monthly list-price estimates they replace.")

    extra_rows: List[Dict[str, Any]] = []

    for sub_key, sub_rows in by_sub.items():
        sub_id = (str(sub_rows[0].get("subscription_id") or "").strip()
                  if sub_rows else _original_case(subscriptions, sub_key))
        if sub_key in ("", NDF.lower()):
            ensure_cost_of_record(sub_rows, "no subscription ID, billed cost not looked up")
            continue
        try:
            result = provider.get_billed_costs(sub_id, start, end, metric)
        except BillingUnavailable as e:
            stats["unavailable"][sub_id] = (e.kind, e.message)
            if e.kind == "transient":
                stats["transient_failures"] += 1
            warn(f"  [WARN] {sub_id}: billed costs unavailable ({e.kind}): {e.message}")
            ensure_cost_of_record(sub_rows, f"billed cost unavailable ({e.kind}): {e.message}")
            continue

        billed = _sum_by_resource(result.get("rows") or [])
        matched = set()
        for row in sub_rows:
            key = _norm_id(row.get("resource_id"))
            if key and key in billed:
                entry = billed[key]
                matched.add(key)
                row.update({"cost": round(entry["cost"], 6), "currency": entry["currency"],
                            "cost_basis": metric, "cost_note": "",
                            "billing_period": label})
            else:
                note = ("no billed charges for this resource in the period"
                        if key else "no resource ID, cannot match billed cost")
                row.update(estimate_fallback(row, note))

        if add_unmatched:
            sub_name = next((r.get("subscription_name") for r in sub_rows
                             if r.get("subscription_name") not in (None, "", NDF)),
                            sub_names.get(sub_key, sub_id))
            for key, entry in billed.items():
                if key in matched:
                    continue
                extra_rows.append(_billed_only_row(sub_id, sub_name, entry, metric, label))

        success(f"  {sub_id}: {len(matched)} of {len(sub_rows)} resource(s) matched "
                f"billed cost; {len(billed) - len(matched)} other billed item(s)")

    stats["unmatched_rows"] = len(extra_rows)
    rows.extend(extra_rows)

    counts: Dict[str, int] = {}
    for r in rows:
        counts[r["cost_basis"]] = counts.get(r["cost_basis"], 0) + 1
    stats["by_basis"] = counts
    info("[BILLING] Cost basis: " + ", ".join(f"{k}={v}" for k, v in sorted(counts.items())))
    if stats["unavailable"]:
        warn(f"[BILLING] {len(stats['unavailable'])} subscription(s) fell back to "
             f"list-price estimates.")
    return rows, stats


# ── Internals ──────────────────────────────────────────────

def _number(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return None if f != f else f          # NaN -> None


def _norm_id(resource_id: Any) -> str:
    if not isinstance(resource_id, str) or resource_id in ("", NDF):
        return ""
    return resource_id.strip().rstrip("/").lower()


def _original_case(subscriptions: Optional[List[Dict[str, str]]], key: str) -> str:
    for sub in subscriptions or []:
        sid = str(sub.get("id") or "").strip()
        if sid.lower() == key:
            return sid
    return key


def _group_by_subscription(rows: List[Dict[str, Any]]) -> Dict[str, List[Dict[str, Any]]]:
    groups: Dict[str, List[Dict[str, Any]]] = {}
    for r in rows:
        sub = str(r.get("subscription_id") or "").strip().lower()
        groups.setdefault(sub, []).append(r)
    return groups


def _sum_by_resource(billed_rows: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """
    One entry per resource ID. Rows split by location are summed. Charges
    with no resource ID (some purchases and fees) are kept under "".
    """
    out: Dict[str, Dict[str, Any]] = {}
    for b in billed_rows:
        key = _norm_id(b.get("resource_id"))
        cur = b.get("currency") or ""
        if key in out:
            e = out[key]
            e["cost"] += float(b.get("cost") or 0)
            if cur and e["currency"] and cur != e["currency"]:
                e["currency"] = "MIXED"
            e["currency"] = e["currency"] or cur
            e["location"] = e["location"] or b.get("location") or ""
        else:
            out[key] = {"resource_id": b.get("resource_id") or "",
                        "cost": float(b.get("cost") or 0), "currency": cur,
                        "location": b.get("location") or ""}
    return out


def _parse_id(resource_id: str) -> Tuple[str, str, str]:
    """(resource_group, resource_type, resource_name) from an ARM ID."""
    parts = [p for p in resource_id.split("/") if p]
    lower = [p.lower() for p in parts]
    rg = parts[lower.index("resourcegroups") + 1] if "resourcegroups" in lower[:-1] else ""
    if "providers" not in lower[:-1]:
        return rg, "", parts[-1] if parts else ""
    p = len(lower) - 1 - lower[::-1].index("providers")   # last provider segment
    tail = parts[p + 1:]
    if len(tail) < 3:
        return rg, "/".join(tail), tail[-1] if tail else ""
    namespace, rest = tail[0], tail[1:]
    types = rest[0::2]
    names = rest[1::2]
    return rg, "/".join([namespace] + types), "/".join(names)


def _billed_only_row(sub_id: str, sub_name: str, entry: Dict[str, Any],
                     metric: str, label: str) -> Dict[str, Any]:
    rid = entry["resource_id"]
    if rid:
        rg, rtype, name = _parse_id(rid)
        note = "billed resource not in the scanned inventory"
    else:
        rg, rtype, name = "", "", "(charges without a resource ID)"
        note = "billed charges not tied to a resource"
    return {
        "subscription_id":   sub_id,
        "subscription_name": sub_name,
        "resource_group":    rg or NDF,
        "resource_name":     name or NDF,
        "resource_type":     rtype or NDF,
        "location":          entry.get("location") or NDF,
        "sku":               NDF,
        "size":              NDF,
        "unit":              NDF,
        "quantity":          None,
        "unit_price_usd":    None,
        "estimated_cost_usd": None,
        "price_status":      "not_estimated",
        "price_note":        "outside the configured resource types; no list-price estimate",
        "resource_id":       rid or NDF,
        "tags":              "",
        "cost":              round(entry["cost"], 6),
        "currency":          entry["currency"],
        "cost_basis":        metric,
        "cost_note":         note,
        "billing_period":    label,
    }
