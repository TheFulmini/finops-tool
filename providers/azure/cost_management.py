# providers/azure/cost_management.py
# ============================================================
# Azure Cost Management: billed cost per resource
# ============================================================
# Reads what was actually billed (not list price) from the
# Cost Management Query API, one call per subscription,
# grouped by resource ID.
#
# API reference:
#   https://learn.microsoft.com/rest/api/cost-management/query/usage
# Rate limits (per tenant, about 1 QPU per month queried):
#   12 QPU / 10 s, 60 QPU / min, 600 QPU / hour
#   https://learn.microsoft.com/azure/cost-management-billing/costs/manage-automation
#
# Permissions: Cost Management Reader (or Reader) on the
# subscription. On EA the enterprise admin must enable
# "AO view charges"; on MCA the billing profile owner must
# enable "Azure charges". Classic CSP and sponsorship
# subscriptions have no Cost Management data.
#
# We call the REST API with `requests` rather than adding the
# azure-mgmt-costmanagement SDK: it is one POST, and the raw
# response makes throttling headers and paging explicit.
# ============================================================

import time
from datetime import date
from typing import Any, Callable, Dict, List, Optional

import requests

from providers.base import BillingUnavailable

ARM_SCOPE   = "https://management.azure.com/.default"
API_VERSION = "2025-03-01"
QUERY_URL   = ("https://management.azure.com/subscriptions/{sub}"
               "/providers/Microsoft.CostManagement/query")

METRIC_TYPES = {
    "amortized": "AmortizedCost",
    "actual":    "ActualCost",
}

MAX_ATTEMPTS    = 4      # first try + 3 retries on 429 / 5xx
MAX_BACKOFF_S   = 60.0
DEFAULT_TIMEOUT = 60

# Throttling headers, most specific first.
RETRY_HEADERS = (
    "x-ms-ratelimit-microsoft.costmanagement-qpu-retry-after",
    "x-ms-ratelimit-microsoft.costmanagement-entity-retry-after",
    "x-ms-ratelimit-microsoft.costmanagement-tenant-retry-after",
    "x-ms-ratelimit-microsoft.consumption-retry-after",
    "Retry-After",
)

COST_COLUMN_NAMES     = ("cost", "pretaxcost", "costusd", "pretaxcostusd")
CURRENCY_COLUMN_NAMES = ("currency", "billingcurrency")

PERMISSION_HINT = (
    "needs Cost Management Reader on the subscription; on EA/MCA the "
    "billing admin must also allow account owners to view charges"
)


# The aggregated column is "Cost" on current agreements; some legacy
# (EA / pay-as-you-go) scopes only accept "PreTaxCost". We try "Cost"
# first and retry once with "PreTaxCost" on HTTP 400.
COST_AGGREGATION_NAMES = ("Cost", "PreTaxCost")


def build_query(start: date, end: date, metric: str,
                cost_column: str = "Cost") -> Dict[str, Any]:
    """Request body: total cost for the period, one row per resource."""
    if metric not in METRIC_TYPES:
        raise ValueError(f"metric must be one of {sorted(METRIC_TYPES)}")
    return {
        "type":      METRIC_TYPES[metric],
        "timeframe": "Custom",
        "timePeriod": {
            "from": f"{start.isoformat()}T00:00:00Z",
            "to":   f"{end.isoformat()}T23:59:59Z",
        },
        "dataset": {
            "granularity": "None",
            "aggregation": {"totalCost": {"name": cost_column, "function": "Sum"}},
            "grouping": [
                {"type": "Dimension", "name": "ResourceId"},
                {"type": "Dimension", "name": "ResourceLocation"},
            ],
        },
    }


def query_billed_costs(
    credential,
    subscription_id: str,
    start: date,
    end: date,
    metric: str = "amortized",
    session: Optional[requests.Session] = None,
    sleep: Callable[[float], None] = time.sleep,
) -> Dict[str, Any]:
    """
    Billed cost per resource ID for one subscription.

    Returns {"rows": [{"resource_id", "cost", "currency", "location"}]}.
    Raises BillingUnavailable (see providers/base.py for the kinds).
    """
    http = session or requests
    try:
        token = credential.get_token(ARM_SCOPE).token
    except Exception as e:  # azure-identity raises several types
        raise BillingUnavailable("permission", f"could not get an ARM token: {e}")

    headers = {"Authorization": f"Bearer {token}",
               "Content-Type":  "application/json"}

    for i, cost_column in enumerate(COST_AGGREGATION_NAMES):
        body = build_query(start, end, metric, cost_column)
        try:
            return _run_query(http, subscription_id, headers, body, sleep)
        except BillingUnavailable as e:
            last = i == len(COST_AGGREGATION_NAMES) - 1
            if e.kind == "unsupported" and e.message.startswith("HTTP 400") and not last:
                continue
            raise
    raise AssertionError("unreachable")


