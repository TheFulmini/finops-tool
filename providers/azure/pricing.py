# providers/azure/pricing.py
# ============================================================
# Azure Retail Pricing
# ============================================================
# Calls the Azure Retail Prices REST API to look up the
# current list price for each resource.
#
# API documentation:
#   https://learn.microsoft.com/en-us/rest/api/cost-management/retail-prices/azure-retail-prices
#
# Key facts about this API:
#   - Free to call, no authentication required
#   - Returns retail (list) prices — not your negotiated/EA price
#   - Prices are in USD
#   - Supports OData $filter for server-side filtering
#   - Paginated: each response has a nextPageLink if there are more results
#
# Strategy per resource type:
#   We build a specific OData filter for each resource type so
#   we fetch only the relevant price rows. Successful lookups are
#   cached per run; failed ones are retried with backoff and never
#   cached. Every result carries a price_status so "unknown" is
#   never reported as "$0".
# ============================================================

import random
import re
import time
from typing import Callable, Dict, Any, Optional

import requests

# Base URL for the Azure Retail Prices API (v3 supports richer filtering)
PRICING_API_URL = "https://prices.azure.com/api/retail/prices"
API_VERSION     = "2023-01-01-preview"


# ── Price status vocabulary ────────────────────────────────
# Every price result carries a price_status so a reader can tell
# "this really costs $0" apart from "we don't know what this costs".
# Only PRICED and NO_DIRECT_COST rows carry numeric cost values;
# every other status leaves unit_price_usd / estimated_cost_usd as
# None, which the exporter writes as a blank cell (never $0).

STATUS_PRICED          = "priced"
STATUS_NO_DIRECT_COST  = "no_direct_cost"    # genuinely $0 (e.g. VNets)
STATUS_UNSUPPORTED     = "unsupported_type"  # no handler for this type
STATUS_MISSING_INPUT   = "missing_input"     # no size/location to look up
STATUS_NO_MATCH        = "no_price_found"    # API answered, no matching row
STATUS_LOOKUP_FAILED   = "lookup_failed"     # API unreachable after retries
STATUS_INVALID_PRICE   = "invalid_price"     # API row unusable (bad/negative)

COSTED_STATUSES = {STATUS_PRICED, STATUS_NO_DIRECT_COST}


def _q(value: Any) -> str:
    """An OData string literal: quoted, with embedded quotes doubled.

    Filter values come from ARM or from an --input CSV, so a stray quote
    must not end the literal early and turn the filter into a 400.
    """
    return "'" + str(value).replace("'", "''") + "'"


class PriceLookupError(Exception):
    """The Retail Prices API could not be reached or kept failing."""


# ── Retry policy ───────────────────────────────────────────
# Transient failures (network errors, timeouts, 429 and 5xx) are
# retried with exponential backoff plus jitter. A Retry-After header
# is honoured, capped so a hostile/buggy value can't hang the run.
# Other 4xx (e.g. 400 for a malformed filter) fail immediately —
# retrying them can't succeed.

MAX_ATTEMPTS        = 4
BACKOFF_BASE_S      = 1.0
BACKOFF_MAX_S       = 30.0
REQUEST_TIMEOUT_S   = 15
RETRYABLE_STATUSES  = {429, 500, 502, 503, 504}

# Circuit breaker: once this many lookups in a row have failed after
# all retries, assume the API is down and stop calling it for the rest
# of the run, so an outage costs seconds rather than hours. Remaining
# rows are marked lookup_failed. reset_pricing_state() re-arms it.
CIRCUIT_BREAKER_THRESHOLD = 5

# Injectable for tests so retry tests don't actually sleep.
_sleep: Callable[[float], None] = time.sleep

# ── In-memory cache ────────────────────────────────────────
# Key:   the OData filter string
# Value: list of price rows from a *successful* lookup.
# Failed lookups are never cached: a transient blip must not
# zero out a SKU for the rest of the run.
_price_cache: Dict[str, list] = {}

_consecutive_failures = 0
_lookup_failures      = 0


def reset_pricing_state() -> None:
    """Clear the cache, failure counters and circuit breaker."""
    global _consecutive_failures, _lookup_failures
    _price_cache.clear()
    _consecutive_failures = 0
    _lookup_failures      = 0


