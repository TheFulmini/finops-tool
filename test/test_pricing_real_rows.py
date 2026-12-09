# test/test_pricing_real_rows.py
# ============================================================
# List-price estimates checked against REAL Retail Prices API rows
# ============================================================
# The rows in test/fixtures/retail_prices/ were recorded from the live
# API. A small OData evaluator answers each filter the pricing code
# sends from that pool, so a filter that names a SKU the way ARM spells
# it rather than the way the price list does ("P1v3" vs "P1 v3") gets
# no rows here, exactly as it would against Azure.
#
# These tests pin the fixes for the 2026-12-08 review findings:
#   1. SQL DTU rows are per day: S0 is ~$14.72/month, not $353.
#   2. vCore SQL and App Service plans match price rows at all.
#   3. Windows VMs get the Windows rate.
#   4. Storage uses the account kind's first volume tier.
# ============================================================

import json
import re
from pathlib import Path

import pytest

from providers.azure import pricing

FIXTURES = Path(__file__).parent / "fixtures" / "retail_prices"
_CLAUSE = re.compile(r"(\w+) eq '([^']*)'")


def _pool():
    items, seen = [], set()
    for f in sorted(FIXTURES.glob("*.json")):
        for i in json.loads(f.read_text(encoding="utf-8"))["Items"]:
            key = json.dumps(i, sort_keys=True)
            if key not in seen:          # the same row recorded by two queries
                seen.add(key)
                items.append(i)
    return items


POOL = _pool()


def _matches(item, odata):
    for field, value in _CLAUSE.findall(odata):
        actual = item.get("type") if field == "priceType" else item.get(field)
        if actual != value:
            return False
    return True


@pytest.fixture
def api(monkeypatch):
    """Serve every price lookup from the recorded rows; record the filters."""
    sent = []

    def fetch(odata):
        sent.append(odata)
        return [i for i in POOL if _matches(i, odata)]

    pricing.reset_pricing_state()
    monkeypatch.setattr(pricing, "_fetch_prices", fetch)
    return sent


def price(**resource):
    return pricing.get_price(resource)


# ── SQL Database ───────────────────────────────────────────

SQL = "Microsoft.Sql/servers/databases"


class TestSqlDtu:
    def test_s0_is_priced_per_day_not_per_hour(self, api):
        got = price(resource_type=SQL, sku="S0", location="eastus")
        assert got["price_status"] == "priced"
        assert got["unit"] == "1/Day"
        assert got["unit_price_usd"] == pytest.approx(0.4839)
        assert got["quantity"] == pytest.approx(730 / 24, abs=1e-3)
        # ~$14.72 a month; the old code said 0.4839 x 730 = $353.25
        assert got["estimated_cost_usd"] == pytest.approx(0.4839 * 730 / 24, abs=1e-3)

    def test_edition_plus_dtus_maps_to_objective(self, api):
        # ARM can report S0 as name "Standard" with capacity 10
        got = price(resource_type=SQL, sku="Standard", sku_capacity="10", location="eastus")
        assert "skuName eq 'S0'" in api[-1]
        assert got["estimated_cost_usd"] == pytest.approx(0.4839 * 730 / 24, abs=1e-3)

    @pytest.mark.parametrize("sku,capacity,per_day", [
        ("Basic", "5", 0.161), ("S3", "", 4.8387), ("Premium", "125", 15.0),
    ])
    def test_other_dtu_objectives(self, api, sku, capacity, per_day):
        got = price(resource_type=SQL, sku=sku, sku_capacity=capacity, location="eastus")
        assert got["price_status"] == "priced", got
        assert got["estimated_cost_usd"] == pytest.approx(per_day * 730 / 24, abs=1e-3)

    def test_basic_needs_no_dtu_count(self, api):
        got = price(resource_type=SQL, sku="Basic", location="eastus")
        assert got["estimated_cost_usd"] == pytest.approx(0.161 * 730 / 24, abs=1e-3)

    def test_master_database_is_free(self, api):
        got = price(resource_type=SQL, sku="System", location="eastus")
        assert got["price_status"] == "no_direct_cost"
        assert got["estimated_cost_usd"] == 0.0

    def test_pooled_database_is_billed_on_the_pool(self, api):
        got = price(resource_type=SQL, sku="ElasticPool", location="eastus")
        assert got["price_status"] == "unsupported_type"
        assert got["estimated_cost_usd"] is None

    def test_edition_without_dtus_is_missing_input(self, api):
        got = price(resource_type=SQL, sku="Standard", location="eastus")
        assert got["price_status"] == "missing_input"
        assert got["estimated_cost_usd"] is None
        assert api == []          # nothing to look up


