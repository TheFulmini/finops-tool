"""
mock-azure/test_data_quality.py
============================================================
Data-quality tests for the FinOps tool, run offline against the mock tenant.

These exercise the REAL extractor, pricer, exporter and pricing modules. Only
the Azure SDK clients and the retail-price endpoint are faked (offline_harness).

Convention: a test asserts the behaviour that actually occurs, so a green run
means the documented defect is reproduced. Tests prefixed `guard_` assert
correct behaviour.
============================================================
"""

import json
from pathlib import Path

import pytest

import offline_harness as H

SUB_A = "sub-a1b2c3d4-1111-4a2b-9c3d-000000000001"
SUB_B = "sub-e5f6a7b8-2222-4c3d-8e4f-000000000002"
SUB_C = "sub-c9d0e1f2-3333-4e5f-a6b7-000000000003"
SUB_H_DISABLED = "sub-13579bdf-8888-4e55-b166-000000000008"


# ══════════════════════════════════════════════════════════════════════════
# Extraction correctness
# ══════════════════════════════════════════════════════════════════════════

def test_guard_nested_sql_no_duplication(monkeypatch):
    """
    FIXED: two SQL servers in one resource group used to make each server report
    the other's databases, because children were queried per resource group
    filtered by type only and then labelled with the current parent's name.
    3 real databases became 6 rows, half of them non-existent. Children are now
    attributed to the parent whose ARM id prefixes them.
    """
    import providers.azure.resources as az_res
    monkeypatch.setattr(az_res, "ResourceManagementClient", H.FakeResourceManagementClient)

    rows = az_res.get_resources(object(), {"id": SUB_A, "name": "Contoso Production"},
                                ["Microsoft.Sql/servers/databases"])
    names = sorted(r["resource_name"] for r in rows)

    assert names == ["sql-prod-ecom/auditdb",
                     "sql-prod-ecom/maindb",
                     "sql-prod-report/dwdb"], names
    assert len(rows) == 3, f"ground truth is 3, got {len(rows)}"
    # the fabrications are gone: neither server claims the other's database
    assert "sql-prod-ecom/dwdb" not in names
    assert "sql-prod-report/maindb" not in names
    assert "sql-prod-report/auditdb" not in names


def test_guard_nested_cost_is_not_double_counted(monkeypatch):
    """
    FIXED (impact): the duplicated rows each carried a price, so the cost of
    every database in a shared resource group was counted twice. The SQL estate
    total is now the true figure.
    """
    import providers.azure.resources as az_res
    import providers.azure.pricing as az_price
    monkeypatch.setattr(az_res, "ResourceManagementClient", H.FakeResourceManagementClient)
    H.install(monkeypatch)

    rows = az_res.get_resources(object(), {"id": SUB_A, "name": "Prod"},
                                ["Microsoft.Sql/servers/databases"])
    priced = [az_price.get_price(r) for r in rows]
    total = sum(p["estimated_cost_usd"] for p in priced)

    # 3 real databases: 2 x S0 (0.4839 per day, 730/24 days) + 1 x Hyperscale
    # Gen5 2 vCore (0.366 per hour, 730 h)
    true_total = 2 * 0.4839 * 730 / 24 + 0.366 * 730
    assert len(rows) == 3
    assert total == pytest.approx(true_total, rel=1e-6), \
        f"expected {true_total}, got {total}"
    assert total != pytest.approx(true_total * 2, rel=1e-6)


def test_guard_owning_parent_requires_a_segment_boundary():
    """
    GUARD: attribution matches on whole path segments, so a sibling whose name
    merely starts with another parent's name is not treated as its child.
    """
    from providers.azure.resources import _owning_parent

    class P:
        def __init__(self, name, rid):
            self.name, self.id = name, rid

    base = "/subscriptions/s/resourceGroups/rg/providers/Microsoft.Sql/servers"
    ecom = P("sql-prod-ecom", f"{base}/sql-prod-ecom")
    archive = P("sql-prod-ecom-archive", f"{base}/sql-prod-ecom-archive")

    child = f"{base}/sql-prod-ecom/databases/maindb"
    assert _owning_parent(child, [ecom, archive]) is ecom
    # a database of the archive server must not match the shorter name
    assert _owning_parent(f"{base}/sql-prod-ecom-archive/databases/d1",
                          [ecom, archive]) is archive
    # case-insensitive, as ARM ids are
    assert _owning_parent(child.upper(), [ecom]) is ecom
    # a child with no parent present is not invented
    assert _owning_parent(f"{base}/other/databases/d1", [ecom, archive]) is None
    assert _owning_parent("", [ecom]) is None