def _run_query(http, subscription_id, headers, body, sleep) -> Dict[str, Any]:
    url = QUERY_URL.format(sub=subscription_id)
    params: Optional[Dict[str, str]] = {"api-version": API_VERSION}
    rows: List[Dict[str, Any]] = []
    pages = 0
    while url:
        resp = _post_with_retry(http, url, params, headers, body, sleep)
        pages += 1
        if resp.status_code == 204:
            break                      # no charges in the period
        payload = _json(resp)
        props   = payload.get("properties") or {}
        rows.extend(_parse_rows(props))
        url    = props.get("nextLink")
        params = None                  # nextLink already carries them
        if pages > 1000:               # defensive: a looping nextLink
            raise BillingUnavailable("transient", "Cost Management paging did not end")

    return {"rows": rows}


# ── Internals ──────────────────────────────────────────────

def _post_with_retry(http, url, params, headers, body, sleep):
    last_reason = ""
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            resp = http.post(url, params=params, headers=headers,
                             json=body, timeout=DEFAULT_TIMEOUT)
        except requests.RequestException as e:
            last_reason = f"{type(e).__name__}: {e}"
            if attempt < MAX_ATTEMPTS:
                sleep(min(2 ** attempt, MAX_BACKOFF_S))
                continue
            break

        code = resp.status_code
        if code in (200, 204):
            return resp
        if code in (401, 403):
            raise BillingUnavailable(
                "permission",
                f"HTTP {code} {_error_text(resp)} ({PERMISSION_HINT})",
            )
        if code == 429 or code >= 500:
            last_reason = f"HTTP {code} {_error_text(resp)}".strip()
            if attempt < MAX_ATTEMPTS:
                sleep(_retry_after(resp, attempt))
                continue
            break
        # 400 / 404 / 422: the subscription's offer or billing setup
        # doesn't support this (e.g. SubscriptionTypeNotSupported,
        # IndirectCostDisabled, BillingAccessDenied).
        raise BillingUnavailable("unsupported", f"HTTP {code} {_error_text(resp)}")

    raise BillingUnavailable(
        "transient", f"gave up after {MAX_ATTEMPTS} attempts: {last_reason}")


def _retry_after(resp, attempt: int) -> float:
    for name in RETRY_HEADERS:
        value = resp.headers.get(name)
        if value is None:
            continue
        try:
            return min(max(float(value), 0.0), MAX_BACKOFF_S)
        except ValueError:
            continue
    return min(float(2 ** attempt), MAX_BACKOFF_S)


def _json(resp) -> Dict[str, Any]:
    try:
        data = resp.json()
    except ValueError:
        raise BillingUnavailable("transient", "Cost Management returned non-JSON")
    if not isinstance(data, dict):
        raise BillingUnavailable("transient", "Cost Management returned unexpected JSON")
    return data


def _error_text(resp) -> str:
    """'Code: message' from an ARM error body, trimmed for a CSV cell."""
    try:
        err = (resp.json() or {}).get("error") or {}
        text = ": ".join(x for x in (err.get("code"), err.get("message")) if x)
    except (ValueError, AttributeError):
        text = ""
    return text[:300]


def _parse_rows(props: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Map columns by name: the cost column is 'Cost' or 'PreTaxCost'
    depending on agreement type, so position can't be trusted."""
    columns = [str(c.get("name", "")).lower() for c in props.get("columns") or []]
    types   = [str(c.get("type", "")).lower() for c in props.get("columns") or []]

    def find(names):
        for n in names:
            if n in columns:
                return columns.index(n)
        return None

    cost_i = find(COST_COLUMN_NAMES)
    if cost_i is None:
        cost_i = next((i for i, t in enumerate(types) if t == "number"), None)
    id_i   = find(("resourceid",))
    loc_i  = find(("resourcelocation",))
    cur_i  = find(CURRENCY_COLUMN_NAMES)

    if cost_i is None or id_i is None:
        raise BillingUnavailable(
            "transient", f"unexpected Cost Management columns: {columns}")

    out = []
    for row in props.get("rows") or []:
        try:
            cost = float(row[cost_i])
        except (TypeError, ValueError, IndexError):
            continue
        out.append({
            "resource_id": str(row[id_i] or ""),
            "cost":        cost,
            "currency":    str(row[cur_i]) if cur_i is not None else "",
            "location":    str(row[loc_i] or "") if loc_i is not None else "",
        })
    return out