class TestSqlVcore:
    @pytest.mark.parametrize("sku,capacity", [("GP_Gen5_2", ""), ("GP_Gen5", "2")])
    def test_general_purpose_matches_compute_row(self, api, sku, capacity):
        got = price(resource_type=SQL, sku=sku, sku_capacity=capacity, location="eastus")
        assert "armSkuName eq 'SQLDB_GP_Compute_Gen5_2'" in api[-1]
        assert got["price_status"] == "priced"
        # the vCore row (0.304434), not the zone-redundancy surcharge (0.18266)
        assert got["unit_price_usd"] == pytest.approx(0.304434)
        assert got["estimated_cost_usd"] == pytest.approx(0.304434 * 730, abs=1e-3)
        assert "SQL licence" in got["price_note"]

    def test_serverless_is_not_given_a_fixed_estimate(self, api):
        got = price(resource_type=SQL, sku="GP_S_Gen5_2", location="eastus")
        assert got["price_status"] == "unsupported_type"
        assert got["estimated_cost_usd"] is None


# ── App Service plans ──────────────────────────────────────

ASP = "Microsoft.Web/serverFarms"


class TestAppServicePlan:
    def test_arm_sku_is_spelled_the_retail_way(self, api):
        got = price(resource_type=ASP, sku="P1v3", kind="app", sku_capacity="1",
                    location="eastus")
        assert "skuName eq 'P1 v3'" in api[-1]
        assert got["price_status"] == "priced"
        assert got["unit_price_usd"] == pytest.approx(0.315)       # Windows row

    def test_linux_plan_gets_linux_rate_times_instances(self, api):
        got = price(resource_type=ASP, sku="P1v3", kind="linux", sku_capacity="3",
                    location="eastus")
        assert got["unit_price_usd"] == pytest.approx(0.155)
        assert got["estimated_cost_usd"] == pytest.approx(0.155 * 730 * 3, abs=1e-3)

    @pytest.mark.parametrize("sku,kind,expected", [
        ("B1", "app", 0.075), ("B1", "app,linux", 0.017),
        ("S1", "app", 0.1), ("P1v2", "linux", 0.101), ("P1mv3", "app", 0.346),
        ("F1", "app", 0.0),
    ])
    def test_recorded_skus(self, api, sku, kind, expected):
        got = price(resource_type=ASP, sku=sku, kind=kind, sku_capacity="1",
                    location="eastus")
        assert got["price_status"] == "priced", got
        assert got["unit_price_usd"] == pytest.approx(expected)

    def test_unknown_instance_count_assumes_one_and_says_so(self, api):
        got = price(resource_type=ASP, sku="P1v3", kind="app", location="eastus")
        assert got["estimated_cost_usd"] == pytest.approx(0.315 * 730, abs=1e-3)
        assert "instance count unknown" in got["price_note"]

    def test_consumption_plan_is_usage_billed(self, api):
        got = price(resource_type=ASP, sku="Y1", size="Dynamic", location="eastus")
        assert got["price_status"] == "unsupported_type"
        assert api == []


# ── Virtual machines ───────────────────────────────────────

VM = "Microsoft.Compute/virtualMachines"