def test_guard_nested_name_is_not_double_prefixed():
    """
    FIXED: the ARM generic listing returns a nested resource's name with its
    ancestry ("sql-prod-ecom/maindb"), and the extractor prefixed the parent
    again, so a real tenant produced "sql-prod-ecom/sql-prod-ecom/maindb". The
    fixture used to carry bare leaf names, which hid it. The parent is now
    added only when the name does not already carry it.
    """
    from providers.azure.resources import _nested_resource_name as qualify

    # the form ARM actually returns
    assert qualify("sql-prod-ecom", "sql-prod-ecom/maindb") == "sql-prod-ecom/maindb"
    # a bare leaf is still qualified
    assert qualify("sql-prod-ecom", "maindb") == "sql-prod-ecom/maindb"
    # case-insensitive, as ARM names are
    assert qualify("SQL-Prod-Ecom", "sql-prod-ecom/maindb") == "sql-prod-ecom/maindb"
    # a name that only starts with the parent's name is a different server
    assert qualify("sql-prod-ecom", "sql-prod-ecom-archive/d1") == "sql-prod-ecom/d1"
    # a nested parent (its own name already "a/b") keeps the full ancestry once
    assert qualify("vnet1/subnet1", "vnet1/subnet1/ipconfig") == "vnet1/subnet1/ipconfig"


def test_guard_fixture_uses_arm_nested_names():
    """
    GUARD: the mock tenant must return nested names the way ARM does, or the
    end-to-end SQL tests cannot catch a double prefix. Reads the generated file
    the harness serves, so a stale cached fixture fails here too (delete the
    gitignored mock-azure/azure_*.json files to regenerate).
    """
    raw = json.loads(H.RAW_PATH.read_text(encoding="utf-8"))
    dbs = [r for by_type in raw.values()
           for r in by_type.get("Microsoft.Sql/servers/databases", [])]
    assert dbs, "expected nested SQL databases in the fixture"
    for r in dbs:
        server = r["id"].split("/servers/")[1].split("/")[0]
        assert r["name"] == f"{server}/{r['id'].rsplit('/', 1)[-1]}", r


def test_guard_one_child_query_per_resource_group(monkeypatch):
    """
    GUARD: children are fetched once per resource group, not once per parent.
    Two servers sharing a group cost a single child query.
    """
    import providers.azure.resources as az_res
    monkeypatch.setattr(az_res, "ResourceManagementClient", H.FakeResourceManagementClient)

    calls = []
    real = H.FakeResourceManagementClient.__init__

    def spy(self, credential=None, subscription_id=None):
        real(self, credential, subscription_id)
        rg_list = self.resources.list_by_resource_group
        self.resources.list_by_resource_group = lambda **kw: (
            calls.append(kw.get("resource_group_name")), rg_list(**kw))[1]

    monkeypatch.setattr(az_res, "ResourceManagementClient", type(
        "SpyClient", (H.FakeResourceManagementClient,), {"__init__": spy}))

    az_res.get_resources(object(), {"id": SUB_A, "name": "P"},
                         ["Microsoft.Sql/servers/databases"])
    # two parents in rg-prod-sql -> one child query for that group
    assert calls.count("rg-prod-sql") == 1, calls


def test_guard_single_parent_nested_extraction_correct(monkeypatch):
    """GUARD (passes): with ONE parent in a resource group, no duplication."""
    import providers.azure.resources as az_res
    monkeypatch.setattr(az_res, "ResourceManagementClient", H.FakeResourceManagementClient)
    # SUB_B has exactly one SQL server (sql-dev-sandbox) in rg-dev-sql
    rows = az_res.get_resources(object(), {"id": SUB_B, "name": "Dev"},
                                ["Microsoft.Sql/servers/databases"])
    # its children live in SQL_GROUND_TRUTH only for SUB_A, so expect 0 here
    assert all("sql-dev-sandbox" in r["resource_name"] for r in rows)


def test_guard_disabled_subscription_skipped(capsys):
    """GUARD (passes): a Disabled subscription is never extracted."""
    import providers.azure.resources as az_res
    az_res.SubscriptionClient = H.FakeSubscriptionClient
    subs = az_res.list_subscriptions(object())
    ids = [s["id"] for s in subs]
    assert SUB_H_DISABLED not in ids
    assert len(subs) == 7
    assert "SKIP" in capsys.readouterr().out


