# test/test_billing.py
# ============================================================
# Option C: billed cost first, list-price estimate as fallback
#
# Covers:
#   - Cost Management Query API client: request body, paging,
#     PreTaxCost vs Cost columns, 204, 401/403, 400, 429 retry
#   - merging billed cost into the inventory by resource ID
#   - fallback to the estimate, labelled, with a reason
#   - billed items outside the inventory become their own rows
#   - CSV, summary and dashboard never add two currencies
#   - main.py exit status on throttled billing
#
# The API responses below follow the shapes in the Query - Usage
# reference (learn.microsoft.com/rest/api/cost-management/query/usage).
# They are not recordings from a live tenant.
# ============================================================

import sys
from datetime import date
from types import SimpleNamespace
from unittest.mock import MagicMock

import pandas as pd
import pytest
import requests
from openpyxl import load_workbook

from core import billing, dashboard, exporter
from providers.azure import cost_management as cm
from providers.base import BaseProvider, BillingUnavailable

SUB = "00000000-0000-0000-0000-000000000001"
VM_ID = f"/subscriptions/{SUB}/resourceGroups/RG-App/providers/Microsoft.Compute/virtualMachines/vm-1"
DB_ID = (f"/subscriptions/{SUB}/resourceGroups/rg-data/providers/Microsoft.Sql/"
         f"servers/sql-1/databases/db-1")
DISK_ID = (f"/subscriptions/{SUB}/resourcegroups/rg-app/providers/"
           f"microsoft.compute/disks/vm-1_osdisk")


# ── Fakes ──────────────────────────────────────────────────

class FakeResponse:
    def __init__(self, status=200, body=None, headers=None):
        self.status_code = status
        self._body = body
        self.headers = headers or {}

    def json(self):
        if self._body is None:
            raise ValueError("no body")
        return self._body