def lookup_failure_count() -> int:
    """Number of price lookups that failed after retries this run."""
    return _lookup_failures


def _circuit_open() -> bool:
    return _consecutive_failures >= CIRCUIT_BREAKER_THRESHOLD


def _retry_delay(attempt: int, response: Optional[requests.Response]) -> float:
    """Seconds to wait before retry number `attempt` (1-based)."""
    if response is not None:
        retry_after = response.headers.get("Retry-After")
        if retry_after:
            try:
                return min(max(float(retry_after), 0.0), BACKOFF_MAX_S)
            except ValueError:
                pass  # HTTP-date form: fall through to backoff
    delay = BACKOFF_BASE_S * (2 ** (attempt - 1))
    return min(delay, BACKOFF_MAX_S) * (0.5 + random.random() / 2)


def _get_page(url: str, params: dict) -> dict:
    """
    GET one page from the Retail Prices API, retrying transient errors.

    Raises:
        PriceLookupError: after MAX_ATTEMPTS transient failures, or at
        once for a non-retryable HTTP error or an unparseable body.
    """
    last_error = ""
    for attempt in range(1, MAX_ATTEMPTS + 1):
        response = None
        try:
            response = requests.get(url, params=params, timeout=REQUEST_TIMEOUT_S)
            if response.status_code in RETRYABLE_STATUSES:
                last_error = f"HTTP {response.status_code}"
            else:
                response.raise_for_status()
                try:
                    return response.json()
                except ValueError as e:
                    raise PriceLookupError(f"invalid JSON from price API: {e}") from e
        except requests.HTTPError as e:
            # Non-retryable 4xx
            raise PriceLookupError(f"price API rejected the request: {e}") from e
        except (requests.exceptions.InvalidURL, requests.exceptions.MissingSchema,
                requests.exceptions.InvalidSchema) as e:
            # Our bug, not a blip: retrying can't help
            raise PriceLookupError(f"price API request is malformed: {e}") from e
        except requests.RequestException as e:
            # Connection resets, timeouts, truncated bodies… — transient
            last_error = f"{type(e).__name__}: {e}"

        if attempt < MAX_ATTEMPTS:
            delay = _retry_delay(attempt, response)
            print(f"  [PRICE API] {last_error}; retry {attempt}/{MAX_ATTEMPTS - 1} "
                  f"in {delay:.1f}s")
            _sleep(delay)

    raise PriceLookupError(f"gave up after {MAX_ATTEMPTS} attempts ({last_error})")


# ── API helper ─────────────────────────────────────────────

def _fetch_prices(odata_filter: str) -> list:
    """
    Call the Azure Retail Prices API with a given OData filter.
    Follows pagination, retries transient errors, and caches
    successful results (including a legitimately empty result).

    Returns:
        List of price item dicts from the API (may be empty if the
        API genuinely has no matching rows).

    Raises:
        PriceLookupError: if any page could not be fetched. Partial
        results are discarded and nothing is cached, so the next
        resource with the same filter tries again.
    """
    global _consecutive_failures, _lookup_failures

    if odata_filter in _price_cache:
        return _price_cache[odata_filter]

    if _circuit_open():
        _lookup_failures += 1
        raise PriceLookupError(
            "skipped: price API failed repeatedly earlier in this run"
        )

    all_items = []
    url = PRICING_API_URL
    params = {
        "api-version": API_VERSION,
        "$filter":     odata_filter,
    }

    try:
        # The API paginates at 100 items per page — follow NextPageLink until done
        while url:
            data = _get_page(url, params)
            all_items.extend(data.get("Items", []) or [])
            # NextPageLink is a fully-formed URL — params are baked in
            url    = data.get("NextPageLink")
            params = {}
    except PriceLookupError as e:
        _consecutive_failures += 1
        _lookup_failures      += 1
        print(f"  [PRICE API] Lookup failed: {e}")
        if _circuit_open():
            print(f"  [PRICE API] {CIRCUIT_BREAKER_THRESHOLD} lookups failed in a row; "
                  f"skipping the price API for the rest of this run.")
        raise

    _consecutive_failures = 0
    _price_cache[odata_filter] = all_items
    return all_items