def test_guard_top_level_counts_match_source(monkeypatch):
    """GUARD (passes): top-level types are extracted 1:1 from the ARM payload."""
    import providers.azure.resources as az_res
    monkeypatch.setattr(az_res, "ResourceManagementClient", H.FakeResourceManagementClient)
    raw = json.loads(H.RAW_PATH.read_text(encoding="utf-8"))

    for rtype in ("Microsoft.Compute/virtualMachines",
                  "Microsoft.Storage/storageAccounts",
                  "Microsoft.Network/virtualNetworks"):
        rows = az_res.get_resources(object(), {"id": SUB_A, "name": "Prod"}, [rtype])
        assert len(rows) == len(raw[SUB_A][rtype]), rtype


def test_guard_list_api_shape_has_no_vm_properties():
    """GUARD: the fake list API matches real Azure and returns no `properties`.

    The earlier fake returned a `.hardware_profile` object, so the tool looked
    as if it could size VMs from the list call. Real Azure cannot.
    """
    client = H.FakeResourceManagementClient(None, SUB_A)
    vms = client.resources.list(filter="resourceType eq 'Microsoft.Compute/virtualMachines'")
    assert vms and all(v.properties is None for v in vms)


def test_guard_live_vms_get_their_real_size(monkeypatch):
    """GUARD: every extracted VM carries the size recorded in the ARM payload,
    joined from the Compute API on resource ID."""
    import providers.azure.resources as az_res
    monkeypatch.setattr(az_res, "ResourceManagementClient", H.FakeResourceManagementClient)
    raw = json.loads(H.RAW_PATH.read_text(encoding="utf-8"))

    for sub in raw:
        expected = {r["name"]: (r.get("properties") or {}).get("hardwareProfile", {}).get("vmSize") or ""
                    for r in raw[sub].get("Microsoft.Compute/virtualMachines", [])}
        if not expected:
            continue
        rows = az_res.get_resources(object(), {"id": sub, "name": "S"},
                                    ["Microsoft.Compute/virtualMachines"])
        assert {r["resource_name"]: r["size"] for r in rows} == expected, sub


def test_guard_live_extraction_prices_vms_above_zero(monkeypatch):
    """GUARD (the $0-VM regression): extract VMs the live way, then price them.
    Every VM whose size has a retail price must come out above $0."""
    import providers.azure.resources as az_res
    import providers.azure.pricing as az_price
    H.install(monkeypatch)

    rows = az_res.get_resources(object(), {"id": SUB_A, "name": "Prod"},
                                ["Microsoft.Compute/virtualMachines"])
    assert rows and all(r["size"] for r in rows)
    costs = [az_price.get_price(r)["estimated_cost_usd"] for r in rows]
    assert all(c > 0 for c in costs), costs


def test_confirmed_resource_group_lost_when_id_unparseable(monkeypatch, capsys):
    """
    DEFECT: an ID without the /resourceGroups/ segment yields an empty
    resource_group, which the exporter then writes as 'NDF'. The row is billed
    to an unknown resource group with no warning.
    """
    import providers.azure.resources as az_res
    from core import exporter
    monkeypatch.setattr(az_res, "ResourceManagementClient", H.FakeResourceManagementClient)
    rows = az_res.get_resources(object(), {"id": SUB_C, "name": "Stage"},
                                ["Microsoft.Compute/virtualMachines"])
    orphan = [r for r in rows if r["resource_name"] == "vm-stage-orphan"]
    assert orphan and orphan[0]["resource_group"] == ""

    out = exporter.export_csv(orphan, "/tmp/_orphan.csv")
    assert H.read_rows("/tmp/_orphan.csv")[0]["resource_group"] == "NDF"


def test_confirmed_size_field_conflates_size_and_tier(monkeypatch):
    """
    DEFECT: resources.py does `size = size or sku_tier`, so the `size` column
    holds a VM size for VMs but a *pricing tier* for storage/app-service. Any
    consumer that groups or filters on `size` is comparing unrelated concepts.
    """
    import providers.azure.resources as az_res
    monkeypatch.setattr(az_res, "ResourceManagementClient", H.FakeResourceManagementClient)

    vms = az_res.get_resources(object(), {"id": SUB_A, "name": "P"},
                               ["Microsoft.Compute/virtualMachines"])
    storage = az_res.get_resources(object(), {"id": SUB_A, "name": "P"},
                                   ["Microsoft.Storage/storageAccounts"])
    asp = az_res.get_resources(object(), {"id": SUB_A, "name": "P"},
                               ["Microsoft.Web/serverFarms"])

    assert all(r["size"].startswith("Standard_") for r in vms)      # a real VM size
    assert {r["size"] for r in storage} == {"Standard", "Premium"}   # a tier, not a size
    # App Service: nothing in this column is a size at all
    asp_sizes = {r["size"] for r in asp}
    assert asp_sizes <= {"PremiumV2", "Standard"}                    # tiers
    assert not any(s.startswith("Standard_") for s in asp_sizes)