class FakeSession:
    """Returns queued responses in order and records each POST."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def post(self, url, params=None, headers=None, json=None, timeout=None):
        self.calls.append({"url": url, "params": params, "headers": headers, "json": json})
        r = self.responses.pop(0)
        if isinstance(r, Exception):
            raise r
        return r


def _cred(token="tok"):
    c = MagicMock()
    c.get_token.return_value = SimpleNamespace(token=token)
    return c


def _page(rows, cost_col="PreTaxCost", next_link=None, currency_col="Currency"):
    return FakeResponse(200, {"properties": {
        "columns": [{"name": cost_col, "type": "Number"},
                    {"name": "ResourceId", "type": "String"},
                    {"name": "ResourceLocation", "type": "String"},
                    {"name": currency_col, "type": "String"}],
        "rows": rows,
        "nextLink": next_link,
    }})


def _query(responses, **kw):
    session = FakeSession(responses)
    sleeps = []
    out = cm.query_billed_costs(_cred(), SUB, date(2026, 11, 1), date(2026, 11, 30),
                                session=session, sleep=sleeps.append, **kw)
    return out, session, sleeps


# ── Cost Management client ─────────────────────────────────

class TestQueryClient:

    def test_request_body_and_auth(self):
        _, session, _ = _query([_page([])])
        call = session.calls[0]
        assert call["url"].endswith(f"/subscriptions/{SUB}/providers/Microsoft.CostManagement/query")
        assert call["params"] == {"api-version": cm.API_VERSION}
        assert call["headers"]["Authorization"] == "Bearer tok"
        body = call["json"]
        assert body["type"] == "AmortizedCost"
        assert body["timeframe"] == "Custom"
        assert body["timePeriod"] == {"from": "2026-11-01T00:00:00Z",
                                      "to": "2026-11-30T23:59:59Z"}
        assert body["dataset"]["granularity"] == "None"
        assert {"type": "Dimension", "name": "ResourceId"} in body["dataset"]["grouping"]

    def test_actual_metric(self):
        _, session, _ = _query([_page([])], metric="actual")
        assert session.calls[0]["json"]["type"] == "ActualCost"

    def test_unknown_metric_rejected(self):
        with pytest.raises(ValueError):
            cm.build_query(date(2026, 1, 1), date(2026, 1, 31), "list")

    @pytest.mark.parametrize("cost_col", ["PreTaxCost", "Cost"])
    def test_columns_are_found_by_name(self, cost_col):
        out, _, _ = _query([_page([[12.5, VM_ID.lower(), "westeurope", "EUR"]],
                                  cost_col=cost_col)])
        assert out["rows"] == [{"resource_id": VM_ID.lower(), "cost": 12.5,
                                "currency": "EUR", "location": "westeurope"}]

    def test_follows_next_link_without_repeating_params(self):
        link = "https://management.azure.com/next?$skiptoken=abc"
        out, session, _ = _query([_page([[1.0, "a", "", "USD"]], next_link=link),
                                  _page([[2.0, "b", "", "USD"]])])
        assert [r["cost"] for r in out["rows"]] == [1.0, 2.0]
        assert session.calls[1]["url"] == link
        assert session.calls[1]["params"] is None

    def test_204_means_no_charges(self):
        out, _, _ = _query([FakeResponse(204)])
        assert out == {"rows": []}

    @pytest.mark.parametrize("status", [401, 403])
    def test_no_permission(self, status):
        with pytest.raises(BillingUnavailable) as e:
            _query([FakeResponse(status, {"error": {"code": "AuthorizationFailed",
                                                    "message": "nope"}})])
        assert e.value.kind == "permission"
        assert "AuthorizationFailed" in e.value.message
        assert "Cost Management Reader" in e.value.message

    def test_unsupported_offer(self):
        bad = FakeResponse(400, {"error": {"code": "SubscriptionTypeNotSupported",
                                           "message": "Sponsorship"}})
        with pytest.raises(BillingUnavailable) as e:
            _query([bad, bad])
        assert e.value.kind == "unsupported"
        assert "SubscriptionTypeNotSupported" in e.value.message

    def test_400_on_cost_retries_with_pretaxcost(self):
        bad = FakeResponse(400, {"error": {"code": "BadRequest",
                                           "message": "Invalid column Cost"}})
        out, session, _ = _query([bad, _page([[1.0, "a", "", "USD"]])])
        names = [c["json"]["dataset"]["aggregation"]["totalCost"]["name"]
                 for c in session.calls]
        assert names == ["Cost", "PreTaxCost"]
        assert out["rows"][0]["cost"] == 1.0

    def test_404_is_not_retried(self):
        with pytest.raises(BillingUnavailable) as e:
            _query([FakeResponse(404, {"error": {"code": "SubscriptionNotFound"}})])
        assert e.value.kind == "unsupported"

    def test_throttled_then_ok_waits_for_qpu_header(self):
        throttled = FakeResponse(429, {"error": {"code": "429"}}, headers={
            "x-ms-ratelimit-microsoft.costmanagement-qpu-retry-after": "7"})
        out, session, sleeps = _query([throttled, _page([[3.0, "a", "", "USD"]])])
        assert sleeps == [7.0]
        assert len(session.calls) == 2
        assert out["rows"][0]["cost"] == 3.0

    def test_backoff_is_capped(self):
        throttled = FakeResponse(429, None, headers={"Retry-After": "9999"})
        _, _, sleeps = _query([throttled, _page([])])
        assert sleeps == [cm.MAX_BACKOFF_S]

    def test_throttled_every_time_is_transient(self):
        throttled = FakeResponse(429, None, headers={"Retry-After": "1"})
        with pytest.raises(BillingUnavailable) as e:
            _query([throttled] * cm.MAX_ATTEMPTS)
        assert e.value.kind == "transient"

    def test_network_errors_are_retried_then_transient(self):
        with pytest.raises(BillingUnavailable) as e:
            _query([requests.ConnectionError("down")] * cm.MAX_ATTEMPTS)
        assert e.value.kind == "transient"

    def test_token_failure_is_permission(self):
        cred = MagicMock()
        cred.get_token.side_effect = RuntimeError("az login required")
        with pytest.raises(BillingUnavailable) as e:
            cm.query_billed_costs(cred, SUB, date(2026, 11, 1), date(2026, 11, 30),
                                  session=FakeSession([]))
        assert e.value.kind == "permission"

    def test_unexpected_columns(self):
        bad = FakeResponse(200, {"properties": {"columns": [{"name": "X", "type": "String"}],
                                                "rows": [["x"]]}})
        with pytest.raises(BillingUnavailable) as e:
            _query([bad])
        assert e.value.kind == "transient"


# ── Billing period ─────────────────────────────────────────

class TestPeriods:

    def test_last_month(self):
        assert billing.billing_period("last-month", date(2026, 12, 7)) == \
            (date(2026, 11, 1), date(2026, 11, 30))

    def test_last_month_across_new_year(self):
        assert billing.billing_period("last-month", date(2027, 1, 3)) == \
            (date(2026, 12, 1), date(2026, 12, 31))

    def test_month_to_date(self):
        assert billing.billing_period("month-to-date", date(2026, 12, 7)) == \
            (date(2026, 12, 1), date(2026, 12, 7))

    def test_unknown(self):
        with pytest.raises(ValueError):
            billing.billing_period("ytd", date(2026, 12, 7))


# ── Merging billed cost into the inventory ─────────────────

def _inv(name, rid, status="priced", estimate=70.08, sub=SUB,
         rtype="Microsoft.Compute/virtualMachines"):
    costed = status in ("priced", "no_direct_cost")
    return {
        "subscription_id": sub, "subscription_name": "Prod", "resource_group": "rg",
        "resource_name": name, "resource_type": rtype, "location": "westeurope",
        "sku": "", "size": "", "unit": "1 Hour",
        "quantity": 730 if costed else None,
        "unit_price_usd": estimate / 730 if costed else None,
        "estimated_cost_usd": estimate if costed else None,
        "price_status": status, "price_note": "" if costed else "no price found",
        "resource_id": rid, "tags": "{}",
    }


class FakeProvider(BaseProvider):
    """BaseProvider with canned billed costs per subscription."""

    def __init__(self, billed):
        self.billed = billed       # sub_id -> list of rows, or an exception
        self.calls = []

    def authenticate(self): pass
    def get_subscriptions(self): return []
    def get_resources(self, subscription_id, resource_types): return []
    def get_price(self, resource): return {}

    def get_billed_costs(self, subscription_id, start, end, metric="amortized"):
        self.calls.append((subscription_id, start, end, metric))
        result = self.billed[subscription_id]
        if isinstance(result, Exception):
            raise result
        return {"rows": result}


NOV = (date(2026, 11, 1), date(2026, 11, 30))


def _apply(rows, provider, **kw):
    return billing.apply_billed_costs(rows, provider, *NOV, **kw)


class TestApplyBilledCosts:

    def test_billed_cost_wins_and_ids_match_case_insensitively(self):
        p = FakeProvider({SUB: [{"resource_id": VM_ID.lower(), "cost": 41.2,
                                 "currency": "EUR", "location": "westeurope"}]})
        rows, stats = _apply([_inv("vm-1", VM_ID)], p)
        vm = rows[0]
        assert vm["cost"] == 41.2
        assert vm["currency"] == "EUR"
        assert vm["cost_basis"] == "amortized"
        assert vm["billing_period"] == "2026-11-01..2026-11-30"
        assert vm["estimated_cost_usd"] == 70.08      # estimate kept alongside
        assert stats["by_basis"] == {"amortized": 1}
        assert p.calls == [(SUB, *NOV, "amortized")]

    def test_does_not_mutate_input(self):
        p = FakeProvider({SUB: []})
        original = _inv("vm-1", VM_ID)
        _apply([original], p)
        assert "cost" not in original

    def test_location_split_rows_are_summed(self):
        p = FakeProvider({SUB: [
            {"resource_id": VM_ID, "cost": 10.0, "currency": "EUR", "location": "westeurope"},
            {"resource_id": VM_ID, "cost": 5.0, "currency": "EUR", "location": "unassigned"},
        ]})
        rows, _ = _apply([_inv("vm-1", VM_ID)], p)
        assert rows[0]["cost"] == 15.0

    def test_unbilled_resource_falls_back_to_estimate_with_reason(self):
        p = FakeProvider({SUB: []})
        rows, _ = _apply([_inv("vm-1", VM_ID)], p)
        vm = rows[0]
        assert vm["cost"] == 70.08
        assert vm["currency"] == "USD"
        assert vm["cost_basis"] == "list_estimate"
        assert "no billed charges" in vm["cost_note"]

    def test_unknown_estimate_and_no_bill_is_blank_not_zero(self):
        p = FakeProvider({SUB: []})
        rows, _ = _apply([_inv("aks", VM_ID, status="unsupported_type")], p)
        assert rows[0]["cost"] is None
        assert rows[0]["cost_basis"] == "none"
        assert "estimate unavailable" in rows[0]["cost_note"]

    def test_permission_denied_subscription_uses_estimates(self):
        p = FakeProvider({SUB: BillingUnavailable("permission", "HTTP 403")})
        rows, stats = _apply([_inv("vm-1", VM_ID)], p)
        assert rows[0]["cost_basis"] == "list_estimate"
        assert "permission" in rows[0]["cost_note"]
        assert stats["unavailable"][SUB][0] == "permission"
        assert stats["transient_failures"] == 0

    def test_transient_failure_is_counted(self):
        p = FakeProvider({SUB: BillingUnavailable("transient", "429")})
        _, stats = _apply([_inv("vm-1", VM_ID)], p)
        assert stats["transient_failures"] == 1

    def test_one_call_per_subscription(self):
        other = "00000000-0000-0000-0000-000000000002"
        p = FakeProvider({SUB: [], other: []})
        _apply([_inv("a", VM_ID), _inv("b", DB_ID), _inv("c", "x", sub=other)], p)
        assert sorted(c[0] for c in p.calls) == sorted([SUB, other])

    def test_rows_without_subscription_are_not_queried(self):
        p = FakeProvider({})
        rows, _ = _apply([_inv("vm-1", VM_ID, sub="NDF")], p)
        assert p.calls == []
        assert rows[0]["cost_basis"] == "list_estimate"

    def test_billed_items_outside_inventory_become_rows(self):
        p = FakeProvider({SUB: [
            {"resource_id": VM_ID, "cost": 40.0, "currency": "EUR", "location": "westeurope"},
            {"resource_id": DISK_ID, "cost": 6.0, "currency": "EUR", "location": "westeurope"},
            {"resource_id": "", "cost": 2.5, "currency": "EUR", "location": ""},
        ]})
        rows, stats = _apply([_inv("vm-1", VM_ID)], p)
        assert stats["unmatched_rows"] == 2
        disk = next(r for r in rows if r["resource_id"] == DISK_ID)
        assert disk["resource_type"] == "microsoft.compute/disks"
        assert disk["resource_name"] == "vm-1_osdisk"
        assert disk["resource_group"] == "rg-app"
        assert disk["subscription_name"] == "Prod"
        assert disk["cost"] == 6.0 and disk["cost_basis"] == "amortized"
        assert disk["estimated_cost_usd"] is None
        assert disk["price_status"] == "not_estimated"
        no_id = next(r for r in rows if r["resource_name"].startswith("(charges"))
        assert no_id["cost"] == 2.5
        assert sum(r["cost"] for r in rows) == pytest.approx(48.5)

    def test_unmatched_rows_can_be_suppressed(self):
        p = FakeProvider({SUB: [{"resource_id": DISK_ID, "cost": 6.0,
                                 "currency": "EUR", "location": ""}]})
        rows, _ = _apply([_inv("vm-1", VM_ID)], p, add_unmatched=False)
        assert len(rows) == 1

    def test_nested_ids_parse_to_nested_type(self):
        assert billing._parse_id(DB_ID) == ("rg-data", "Microsoft.Sql/servers/databases",
                                            "sql-1/db-1")

    def test_base_provider_default_is_unsupported(self):
        class NoBilling(FakeProvider):
            get_billed_costs = BaseProvider.get_billed_costs
        rows, stats = _apply([_inv("vm-1", VM_ID)], NoBilling({}))
        assert stats["unavailable"][SUB][0] == "unsupported"
        assert rows[0]["cost_basis"] == "list_estimate"


# ── CSV, summary, dashboard ────────────────────────────────

class TestSubscriptionsWithoutScannedResources:
    """
    Review finding (2026-12-08): a subscription with no row in the scanned
    types was never queried, so its whole bill was missing from the totals.
    """
    OTHER = "00000000-0000-0000-0000-0000000000bb"
    OTHER_DISK = (f"/subscriptions/{OTHER}/resourceGroups/rg-x/providers/"
                  "Microsoft.Compute/disks/data-1")

    def test_empty_subscription_is_queried_and_its_charges_listed(self):
        p = FakeProvider({SUB: [], self.OTHER: [
            {"resource_id": self.OTHER_DISK, "cost": 12.5, "currency": "EUR",
             "location": "westeurope"}]})
        rows, stats = _apply([_inv("vm-1", VM_ID)], p,
                             subscriptions=[{"id": SUB, "name": "Prod"},
                                            {"id": self.OTHER, "name": "Shared"}])
        assert {c[0] for c in p.calls} == {SUB, self.OTHER}
        disk = [r for r in rows if r["resource_id"] == self.OTHER_DISK]
        assert len(disk) == 1
        assert disk[0]["cost"] == 12.5
        assert disk[0]["subscription_name"] == "Shared"
        assert disk[0]["subscription_id"] == self.OTHER
        assert disk[0]["resource_type"] == "Microsoft.Compute/disks"
        assert stats["unmatched_rows"] == 1

    def test_case_of_ids_does_not_cause_a_second_query(self):
        p = FakeProvider({SUB: []})
        _apply([_inv("vm-1", VM_ID)], p, subscriptions=[{"id": SUB.upper(), "name": "Prod"}])
        assert len(p.calls) == 1

    def test_empty_subscription_failure_is_reported(self):
        p = FakeProvider({SUB: [], self.OTHER: BillingUnavailable("permission", "403")})
        rows, stats = _apply([_inv("vm-1", VM_ID)], p,
                             subscriptions=[{"id": SUB, "name": "Prod"},
                                            {"id": self.OTHER, "name": "Shared"}])
        assert self.OTHER in stats["unavailable"]
        assert len(rows) == 1

    def test_without_the_list_only_inventory_subscriptions_are_read(self):
        p = FakeProvider({SUB: []})
        _apply([_inv("vm-1", VM_ID)], p)
        assert [c[0] for c in p.calls] == [SUB]


def test_target_subscriptions_follows_subscription_flag():
    import main

    class P:
        def get_subscriptions(self):
            return [{"id": "AAA", "name": "a"}, {"id": "bbb", "name": "b"}]

    assert [s["id"] for s in main._target_subscriptions(P(), None)] == ["AAA", "bbb"]
    assert [s["id"] for s in main._target_subscriptions(P(), ["aaa"])] == ["AAA"]


def _mixed_rows():
    p = FakeProvider({SUB: [
        {"resource_id": VM_ID, "cost": 40.0, "currency": "EUR", "location": "westeurope"},
        {"resource_id": DISK_ID, "cost": 6.0, "currency": "EUR", "location": "westeurope"},
    ]})
    rows, _ = _apply([_inv("vm-1", VM_ID),
                      _inv("vnet", "/subscriptions/x/vnet", estimate=12.0),
                      _inv("aks", "/subscriptions/x/aks", status="unsupported_type")], p)
    return rows


class TestOutputs:

    def test_csv_has_cost_of_record_columns_and_blank_unknowns(self, tmp_path):
        out = tmp_path / "o.csv"
        exporter.export_csv(_mixed_rows(), str(out))
        df = pd.read_csv(out, encoding="utf-8-sig", keep_default_na=False)
        for col in ("cost", "currency", "cost_basis", "cost_note", "billing_period"):
            assert col in df.columns
        aks = df[df["resource_name"] == "aks"].iloc[0]
        assert aks["cost"] == ""                      # unknown, not 0
        assert aks["cost_basis"] == "none"

    def test_summary_never_adds_currencies(self, tmp_path, capsys):
        exporter.export_csv(_mixed_rows(), str(tmp_path / "o.csv"))
        out = capsys.readouterr().out
        assert "COST SUMMARY — EUR" in out
        assert "46.00 EUR" in out                     # 40 + 6, not + 12 USD
        assert "another currency" in out
        assert "12.00" in out                         # the USD row is listed apart
        assert "lower bound" in out

    def test_estimate_only_rows_get_a_cost_of_record(self, tmp_path):
        out = tmp_path / "o.csv"
        exporter.export_csv([_inv("vm-1", VM_ID)], str(out))
        df = pd.read_csv(out, encoding="utf-8-sig", keep_default_na=False)
        assert df.loc[0, "cost"] == 70.08
        assert df.loc[0, "cost_basis"] == "list_estimate"
        assert df.loc[0, "currency"] == "USD"

    def test_csv_round_trip_keeps_blank_cost_blank(self, tmp_path):
        out = tmp_path / "o.csv"
        exporter.export_csv(_mixed_rows(), str(out))
        rows = exporter.import_csv(str(out))
        aks = next(r for r in rows if r["resource_name"] == "aks")
        assert aks["cost"] is None

    def test_dashboard_uses_billed_currency(self, tmp_path):
        csv, xlsx = tmp_path / "o.csv", tmp_path / "d.xlsx"
        exporter.export_csv(_mixed_rows(), str(csv))
        dashboard.generate(str(csv), str(xlsx))
        ws = load_workbook(xlsx)["Summary"]
        assert "EUR" in ws["B4"].value
        assert ws["B5"].value == pytest.approx(46.0)
        assert "EUR" in ws["B5"].number_format
        raw = load_workbook(xlsx)["Raw Data"]
        headers = [c.value for c in raw[1]]
        assert "Cost Basis" in headers

    def test_dashboard_on_old_csv_still_uses_estimates(self, tmp_path):
        csv, xlsx = tmp_path / "old.csv", tmp_path / "d.xlsx"
        pd.DataFrame([{k: v for k, v in _inv("vm-1", VM_ID).items()}]).to_csv(csv, index=False)
        dashboard.generate(str(csv), str(xlsx))
        ws = load_workbook(xlsx)["Summary"]
        assert ws["B5"].value == pytest.approx(70.08)
        assert ws["B5"].number_format == "$#,##0.00"
        headers = [c.value for c in load_workbook(xlsx)["Raw Data"][1]]
        assert "Cost Basis" not in headers


# ── main.py wiring ─────────────────────────────────────────

class TestMain:

    def _run(self, monkeypatch, tmp_path, billed, extra_args=()):
        import main
        csv_in = tmp_path / "in.csv"
        pd.DataFrame([_inv("vm-1", VM_ID)]).to_csv(csv_in, index=False)

        provider = FakeProvider(billed)
        provider.get_price = lambda r: {"unit": "1 Hour", "quantity": 730,
                                        "unit_price_usd": 0.096,
                                        "estimated_cost_usd": 70.08,
                                        "price_status": "priced", "price_note": ""}
        monkeypatch.setattr(main, "_get_provider_registry",
                            lambda: {"azure": lambda: provider})
        out = tmp_path / "out.csv"
        monkeypatch.setattr(sys, "argv", ["main.py", "--provider", "azure",
                                          "--input", str(csv_in), "--output", str(out),
                                          *extra_args])
        code = 0
        try:
            main.main()
        except SystemExit as e:
            code = e.code or 0
        return code, pd.read_csv(out, encoding="utf-8-sig", keep_default_na=False), provider

    def test_hybrid_is_default(self, monkeypatch, tmp_path):
        code, df, p = self._run(monkeypatch, tmp_path, {SUB: [
            {"resource_id": VM_ID, "cost": 41.0, "currency": "EUR", "location": ""},
            {"resource_id": DISK_ID, "cost": 6.0, "currency": "EUR", "location": ""}]})
        assert code == 0
        assert df.loc[0, "cost_basis"] == "amortized"
        assert len(df) == 1                # --input keeps the file's own rows
        assert p.calls[0][3] == "amortized"

    def test_estimate_only_makes_no_billing_calls(self, monkeypatch, tmp_path):
        code, df, p = self._run(monkeypatch, tmp_path, {},
                                ["--cost-source", "estimate"])
        assert code == 0
        assert p.calls == []
        assert df.loc[0, "cost_basis"] == "list_estimate"

    def test_throttled_billing_exits_2(self, monkeypatch, tmp_path):
        code, df, _ = self._run(monkeypatch, tmp_path,
                                {SUB: BillingUnavailable("transient", "429")})
        assert code == 2
        assert df.loc[0, "cost_basis"] == "list_estimate"

    def test_no_permission_is_not_an_error_exit(self, monkeypatch, tmp_path):
        code, _, _ = self._run(monkeypatch, tmp_path,
                               {SUB: BillingUnavailable("permission", "403")})
        assert code == 0