def _pick_best_price(items: list) -> Optional[Dict]:
    """
    From a list of price items returned by the API, pick the most
    relevant one for cost estimation.

    Azure often returns multiple rows for the same SKU (e.g. Spot,
    Low Priority, Reserved, Consumption). We prefer:
        1. priceType == 'Consumption'  (pay-as-you-go)
        2. Not a Spot or Low Priority price
        3. Lowest unit price (in case of duplicates)

    Returns the selected item dict, or None if the list is empty.
    """
    if not items:
        return None

    # Filter to Consumption (PAYG) prices only
    consumption = [
        i for i in items
        if i.get("priceType", "").lower() == "consumption"
        and "spot" not in i.get("skuName", "").lower()
        and "low priority" not in i.get("skuName", "").lower()
    ]

    candidates = consumption if consumption else items

    # Among candidates, return the one with the lowest usable retail price
    def price_key(i):
        v = _valid_price(i)
        return float("inf") if v is None else v
    return min(candidates, key=price_key)


# ── Result builders ────────────────────────────────────────

def _unpriced(status: str, unit: str, note: str) -> Dict[str, Any]:
    """
    A result for a resource we could not price. Cost fields are None
    (written as blank cells), never 0, so an unknown cost can't be
    mistaken for a free resource or silently summed as $0.
    """
    return {
        "unit":               unit,
        "quantity":           None,
        "unit_price_usd":     None,
        "estimated_cost_usd": None,
        "price_status":       status,
        "price_note":         note,
    }


def _empty_price(unit: str = "", note: str = "missing size, SKU or location") -> Dict[str, Any]:
    """Result for a resource missing the inputs needed to look up a price."""
    return _unpriced(STATUS_MISSING_INPUT, unit, note)


def _valid_price(item: Dict[str, Any]) -> Optional[float]:
    """Return the item's retailPrice as a float, or None if unusable."""
    raw = item.get("retailPrice")
    if raw is None or isinstance(raw, bool):
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    if value != value or value < 0 or value == float("inf"):  # NaN / negative / inf
        return None
    return value


def _lookup(
    odata: str,
    default_unit: str,
    quantity: Any,
    select: Optional[Callable[[list], Any]] = None,
    note: str = "",
) -> Dict[str, Any]:
    """
    Shared lookup: fetch, keep rows with a usable price, choose one,
    multiply by quantity. Every failure mode maps to a distinct status.

    Args:
        odata:        OData filter for the Retail Prices API.
        default_unit: Unit shown when no row is chosen.
        quantity:     A number, or a function of the chosen row's
                      unitOfMeasure that returns the monthly quantity
                      (None if the unit is not understood).
        select:       Optional function(rows) -> (candidates, note). An
                      empty candidate list means "no row fits this
                      resource" and gives no_price_found with that note.
                      Without it, every usable row is a candidate.
        note:         Text for price_note on a priced result, such as
                      the assumptions behind the estimate.
    """
    try:
        items = _fetch_prices(odata)
    except PriceLookupError as e:
        return _unpriced(STATUS_LOOKUP_FAILED, default_unit, str(e))

    if not items:
        return _unpriced(STATUS_NO_MATCH, default_unit,
                         "price API returned no rows for this SKU/region")

    usable = [i for i in items if _valid_price(i) is not None]
    if not usable:
        return _unpriced(STATUS_INVALID_PRICE, default_unit,
                         f"{len(items)} price row(s) returned, none with a valid retailPrice")

    notes = [note] if note else []
    candidates = usable
    if select:
        candidates, select_note = select(usable)
        if select_note:
            notes.append(select_note)
        if not candidates:
            return _unpriced(STATUS_NO_MATCH, default_unit,
                             "; ".join(notes) or "no price row fits this resource")

    best = _pick_best_price(candidates)
    unit_price = _valid_price(best)
    unit = best.get("unitOfMeasure") or default_unit

    qty = quantity(unit) if callable(quantity) else quantity
    if qty is None:
        return _unpriced(STATUS_NO_MATCH, unit,
                         f"price unit '{unit}' is not one this tool can convert to a month")

    qty = round(qty, 4)
    if qty == int(qty):
        qty = int(qty)        # "730", not "730.0", in the CSV
    return {
        "unit":               unit,
        "quantity":           qty,
        "unit_price_usd":     round(unit_price, 6),
        "estimated_cost_usd": round(unit_price * qty, 4),
        "price_status":       STATUS_PRICED,
        "price_note":         "; ".join(notes),
    }