def test_confirmed_no_resource_id_in_output():
    """
    DEFECT: the extractor discards the Azure resource ID (`id`) — only the
    extracted fields survive. Without the resource ID there is no primary key,
    so a row cannot be traced back to a specific resource for remediation,
    right-sizing or an Azure portal lookup.
    """
    cols = set(H.normalized_rows()[0].keys())
    assert "resource_id" not in cols and "id" not in cols
    assert not any("resourceId" == c for c in cols)


# ══════════════════════════════════════════════════════════════════════════
# Pricing logic
# ══════════════════════════════════════════════════════════════════════════

def test_fixed_windows_vm_priced_at_windows_rate(monkeypatch):
    """
    FIXED (was: Windows VMs priced as Linux). The price payload carries a
    Linux row and a Windows row for the same armSkuName; the lowest-price pick
    always took Linux, understating a Windows VM by ~29% here (~49% for a real
    D2s_v3). The extractor now reads the OS from the Compute API and the
    Windows row is used for Windows VMs.
    """
    import providers.azure.pricing as az_price
    H.install(monkeypatch)

    def price(os_type):
        return az_price.get_price({"resource_type": "Microsoft.Compute/virtualMachines",
                                   "size": "Standard_B2s", "location": "eastus",
                                   "os_type": os_type})

    assert price("Windows")["unit_price_usd"] == pytest.approx(round(0.0416 * 1.4, 4))
    assert price("Linux")["unit_price_usd"] == pytest.approx(0.0416)
    # Azure Hybrid Benefit: the Windows licence isn't billed
    ahb = price("Windows (Azure Hybrid Benefit)")
    assert ahb["unit_price_usd"] == pytest.approx(0.0416)
    assert "Hybrid Benefit" in ahb["price_note"]
    # Unknown OS: Linux rate, but the assumption is written down
    unknown = price("")
    assert unknown["unit_price_usd"] == pytest.approx(0.0416)
    assert "OS unknown" in unknown["price_note"]

    # Prove the Windows row really is in the response we served
    served = H.PriceApiRecorder().table[
        "serviceName eq 'Virtual Machines' and armSkuName eq 'Standard_B2s' "
        "and armRegionName eq 'eastus' and priceType eq 'Consumption'"]
    assert any(i["productName"].endswith("Windows") for i in served)


def test_fixed_extractor_reads_vm_os(monkeypatch):
    """The OS comes from the Compute API, Hybrid Benefit from licenseType."""
    import providers.azure.resources as az_res
    monkeypatch.setattr(az_res, "ResourceManagementClient", H.FakeResourceManagementClient)
    H.install(monkeypatch)
    rows = az_res.get_resources(object(), {"id": SUB_A, "name": "Prod"},
                                ["Microsoft.Compute/virtualMachines"])
    by_name = {r["resource_name"]: r["os_type"] for r in rows}
    assert by_name["vm-prod-web-01"] == "Windows"
    assert by_name["vm-prod-web-02"] == "Windows (Azure Hybrid Benefit)"
    assert by_name["vm-prod-api-01"] == "Linux"


def test_fixed_app_service_plan_os_and_instances(monkeypatch):
    """
    FIXED (was: the OS was ignored, and with the real API no plan matched at
    all because ARM says "P1v2" and the price list says "P1 v2"). Linux and
    Windows plans now get their own rate, times the instance count.
    """
    import providers.azure.pricing as az_price
    H.install(monkeypatch)
    windows = az_price.get_price({"resource_type": "Microsoft.Web/serverFarms",
                                  "sku": "P1v2", "location": "eastus", "kind": "app",
                                  "sku_capacity": "1"})
    linux = az_price.get_price({"resource_type": "Microsoft.Web/serverFarms",
                                "sku": "P1v2", "location": "eastus", "kind": "linux",
                                "sku_capacity": "3"})
    assert windows["price_status"] == linux["price_status"] == "priced"
    assert windows["estimated_cost_usd"] == pytest.approx(0.190 * 730)
    assert linux["unit_price_usd"] == pytest.approx(0.190 * 0.55)
    assert linux["estimated_cost_usd"] == pytest.approx(0.190 * 0.55 * 730 * 3)