class TestVirtualMachine:
    @pytest.mark.parametrize("os_type,expected", [
        ("Windows", 0.188),
        ("Linux", 0.096),
        ("Windows (Azure Hybrid Benefit)", 0.096),
        ("", 0.096),
    ])
    def test_os_picks_the_row(self, api, os_type, expected):
        got = price(resource_type=VM, size="Standard_D2s_v3", os_type=os_type,
                    location="eastus")
        assert got["price_status"] == "priced"
        assert got["unit_price_usd"] == pytest.approx(expected)
        assert got["estimated_cost_usd"] == pytest.approx(expected * 730)

    def test_spot_and_low_priority_never_chosen(self, api):
        for os_type in ("Windows", "Linux"):
            got = price(resource_type=VM, size="Standard_D2s_v3", os_type=os_type,
                        location="eastus")
            assert got["unit_price_usd"] not in (0.075, 0.019, 0.019277, 0.037581)

    def test_windows_without_a_windows_row_is_unpriced(self, monkeypatch):
        pricing.reset_pricing_state()
        monkeypatch.setattr(pricing, "_fetch_prices", lambda f: [
            {"retailPrice": 0.1, "unitOfMeasure": "1 Hour", "type": "Consumption",
             "productName": "Virtual Machines X Series", "skuName": "X1", "meterName": "X1"}])
        got = price(resource_type=VM, size="Standard_X1", os_type="Windows", location="eastus")
        assert got["price_status"] == "no_price_found"
        assert "no Windows" in got["price_note"]

    def test_unknown_os_is_flagged(self, api):
        got = price(resource_type=VM, size="Standard_D2s_v3", location="eastus")
        assert "OS unknown" in got["price_note"]


# ── Storage accounts ───────────────────────────────────────

ST = "Microsoft.Storage/storageAccounts"


class TestStorageAccount:
    def test_gpv2_uses_hot_tier_first_volume_band(self, api):
        got = price(resource_type=ST, sku="Standard_LRS", kind="StorageV2", location="eastus")
        assert "skuName eq 'Hot LRS'" in api[-1]
        # General Block Blob v2, first band: not 0.019136 (> 500 TB band)
        assert got["unit_price_usd"] == pytest.approx(0.0208)
        assert got["quantity"] == 100
        assert got["estimated_cost_usd"] == pytest.approx(2.08)
        assert "Hot access tier assumed" in got["price_note"]
        assert "placeholder" in got["price_note"]

    def test_gpv2_grs(self, api):
        got = price(resource_type=ST, sku="Standard_GRS", kind="StorageV2", location="eastus")
        assert got["unit_price_usd"] == pytest.approx(0.0458)

    def test_v1_account_uses_general_block_blob_not_page_blob(self, api):
        got = price(resource_type=ST, sku="Standard_LRS", kind="Storage", location="eastus")
        assert "skuName eq 'Standard LRS'" in api[-1]
        # not 0.0224 (> 1 PB band), not 0.135 (page blob disk), not 0.06 (files)
        assert got["unit_price_usd"] == pytest.approx(0.024)

    def test_premium_block_blob(self, api):
        got = price(resource_type=ST, sku="Premium_LRS", kind="BlockBlobStorage",
                    location="eastus")
        assert got["unit_price_usd"] == pytest.approx(0.15)

    def test_ragrs_is_spelled_with_a_hyphen(self):
        sent = []
        pricing.reset_pricing_state()
        orig = pricing._fetch_prices
        try:
            pricing._fetch_prices = lambda f: sent.append(f) or []
            price(resource_type=ST, sku="Standard_RAGRS", kind="StorageV2", location="eastus")
        finally:
            pricing._fetch_prices = orig
        assert "skuName eq 'Hot RA-GRS'" in sent[0]


# ── Unit conversion ────────────────────────────────────────

@pytest.mark.parametrize("unit,expected", [
    ("1 Hour", 730), ("1/Hour", 730), ("10 Hours", 73), ("1/Day", 730 / 24),
    ("1 Day", 730 / 24), ("1/Month", 1), ("1 GB/Month", None), ("10K", None), ("", None),
])
def test_monthly_quantity(unit, expected):
    got = pricing._monthly_quantity(unit)
    assert got == (pytest.approx(expected) if expected is not None else None)


def test_unconvertible_unit_is_unpriced_not_guessed(monkeypatch):
    pricing.reset_pricing_state()
    monkeypatch.setattr(pricing, "_fetch_prices", lambda f: [
        {"retailPrice": 1.0, "unitOfMeasure": "1M", "type": "Consumption",
         "productName": "SQL Database Single Standard", "skuName": "S0", "meterName": "x"}])
    got = price(resource_type=SQL, sku="S0", location="eastus")
    assert got["price_status"] == "no_price_found"
    assert got["estimated_cost_usd"] is None
    assert "1M" in got["price_note"]