# ── Per resource-type price lookups ────────────────────────
# Each function below knows how to build the right OData filter
# for its resource type and how to interpret the unit returned.
#
# The row shapes these handlers expect were checked against the live
# API on 2026-12-09; recorded responses are in
# test/fixtures/retail_prices/ and test/test_pricing_real_rows.py.

HOURS_PER_MONTH = 730   # average month; assumes the resource runs 24/7
DAYS_PER_MONTH  = HOURS_PER_MONTH / 24
PLACEHOLDER_GB  = 100   # storage: real capacity is not known from ARM

_UNIT_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)?\s*/?\s*(hour|hours|day|days|month|months)\s*$", re.I)


def _monthly_quantity(unit: str, per_month_count: float = 1.0) -> Optional[float]:
    """
    Units of `unit` in one month of 24/7 running, times per_month_count
    (e.g. instances). "1 Hour" -> 730, "1/Day" -> 30.42, "1/Month" -> 1,
    "10 Hours" -> 73. Returns None for a unit we can't convert, so the
    resource is reported as unpriced instead of being mis-multiplied.
    """
    m = _UNIT_RE.match(unit or "")
    if not m:
        return None
    size = float(m.group(1) or 1)
    period = m.group(2).lower().rstrip("s")
    per_month = {"hour": HOURS_PER_MONTH, "day": DAYS_PER_MONTH, "month": 1.0}[period]
    return per_month / size * per_month_count


def _storage_quantity(unit: str) -> Optional[float]:
    """Placeholder GB in the price's unit: "1 GB/Month" -> 100."""
    m = re.match(r"^\s*(\d+(?:\.\d+)?)?\s*GB/Month\s*$", unit or "", re.I)
    if not m:
        return None
    return PLACEHOLDER_GB / float(m.group(1) or 1)


def _is_discounted_capacity(item: Dict[str, Any]) -> bool:
    """Spot and Low Priority rows are interruptible capacity, not PAYG."""
    text = f"{item.get('skuName', '')} {item.get('meterName', '')}".lower()
    return "spot" in text or "low priority" in text


def _is_windows_row(item: Dict[str, Any]) -> bool:
    """
    Windows VM rows carry "Windows" in productName ("Virtual Machines
    DSv3 Series Windows"); Linux rows don't ("Virtual Machines DSv3
    Series"). Older fixtures put it in skuName instead.
    """
    text = f"{item.get('productName', '')} {item.get('skuName', '')}".lower()
    return "windows" in text


def _price_virtual_machine(resource: Dict[str, Any]) -> Dict[str, Any]:
    """
    Look up the hourly price for an Azure Virtual Machine.

    The API returns Linux and Windows rows for every size (plus Spot and
    Low Priority). The Windows rate includes the OS licence and is often
    about double, so the OS decides which row applies:
        Windows                         -> Windows row
        Windows with Azure Hybrid Benefit -> Linux row (licence not billed)
        Linux                           -> Linux row
        unknown (e.g. old CSV)          -> Linux row, flagged in price_note
    """
    vm_size  = resource.get("size", "")
    location = resource.get("location", "")
    os_type  = str(resource.get("os_type") or "").strip().lower()

    if not vm_size or not location:
        return _empty_price("1 Hour", "missing VM size or location")

    odata = (
        f"serviceName eq 'Virtual Machines' "
        f"and armSkuName eq {_q(vm_size)} "
        f"and armRegionName eq {_q(location)} "
        f"and priceType eq 'Consumption'"
    )

    def by_os(rows: list):
        payg = [i for i in rows if not _is_discounted_capacity(i)]
        if os_type.startswith("windows") and "hybrid" not in os_type:
            windows = [i for i in payg if _is_windows_row(i)]
            return windows, ("Windows rate" if windows
                             else "no Windows pay-as-you-go row for this size")
        linux = [i for i in payg if not _is_windows_row(i)]
        if not linux:
            return [], "no Linux pay-as-you-go row for this size"
        if os_type.startswith("windows"):
            return linux, "Azure Hybrid Benefit: Linux rate, Windows licence not billed"
        if os_type == "linux":
            return linux, ""
        return linux, "OS unknown: Linux rate assumed (Windows costs more)"

    return _lookup(odata, "1 Hour", _monthly_quantity, select=by_os)