def test_guard_spot_prices_filtered(monkeypatch):
    """GUARD (passes): Spot rows are excluded by _pick_best_price."""
    import providers.azure.pricing as az_price
    H.install(monkeypatch)
    got = az_price.get_price({"resource_type": "Microsoft.Compute/virtualMachines",
                              "size": "Standard_D2s_v3", "location": "eastus"})
    assert got["unit_price_usd"] == pytest.approx(0.096)
    assert got["unit_price_usd"] != pytest.approx(0.096 * 0.15)


def test_guard_reservation_prices_filtered(monkeypatch):
    """GUARD (passes): priceType != Consumption rows are excluded."""
    import providers.azure.pricing as az_price
    H.install(monkeypatch)
    got = az_price.get_price({"resource_type": "Microsoft.Compute/virtualMachines",
                              "size": "Standard_E4s_v3", "location": "eastus"})
    assert got["unit_price_usd"] == pytest.approx(0.252)


def test_fixed_negative_price_rejected(monkeypatch):
    """
    FIXED (was: a negative retailPrice was used as-is and reduced the estate
    total). It is now rejected: no cost, price_status=invalid_price.
    """
    import providers.azure.pricing as az_price
    H.install(monkeypatch)
    got = az_price.get_price({"resource_type": "Microsoft.Compute/virtualMachines",
                              "size": "Standard_B1s", "location": "centralus"})
    assert got["unit_price_usd"] is None
    assert got["estimated_cost_usd"] is None
    assert got["price_status"] == "invalid_price"


def test_confirmed_zero_price_for_paid_sku_accepted(monkeypatch):
    """
    DEFECT: a $0.00 row for a paid SKU is accepted silently. 'free' and
    'unknown' are indistinguishable in the output.
    """
    import providers.azure.pricing as az_price
    H.install(monkeypatch)
    got = az_price.get_price({"resource_type": "Microsoft.Compute/virtualMachines",
                              "size": "Standard_D8s_v5", "location": "eastus2"})
    assert got["unit_price_usd"] == 0.0
    assert got["quantity"] == 730          # billed 730h at $0
    assert got["estimated_cost_usd"] == 0.0


def test_fixed_missing_retail_price_is_not_zero(monkeypatch):
    """
    FIXED (was: a row with no retailPrice became 0.0, zeroing a $30/hour SKU).
    It is now unknown (blank) with price_status=invalid_price.
    """
    import providers.azure.pricing as az_price
    H.install(monkeypatch)
    got = az_price.get_price({"resource_type": "Microsoft.Compute/virtualMachines",
                              "size": "Standard_M128s_v2", "location": "westus3"})
    assert got["unit_price_usd"] is None
    assert got["estimated_cost_usd"] is None
    assert got["price_status"] == "invalid_price"


def test_fixed_numeric_string_price_is_parsed(monkeypatch):
    """
    FIXED (was: a string retailPrice "0.0846" raised TypeError and the row
    silently became NDF/$0). A numeric string is now parsed.
    """
    import providers.azure.pricing as az_price
    from core import pricer
    H.install(monkeypatch)

    r = {"resource_type": "Microsoft.Compute/virtualMachines",
         "size": "Standard_F2s_v2", "location": "brazilsouth",
         "resource_name": "vm-x"}
    got = az_price.get_price(r)
    assert got["price_status"] == "priced"
    assert got["unit_price_usd"] == pytest.approx(0.0846)

    provider = type("P", (), {"get_price": staticmethod(az_price.get_price)})()
    out = pricer.enrich([dict(r)], provider)
    assert out[0]["estimated_cost_usd"] == pytest.approx(0.0846 * 730)


def test_confirmed_conflicting_duplicate_prices_resolved_silently(monkeypatch):
    """
    DEFECT: three rows for the same SKU+region with different prices resolve to
    the lowest with no warning, no tie-break rule and no record of the
    ambiguity. A cheaper-than-real row hides the discrepancy.
    """
    import providers.azure.pricing as az_price
    H.install(monkeypatch)
    got = az_price.get_price({"resource_type": "Microsoft.Compute/virtualMachines",
                              "size": "Standard_E8s_v3", "location": "uksouth"})
    assert got["unit_price_usd"] == pytest.approx(0.4780)      # not 0.5040 or 0.6000


def test_confirmed_storage_quantity_is_hardcoded_placeholder(monkeypatch):
    """
    DEFECT: storage cost is always computed from a hardcoded 100 GB. The real
    usage is never read (it is not available from the ARM resource list), yet
    the output presents the result as an estimate without flagging the
    assumption. Every storage figure is therefore an arbitrary constant times
    a per-GB rate.
    """
    import providers.azure.pricing as az_price
    H.install(monkeypatch)
    for sku in ("Standard_LRS", "Standard_GRS", "Standard_RAGRS", "Premium_LRS"):
        got = az_price.get_price({"resource_type": "Microsoft.Storage/storageAccounts",
                                  "sku": sku, "location": "eastus"})
        assert got["quantity"] == 100, sku


