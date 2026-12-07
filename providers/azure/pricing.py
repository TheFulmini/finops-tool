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
    quantity: float,
    narrow: Optional[Callable[[list], list]] = None,
) -> Dict[str, Any]:
    """
    Shared lookup: fetch, keep rows with a usable price, pick the best,
    multiply by quantity. Every failure mode maps to a distinct status.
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

    best = None
    if narrow:
        best = _pick_best_price(narrow(usable))
    best = best or _pick_best_price(usable)

    unit_price = _valid_price(best)
    return {
        "unit":               best.get("unitOfMeasure") or default_unit,
        "quantity":           quantity,
        "unit_price_usd":     round(unit_price, 6),
        "estimated_cost_usd": round(unit_price * quantity, 4),
        "price_status":       STATUS_PRICED,
        "price_note":         "",
    }


# ── Per resource-type price lookups ────────────────────────
# Each function below knows how to build the right OData filter
# for its resource type and how to interpret the unit returned.

HOURS_PER_MONTH = 730   # average month; assumes the resource runs 24/7
PLACEHOLDER_GB  = 100   # storage: real capacity is not known from ARM


def _price_virtual_machine(resource: Dict[str, Any]) -> Dict[str, Any]:
    """
    Look up the hourly price for an Azure Virtual Machine.

    The VM size (e.g. Standard_D2s_v3) is the key identifier.
    We combine it with the region to get the right price.
    """
    vm_size  = resource.get("size", "")
    location = resource.get("location", "")

    if not vm_size or not location:
        return _empty_price("1 Hour", "missing VM size or location")

    # Azure pricing uses region names in a specific format (e.g. 'eastus')
    # which matches the location field from the resource manager API
    odata = (
        f"serviceName eq 'Virtual Machines' "
        f"and armSkuName eq '{vm_size}' "
        f"and armRegionName eq '{location}' "
        f"and priceType eq 'Consumption'"
    )
    return _lookup(odata, "1 Hour", HOURS_PER_MONTH)


def _price_storage_account(resource: Dict[str, Any]) -> Dict[str, Any]:
    """
    Look up the price for an Azure Storage Account.

    Storage accounts don't have a single fixed price — cost depends
    on the amount of data stored (GB/month). We return the per-GB
    price for the account's redundancy as a baseline, times a
    placeholder quantity the user can correct in the CSV.

    SKU examples: Standard_LRS, Standard_GRS, Premium_LRS
    """
    sku      = resource.get("sku", "Standard_LRS")
    location = resource.get("location", "")

    if not location:
        return _empty_price("1 GB/Month", "missing location")

    # Standard_LRS → tier "Standard", redundancy "LRS"
    redundancy = sku.split("_")[-1] if "_" in sku else "LRS"
    tier       = sku.split("_")[0] if "_" in sku else "Standard"

    odata = (
        f"serviceName eq 'Storage' "
        f"and skuName eq '{tier} {redundancy}' "
        f"and armRegionName eq '{location}' "
        f"and priceType eq 'Consumption'"
    )

    def capacity_meters(items: list) -> list:
        # Prefer the data stored (capacity) meter
        return [
            i for i in items
            if "data stored" in i.get("meterName", "").lower()
            or "capacity" in i.get("meterName", "").lower()
        ]

    return _lookup(odata, "1 GB/Month", PLACEHOLDER_GB, narrow=capacity_meters)


def _price_sql_database(resource: Dict[str, Any]) -> Dict[str, Any]:
    """
    Look up the price for an Azure SQL Database.

    SQL Database pricing varies greatly by service tier:
        - DTU model: Basic, Standard (S0-S12), Premium (P1-P15)
        - vCore model: General Purpose, Business Critical, Hyperscale

    We use the SKU tier from the resource to build the filter.
    """
    sku      = resource.get("sku", "")
    location = resource.get("location", "")

    if not location:
        return _empty_price("1 Hour", "missing location")

    odata = (
        f"serviceName eq 'SQL Database' "
        f"and armRegionName eq '{location}' "
        f"and priceType eq 'Consumption'"
    )
    if sku:
        odata += f" and skuName eq '{sku}'"

    return _lookup(odata, "1 Hour", HOURS_PER_MONTH)


def _price_app_service_plan(resource: Dict[str, Any]) -> Dict[str, Any]:
    """
    Look up the price for an Azure App Service Plan.

    App Service Plans are billed by tier and instance size,
    e.g. B1, S1, P1v2, P2v3.
    """
    sku      = resource.get("sku", "")
    location = resource.get("location", "")

    if not location:
        return _empty_price("1 Hour", "missing location")

    odata = (
        f"serviceName eq 'Azure App Service' "
        f"and armRegionName eq '{location}' "
        f"and priceType eq 'Consumption'"
    )
    if sku:
        odata += f" and armSkuName eq '{sku}'"

    return _lookup(odata, "1 Hour", HOURS_PER_MONTH)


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