# Storage account kind -> retail productName, best first.
_STORAGE_PRODUCTS = {
    "storagev2":        ["General Block Blob v2"],
    "blobstorage":      ["Blob Storage"],
    "storage":          ["General Block Blob"],
    "blockblobstorage": ["Premium Block Blob"],
    "filestorage":      ["Files v2", "Premium Files"],
}
# ARM redundancy suffix -> the spelling in retail skuName
_REDUNDANCY = {"RAGRS": "RA-GRS", "RAGZRS": "RA-GZRS"}


def _price_storage_account(resource: Dict[str, Any]) -> Dict[str, Any]:
    """
    Price PLACEHOLDER_GB of data in an Azure Storage Account.

    ARM does not say how much data an account holds, so the quantity is
    a placeholder the user can correct in the CSV. What this gets right
    is the per-GB rate:
      - general-purpose v2 and Blob accounts are priced by access tier
        ("Hot LRS"), not "Standard LRS" (that is the v1 price list);
        the generic resource list doesn't return the access tier, so
        Hot (the default) is assumed and said so in price_note;
      - only "Data Stored" meters of the product that matches the
        account kind are used, not page blobs, files, tables or queues;
      - the first volume tier is used (tierMinimumUnits 0), not the
        cheaper over-50 TB / over-500 TB tiers.

    SKU examples: Standard_LRS, Standard_RAGRS, Premium_LRS
    """
    sku      = resource.get("sku") or "Standard_LRS"
    location = resource.get("location", "")
    kind     = str(resource.get("kind") or "").strip().lower()

    if not location:
        return _empty_price("1 GB/Month", "missing location")

    tier, _, redundancy = sku.partition("_")
    if not redundancy:
        tier, redundancy = "Standard", "LRS"
    redundancy = _REDUNDANCY.get(redundancy.upper(), redundancy)

    notes = [f"placeholder {PLACEHOLDER_GB} GB; actual capacity unknown"]
    if tier.lower() == "standard" and kind in ("storagev2", "blobstorage"):
        sku_label = f"Hot {redundancy}"
        notes.append("Hot access tier assumed")
    else:
        sku_label = f"{tier} {redundancy}"

    odata = (
        f"serviceName eq 'Storage' "
        f"and skuName eq {_q(sku_label)} "
        f"and armRegionName eq {_q(location)} "
        f"and priceType eq 'Consumption'"
    )

    def capacity_rows(rows: list):
        stored = [
            i for i in rows
            if "data stored" in i.get("meterName", "").lower()
            and "disk" not in i.get("meterName", "").lower()
        ]
        wanted = _STORAGE_PRODUCTS.get(kind, [])
        chosen, note = [], ""
        for product in wanted:
            chosen = [i for i in stored if i.get("productName") == product]
            if chosen:
                break
        if not chosen:
            chosen = stored
            if wanted and stored:
                note = f"no '{wanted[0]}' rows; used another product's rate"
        # First volume tier only: the 100 GB placeholder never reaches the next one
        tiers = [float(i.get("tierMinimumUnits") or 0) for i in chosen]
        first = min(tiers) if tiers else 0.0
        return [i for i, t in zip(chosen, tiers) if t == first], note

    return _lookup(odata, "1 GB/Month", _storage_quantity, select=capacity_rows,
                   note="; ".join(notes))


# DTU databases: ARM can report the SKU as the objective ("S0") or as the
# edition plus DTUs (name "Standard", capacity 10). Map the second form.
_DTU_OBJECTIVES = {
    "basic":    {5: "B"},
    "standard": {10: "S0", 20: "S1", 50: "S2", 100: "S3", 200: "S4",
                 400: "S6", 800: "S7", 1600: "S9", 3000: "S12"},
    "premium":  {125: "P1", 250: "P2", 500: "P4", 1000: "P6",
                 1750: "P11", 4000: "P15"},
}
_DTU_OBJECTIVE_RE = re.compile(r"^(S\d+|P\d+|B)$", re.I)
# vCore: GP_Gen5_2, BC_Gen5_8, HS_Gen5_4, GP_S_Gen5_2 (serverless), or
# the name without the core count plus a separate capacity.
_VCORE_RE = re.compile(r"^(GP|BC|HS)(_S)?_([A-Za-z0-9]+?)(?:_(\d+))?$", re.I)