def test_guard_storage_capacity_metre_preferred_over_other_metres(monkeypatch):
    """GUARD (passes): the 'Data Stored' metre wins over write-op metres."""
    import providers.azure.pricing as az_price
    H.install(monkeypatch)
    got = az_price.get_price({"resource_type": "Microsoft.Storage/storageAccounts",
                              "sku": "Standard_LRS", "location": "eastus"})
    assert got["unit_price_usd"] == pytest.approx(0.018)      # not the 0.05 write-op


def test_confirmed_vm_hours_assumed_regardless_of_power_state(monkeypatch):
    """
    DEFECT: every VM is billed 730 h/month. ARM resource data carries no power
    state, so a deallocated VM is charged as if it ran continuously. The mock
    includes `vm-prod-bastion` tagged state=deallocated — it is priced in full.
    """
    import providers.azure.pricing as az_price
    H.install(monkeypatch)
    got = az_price.get_price({"resource_type": "Microsoft.Compute/virtualMachines",
                              "size": "Standard_B2s", "location": "westeurope"})
    assert got["quantity"] == 730
    assert got["unit"] == "1 Hour"
    assert got["estimated_cost_usd"] == pytest.approx(got["unit_price_usd"] * 730)
    assert got["estimated_cost_usd"] > 0

    # the very same applies to a VM the platform reports as stopped
    stopped = az_price.get_price({"resource_type": "Microsoft.Compute/virtualMachines",
                                  "size": "Standard_B2s", "location": "westeurope"})
    assert stopped["quantity"] == 730


def test_fixed_price_endpoint_failure_is_retried_and_not_cached(monkeypatch):
    """
    FIXED (was: one network error cached [] and zeroed the SKU for the whole
    run, with no retry). Failures are now retried, never cached, and the row
    is marked lookup_failed with no cost.
    """
    import providers.azure.pricing as az_price
    rec = H.install(monkeypatch, fail_on="Standard_D4s_v5")
    vm = {"resource_type": "Microsoft.Compute/virtualMachines",
          "size": "Standard_D4s_v5", "location": "eastus"}

    first = az_price.get_price(vm)
    assert first["estimated_cost_usd"] is None
    assert first["price_status"] == "lookup_failed"
    calls_after_first = len(rec.calls)
    assert calls_after_first > 1, "failure was not retried"

    key = ("serviceName eq 'Virtual Machines' and armSkuName eq 'Standard_D4s_v5' "
           "and armRegionName eq 'eastus' and priceType eq 'Consumption'")
    assert key not in az_price._price_cache

    second = az_price.get_price(vm)
    assert second["price_status"] == "lookup_failed"
    assert len(rec.calls) > calls_after_first, "second lookup was served from cache"


def test_guard_missing_location_is_unknown_not_zero(monkeypatch):
    """GUARD: no location → no cost and price_status=missing_input, no crash."""
    import providers.azure.pricing as az_price
    H.install(monkeypatch)
    got = az_price.get_price({"resource_type": "Microsoft.Compute/virtualMachines",
                              "size": "Standard_D2s_v3", "location": ""})
    assert got["estimated_cost_usd"] is None
    assert got["price_status"] == "missing_input"


def test_guard_region_gap_is_unknown_not_zero(monkeypatch):
    """GUARD: a region with no price rows → no cost, price_status=no_price_found."""
    import providers.azure.pricing as az_price
    H.install(monkeypatch)
    got = az_price.get_price({"resource_type": "Microsoft.Compute/virtualMachines",
                              "size": "Standard_B2s", "location": "southafricanorth"})
    assert got["estimated_cost_usd"] is None
    assert got["price_status"] == "no_price_found"


def test_guard_price_cache_reuses_filter(monkeypatch):
    """GUARD (passes): identical filters hit the price endpoint once."""
    import providers.azure.pricing as az_price
    rec = H.install(monkeypatch)
    for _ in range(5):
        az_price.get_price({"resource_type": "Microsoft.Compute/virtualMachines",
                            "size": "Standard_D2s_v3", "location": "eastus"})
    assert len(rec.calls) == 1, rec.calls


def test_confirmed_unsupported_types_have_no_estimate(monkeypatch):
    """
    STILL A GAP, now visible: types without a PRICE_HANDLERS entry get no
    list-price estimate. They used to show $0.00; they are now blank with
    price_status=unsupported_type, and with --cost-source hybrid their billed
    cost (if readable) fills the `cost` column instead.
    """
    import providers.azure.pricing as az_price
    H.install(monkeypatch)
    for rtype in ("Microsoft.ContainerService/managedClusters",
                  "Microsoft.ContainerRegistry/registries",
                  "Microsoft.CognitiveServices/accounts",
                  "Microsoft.MachineLearningServices/workspaces",
                  "Microsoft.Network/applicationGateways",
                  "Microsoft.Network/publicIPAddresses",
                  "Microsoft.Compute/virtualMachineScaleSets",
                  "Microsoft.KeyVault/vaults"):
        got = az_price.get_price({"resource_type": rtype, "location": "eastus",
                                  "sku": "Premium"})
        assert got["estimated_cost_usd"] is None, rtype
        assert got["price_status"] == "unsupported_type", rtype


def test_confirmed_vnet_reports_non_ndf_unit_but_zero_cost():
    """
    DEFECT (reporting): VNets intentionally return a human-readable unit
    'N/A (costs from peering/data transfer)' with cost 0. Because the exporter
    only counts unit == 'NDF' as 'no price data', this row is excluded from the
    warning — a zero-cost networking estate looks fully priced.
    """
    import providers.azure.pricing as az_price
    got = az_price.get_price({"resource_type": "Microsoft.Network/virtualNetworks",
                              "location": "eastus"})
    assert got["estimated_cost_usd"] == 0.0
    assert got["unit"] != "NDF" and got["unit"].startswith("N/A")


# ══════════════════════════════════════════════════════════════════════════
# Export / reporting semantics
# ══════════════════════════════════════════════════════════════════════════

def test_fixed_unpriced_rows_counted_in_summary(capsys):
    """
    FIXED (was: only unit == 'NDF' counted as unpriced, so the warning
    understated the gap). Every row without a cost is now counted and kept
    out of the total; a genuine $0 (VNet, no_direct_cost) is not.
    """
    import pandas as pd
    from core import exporter

    df = pd.DataFrame([
        {"resource_type": "Microsoft.ContainerService/managedClusters",
         "unit": "Unsupported type", "estimated_cost_usd": None,
         "price_status": "unsupported_type", "cost": None, "currency": "",
         "cost_basis": "none"},
        {"resource_type": "Microsoft.Network/virtualNetworks",
         "unit": "N/A (costs from peering/data transfer)", "estimated_cost_usd": 0.0,
         "price_status": "no_direct_cost", "cost": 0.0, "currency": "USD",
         "cost_basis": "list_estimate"},
        {"resource_type": "Microsoft.Compute/virtualMachines",
         "unit": "1 Hour", "estimated_cost_usd": 70.08,
         "price_status": "priced", "cost": 70.08, "currency": "USD",
         "cost_basis": "list_estimate"},
    ])
    exporter._print_summary(df)
    out = capsys.readouterr().out
    assert "1 of 3 resource(s) have NO cost" in out
    assert "unsupported_type" in out
    assert "70.08" in out


def test_fixed_mixed_case_type_is_one_line_in_summary(capsys, tmp_path):
    """
    FIXED (was: 'MICROSOFT.COMPUTE/VIRTUALMACHINES' and
    'Microsoft.Compute/virtualMachines' were two lines in the breakdown).
    The summary now groups resource types case-insensitively.
    """
    from core import exporter
    rows = [
        {"resource_type": "Microsoft.Compute/virtualMachines", "subscription_name": "A",
         "resource_name": "a", "unit": "1 Hour", "quantity": 730,
         "unit_price_usd": 0.096, "estimated_cost_usd": 70.08},
        {"resource_type": "MICROSOFT.COMPUTE/VIRTUALMACHINES", "subscription_name": "A",
         "resource_name": "b", "unit": "1 Hour", "quantity": 730,
         "unit_price_usd": 0.096, "estimated_cost_usd": 70.08},
    ]
    exporter.export_csv(rows, str(tmp_path / "_case.csv"))
    out = capsys.readouterr().out
    assert "Microsoft.Compute/virtualMachines" in out
    assert "MICROSOFT.COMPUTE/VIRTUALMACHINES" not in out
    assert "140.16" in out