def _int_or_none(value: Any) -> Optional[int]:
    try:
        n = int(float(value))
    except (TypeError, ValueError):
        return None
    return n if n > 0 else None


def _price_sql_database(resource: Dict[str, Any]) -> Dict[str, Any]:
    """
    Look up the price for an Azure SQL Database.

    DTU model (Basic, S0-S12, P1-P15): one price row per objective,
    billed per day ("1/Day"), so the month is 730/24 days, not 730.

    vCore model (provisioned GP/BC/HS): rows are keyed by armSkuName
    "SQLDB_<tier>_Compute_<family>_<cores>" and billed per hour. This is
    compute only: the SQL licence (unless Azure Hybrid Benefit applies)
    and storage are billed on other meters and are not included.

    Serverless is billed per vCore-second used, so it has no fixed
    monthly estimate and is reported unsupported.
    """
    sku      = str(resource.get("sku") or "").strip()
    location = resource.get("location", "")
    capacity = _int_or_none(resource.get("sku_capacity"))

    if not location:
        return _empty_price("1/Day", "missing location")
    if not sku or sku == "NDF":
        return _empty_price("1/Day", "missing SKU")

    base = (
        f"serviceName eq 'SQL Database' "
        f"and armRegionName eq {_q(location)} "
        f"and priceType eq 'Consumption'"
    )

    vcore = _VCORE_RE.match(sku)
    if vcore:
        tier, serverless, family, cores = vcore.groups()
        if serverless:
            return _unpriced(STATUS_UNSUPPORTED, "vCore second",
                             "serverless is billed per vCore-second used; no fixed monthly estimate")
        cores = _int_or_none(cores) or capacity
        if not cores:
            return _empty_price("1 Hour", "vCore database with no core count")
        arm_sku = f"SQLDB_{tier.upper()}_Compute_{family}_{cores}"

        def compute_rows(rows: list):
            # Skip the zone-redundancy surcharge rows
            return [i for i in rows
                    if "zone redundancy" not in i.get("meterName", "").lower()
                    and "zone redundancy" not in i.get("skuName", "").lower()], ""

        note = "compute only; storage billed separately"
        if tier.upper() != "HS":
            note = "compute only; SQL licence (unless Azure Hybrid Benefit) and storage billed separately"
        return _lookup(f"{base} and armSkuName eq {_q(arm_sku)}", "1 Hour",
                       _monthly_quantity, select=compute_rows, note=note)

    if sku.lower() == "system":
        # master and other system databases are not billed
        return {"unit": "N/A", "quantity": 0, "unit_price_usd": 0.0,
                "estimated_cost_usd": 0.0, "price_status": STATUS_NO_DIRECT_COST,
                "price_note": "system database (e.g. master): no charge"}
    if sku.lower() == "elasticpool":
        return _unpriced(STATUS_UNSUPPORTED, "1/Day",
                         "database in an elastic pool: cost is billed on the pool")

    objective = sku
    if not _DTU_OBJECTIVE_RE.match(sku):
        table = _DTU_OBJECTIVES.get(sku.lower())
        if table is None:
            return _unpriced(STATUS_NO_MATCH, "1/Day",
                             f"SQL SKU '{sku}' is not a known DTU or vCore SKU")
        objective = table.get(capacity or 0)
        if objective is None and len(table) == 1:
            objective = next(iter(table.values()))      # Basic is always 5 DTUs
        if objective is None:
            return _empty_price("1/Day", f"{sku} database with unknown DTU count")
    if objective.lower() == "basic":
        objective = "B"

    def single_db(rows: list):
        single = [i for i in rows if "single" in i.get("productName", "").lower()]
        return single or rows, ""

    return _lookup(f"{base} and skuName eq {_q(objective.upper())}",
                   "1/Day", _monthly_quantity, select=single_db,
                   note="storage beyond the included amount billed separately")


# ARM plan SKU -> retail skuName: "P1v3" -> "P1 v3", "I2v2" -> "I2 v2".
# "P1mv3" (memory-optimised) is spelled the same in both.
_ASP_SPACED_RE = re.compile(r"^([A-Za-z]+\d+)(v\d+)$")
_ASP_USAGE_BILLED = ("dynamic", "elasticpremium", "flexconsumption")


def _price_app_service_plan(resource: Dict[str, Any]) -> Dict[str, Any]:
    """
    Look up the price for an Azure App Service Plan.

    The retail API names SKUs with a space ("P1 v3") where ARM has none
    ("P1v3"), and has separate Windows and Linux rows. Linux plans have
    "linux" in their ARM kind. The price is per instance hour, so it is
    multiplied by the plan's instance count (sku capacity).
    """
    sku      = str(resource.get("sku") or "").strip()
    location = resource.get("location", "")
    kind     = str(resource.get("kind") or "").lower()
    tier     = str(resource.get("size") or "").replace(" ", "").lower()
    instances = _int_or_none(resource.get("sku_capacity"))

    if not location:
        return _empty_price("1 Hour", "missing location")
    if not sku or sku == "NDF":
        return _empty_price("1 Hour", "missing SKU")
    if tier in _ASP_USAGE_BILLED or sku.upper().startswith(("Y", "EP", "FC")):
        return _unpriced(STATUS_UNSUPPORTED, "1 Hour",
                         f"{sku} plans are billed by usage; no fixed monthly estimate")

    retail_sku = _ASP_SPACED_RE.sub(r"\1 \2", sku)
    odata = (
        f"serviceName eq 'Azure App Service' "
        f"and armRegionName eq {_q(location)} "
        f"and priceType eq 'Consumption' "
        f"and skuName eq {_q(retail_sku)}"
    )
    is_linux = "linux" in kind

    def by_os(rows: list):
        linux = [i for i in rows if "linux" in i.get("productName", "").lower()]
        windows = [i for i in rows if "linux" not in i.get("productName", "").lower()]
        if is_linux:
            return linux, "Linux plan"
        return windows, "Windows plan" if kind else "OS unknown: Windows rate assumed"

    notes = []
    if instances is None:
        notes.append("instance count unknown: 1 assumed")

    return _lookup(odata, "1 Hour",
                   lambda unit: _monthly_quantity(unit, instances or 1),
                   select=by_os, note="; ".join(notes))


def _price_virtual_network(resource: Dict[str, Any]) -> Dict[str, Any]:
    """
    Virtual Networks themselves have no direct hourly cost.
    Costs arise from peering, gateways, and data transfer —
    which require separate resource entries.

    This is the one case where $0 is a real answer, so it is
    marked no_direct_cost rather than unpriced.
    """
    return {
        "unit":               "N/A (costs from peering/data transfer)",
        "quantity":           0,
        "unit_price_usd":     0.0,
        "estimated_cost_usd": 0.0,
        "price_status":       STATUS_NO_DIRECT_COST,
        "price_note":         "VNet has no direct charge; peering and egress are billed separately",
    }


# ── Dispatch table ─────────────────────────────────────────
# Maps each resource type string to its pricing function.
# To add pricing support for a new resource type, add an entry
# here and write a corresponding _price_<type> function above.

PRICE_HANDLERS: Dict[str, callable] = {
    "microsoft.compute/virtualmachines":  _price_virtual_machine,
    "microsoft.storage/storageaccounts": _price_storage_account,
    "microsoft.sql/servers/databases":   _price_sql_database,
    "microsoft.web/serverfarms":         _price_app_service_plan,
    "microsoft.network/virtualnetworks": _price_virtual_network,
}


# ── Public interface ───────────────────────────────────────

def get_price(resource: Dict[str, Any]) -> Dict[str, Any]:
    """
    Look up the retail price for a single resource.
    This is the main entry point called by the pricer.

    Dispatches to the appropriate handler based on resource_type.
    Falls back to _empty_price() for unknown/unsupported types.

    Args:
        resource: A resource dict as returned by resources.get_resources().

    Returns:
        Dict with keys: unit, quantity, unit_price_usd, estimated_cost_usd,
        price_status, price_note. Cost fields are None unless price_status
        is "priced" or "no_direct_cost".
    """
    # Normalise to lowercase for reliable key matching
    rtype = resource.get("resource_type", "").lower()

    handler = PRICE_HANDLERS.get(rtype)

    if handler:
        return handler(resource)

    # Unknown type — leave cost blank and say why
    print(f"  [PRICE] No handler for resource type: {rtype}")
    return _unpriced(STATUS_UNSUPPORTED, "Unsupported type",
                     f"no pricing handler for {rtype or 'unknown type'}")