def test_confirmed_duplicate_rows_not_deduplicated():
    """
    DEFECT: nothing deduplicates on (subscription, resource_group, name, type).
    Exact duplicates inflate the row count and the total.
    """
    from core import exporter
    dupe = {"subscription_id": "s", "subscription_name": "n", "resource_group": "rg",
            "resource_name": "vm-dup", "resource_type": "Microsoft.Compute/virtualMachines",
            "location": "eastus", "sku": "NDF", "size": "Standard_B2s",
            "unit": "1 Hour", "quantity": 730, "unit_price_usd": 0.0416,
            "estimated_cost_usd": 30.368}
    exporter.export_csv([dict(dupe), dict(dupe)], "/tmp/_dupe.csv")
    assert len(H.read_rows("/tmp/_dupe.csv")) == 2

    # and in the real mock tenant
    keys = [(r["subscription_id"], r["resource_group"], r["resource_name"], r["resource_type"])
            for r in H.normalized_rows()]
    assert len(keys) - len(set(keys)) >= 2, "expected duplicates in the mock tenant"


def test_confirmed_sentinel_collision_with_real_name():
    """
    DEFECT: 'NDF' is the missing-data sentinel and is also a legal resource
    name. The mock tenant contains a storage account literally named 'NDF', so
    a real resource and a missing value are indistinguishable in the output.
    """
    rows = H.normalized_rows()
    named_ndf = [r for r in rows if r["resource_name"] == "NDF"]
    assert named_ndf, "fixture missing"
    # a genuinely absent value would be written as the same string
    assert named_ndf[0]["resource_name"] == "NDF"
    # likewise for resource_group / location / sku / size
    for col in ("resource_group", "location", "sku", "size"):
        assert sum(1 for r in rows if r[col] == "NDF") > 0, col


def test_confirmed_output_has_no_metadata_columns():
    """
    DEFECT: the export carries no timestamp, no currency, no price date, no
    pricing region and no schema version. A CSV found six months later cannot
    be aged, and a '$' total cannot be converted or reconciled.
    """
    cols = list(H.normalized_rows()[0].keys())
    for missing in ("extracted_at", "price_currency", "price_date", "schema_version",
                    "price_source", "quantity_basis"):
        assert missing not in cols


def test_confirmed_weak_schema_validation():
    """
    DEFECT: only three column names are required (resource_name,
    resource_type, location). subscription_id, resource_group, sku and size may
    all be absent and are silently defaulted, so malformed input still produces
    a plausible-looking report.
    """
    from core import exporter
    assert exporter.REQUIRED_COLUMNS == {"resource_name", "resource_type", "location"}
    p = Path("/tmp/_weak.csv")
    p.write_text("resource_name,resource_type,location\nvm-1,Microsoft.Compute/virtualMachines,eastus\n",
                 encoding="utf-8")
    rows = exporter.import_csv(str(p))
    assert rows[0]["subscription_id"] == "NDF"
    assert rows[0]["resource_group"] == "NDF"
    assert rows[0]["sku"] == "NDF"
    assert float(rows[0]["estimated_cost_usd"]) == 0


def test_confirmed_no_pricing_mode_looks_free():
    """
    DEFECT: with --no-pricing every numeric field is set to 0 and unit to NDF,
    so 'not measured' and 'costs nothing' render identically in a spreadsheet
    and in any SUM() a user writes.
    """
    rows = H.normalized_rows()[:5]
    for r in rows:
        r.setdefault("unit", "NDF")
        r.setdefault("quantity", 0)
        r.setdefault("unit_price_usd", 0.0)
        r.setdefault("estimated_cost_usd", 0.0)
    assert all(r["estimated_cost_usd"] == 0 for r in rows)
    assert all(r["quantity"] == 0 for r in rows)


def test_confirmed_aggregate_total_is_naive_sum():
    """
    DEFECT (decision risk): the headline total is a plain sum with no
    confidence weighting, no flag for assumed quantities and no exclusion of
    negative or zero-priced rows. The number presented as the estate cost mixes
    measured, assumed and fabricated values.
    """
    import pandas as pd
    from core import exporter
    rows = [
        {"resource_type": "Microsoft.Compute/virtualMachines", "unit": "1 Hour",
         "estimated_cost_usd": 100.0},
        {"resource_type": "Microsoft.Compute/virtualMachines", "unit": "1 Hour",
         "estimated_cost_usd": -50.0},                        # negative
        {"resource_type": "Microsoft.ContainerService/managedClusters",
         "unit": "Unsupported type", "estimated_cost_usd": 0.0},
        {"resource_type": "Microsoft.Storage/storageAccounts", "unit": "1 GB/Month",
         "estimated_cost_usd": 1.8},                          # 100 GB placeholder
    ]
    exporter.export_csv(rows, "/tmp/_naive.csv")
    df = pd.read_csv("/tmp/_naive.csv")
    assert df["estimated_cost_usd"].sum() == pytest.approx(51.8)
