# test/test_price_failures.py
# ============================================================
# A price we couldn't get must never be reported as $0.
#
# Covers:
#   - retries with backoff on transient Retail Prices API errors
#   - failed lookups are not cached; successful ones are
#   - circuit breaker stops hammering a dead API
#   - every unpriced row carries a price_status and blank cost
#   - exporter / summary keep unpriced rows out of the total
#   - resource ID and tags survive to the CSV
# ============================================================

import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest
import requests

from core import exporter, pricer
from providers.azure import pricing, resources

VM = {
    "resource_type": "Microsoft.Compute/virtualMachines",
    "resource_name": "vm-1",
    "size": "Standard_D2s_v3",
    "location": "eastus",
}


def _resp(status=200, items=None, next_link=None, headers=None):
    r = MagicMock()
    r.status_code = status
    r.headers = headers or {}
    r.json.return_value = {"Items": items or [], "NextPageLink": next_link}
    if status >= 400:
        r.raise_for_status.side_effect = requests.HTTPError(f"{status} error")
    else:
        r.raise_for_status.return_value = None
    return r


GOOD = [{"priceType": "Consumption", "skuName": "D2s v3",
         "retailPrice": 0.096, "unitOfMeasure": "1 Hour"}]


@pytest.fixture
def sleeps(monkeypatch):
    calls = []
    monkeypatch.setattr(pricing, "_sleep", calls.append)
    return calls


# ── Retries ────────────────────────────────────────────────

class TestRetries:

    def test_retries_transient_5xx_then_prices(self, sleeps):
        with patch("requests.get", side_effect=[_resp(503), _resp(502), _resp(items=GOOD)]) as g:
            result = pricing.get_price(VM)
        assert g.call_count == 3
        assert len(sleeps) == 2
        assert result["price_status"] == pricing.STATUS_PRICED
        assert result["estimated_cost_usd"] == pytest.approx(0.096 * 730)

    def test_retries_connection_errors_and_timeouts(self, sleeps):
        effects = [requests.ConnectionError("reset"), requests.Timeout("slow"), _resp(items=GOOD)]
        with patch("requests.get", side_effect=effects) as g:
            result = pricing.get_price(VM)
        assert g.call_count == 3
        assert result["price_status"] == pricing.STATUS_PRICED

    def test_backoff_grows(self, sleeps, monkeypatch):
        monkeypatch.setattr(pricing.random, "random", lambda: 1.0)  # no jitter
        with patch("requests.get", return_value=_resp(503)):
            pricing.get_price(VM)
        assert sleeps == [1.0, 2.0, 4.0]

    def test_honours_retry_after_with_cap(self, sleeps):
        with patch("requests.get", side_effect=[
            _resp(429, headers={"Retry-After": "7"}),
            _resp(429, headers={"Retry-After": "99999"}),
            _resp(items=GOOD),
        ]):
            pricing.get_price(VM)
        assert sleeps == [7.0, pricing.BACKOFF_MAX_S]

    def test_does_not_retry_bad_request(self, sleeps):
        with patch("requests.get", return_value=_resp(400)) as g:
            result = pricing.get_price(VM)
        assert g.call_count == 1
        assert sleeps == []
        assert result["price_status"] == pricing.STATUS_LOOKUP_FAILED

    def test_gives_up_after_max_attempts(self, sleeps):
        with patch("requests.get", return_value=_resp(503)) as g:
            result = pricing.get_price(VM)
        assert g.call_count == pricing.MAX_ATTEMPTS
        assert result["price_status"] == pricing.STATUS_LOOKUP_FAILED
        assert result["estimated_cost_usd"] is None
        assert result["unit_price_usd"] is None
        assert "503" in result["price_note"]
        assert pricing.lookup_failure_count() == 1


# ── Caching ────────────────────────────────────────────────

class TestCaching:

    def test_failure_is_not_cached(self, sleeps):
        """Regression for mock-azure REPORT 4.3: one blip zeroed a SKU for the run."""
        with patch("requests.get", return_value=_resp(503)):
            first = pricing.get_price(VM)
        with patch("requests.get", return_value=_resp(items=GOOD)) as g:
            second = pricing.get_price(VM)
        assert first["price_status"] == pricing.STATUS_LOOKUP_FAILED
        assert g.call_count == 1                       # it asked again
        assert second["price_status"] == pricing.STATUS_PRICED

    def test_partial_pagination_failure_discards_everything(self, sleeps):
        page1 = _resp(items=GOOD, next_link="https://prices.azure.com/next")
        with patch("requests.get", side_effect=[page1] + [_resp(503)] * pricing.MAX_ATTEMPTS):
            result = pricing.get_price(VM)
        assert result["price_status"] == pricing.STATUS_LOOKUP_FAILED
        assert pricing._price_cache == {}

    def test_success_is_cached(self):
        with patch("requests.get", return_value=_resp(items=GOOD)) as g:
            pricing.get_price(VM)
            pricing.get_price(VM)
        assert g.call_count == 1

    def test_genuinely_empty_result_is_cached_and_marked(self):
        with patch("requests.get", return_value=_resp(items=[])) as g:
            a = pricing.get_price(VM)
            b = pricing.get_price(VM)
        assert g.call_count == 1
        assert a["price_status"] == b["price_status"] == pricing.STATUS_NO_MATCH
        assert a["estimated_cost_usd"] is None


# ── Circuit breaker ────────────────────────────────────────

class TestCircuitBreaker:

    def _vm(self, i):
        return {**VM, "size": f"Standard_D{i}s_v3"}   # distinct filter each time

    def test_opens_after_threshold_and_stops_calling(self, sleeps):
        with patch("requests.get", return_value=_resp(503)) as g:
            for i in range(pricing.CIRCUIT_BREAKER_THRESHOLD):
                pricing.get_price(self._vm(i))
            calls = g.call_count
            later = pricing.get_price(self._vm(99))
        assert g.call_count == calls                   # no new request
        assert later["price_status"] == pricing.STATUS_LOOKUP_FAILED
        assert "skipped" in later["price_note"]
        assert pricing.lookup_failure_count() == pricing.CIRCUIT_BREAKER_THRESHOLD + 1

    def test_success_resets_the_streak(self, sleeps):
        n = pricing.CIRCUIT_BREAKER_THRESHOLD - 1
        with patch("requests.get", return_value=_resp(503)):
            for i in range(n):
                pricing.get_price(self._vm(i))
        with patch("requests.get", return_value=_resp(items=GOOD)):
            pricing.get_price(self._vm(50))
        assert pricing._consecutive_failures == 0
        with patch("requests.get", return_value=_resp(503)):
            for i in range(n):
                pricing.get_price(self._vm(100 + i))
        # 2n failures in total, but never threshold in a row
        assert not pricing._circuit_open()


# ── Price validation ───────────────────────────────────────

class TestPriceValidation:

    @pytest.mark.parametrize("bad", [None, "n/a", -1.25, float("nan"), True])
    def test_unusable_price_is_marked_invalid(self, bad):
        items = [{"priceType": "Consumption", "skuName": "x", "retailPrice": bad}]
        with patch("requests.get", return_value=_resp(items=items)):
            result = pricing.get_price(VM)
        assert result["price_status"] == pricing.STATUS_INVALID_PRICE
        assert result["estimated_cost_usd"] is None

    def test_missing_retail_price_key_is_invalid_not_zero(self):
        items = [{"priceType": "Consumption", "skuName": "x"}]
        with patch("requests.get", return_value=_resp(items=items)):
            result = pricing.get_price(VM)
        assert result["price_status"] == pricing.STATUS_INVALID_PRICE

    def test_numeric_string_price_is_accepted(self):
        items = [{"priceType": "Consumption", "skuName": "x", "retailPrice": "0.0846"}]
        with patch("requests.get", return_value=_resp(items=items)):
            result = pricing.get_price(VM)
        assert result["price_status"] == pricing.STATUS_PRICED
        assert result["unit_price_usd"] == pytest.approx(0.0846)

    def test_bad_rows_skipped_when_a_good_row_exists(self):
        items = [
            {"priceType": "Consumption", "skuName": "x", "retailPrice": -5},
            {"priceType": "Consumption", "skuName": "x", "retailPrice": 0.2},
        ]
        with patch("requests.get", return_value=_resp(items=items)):
            result = pricing.get_price(VM)
        assert result["unit_price_usd"] == 0.2


# ── Pricer ─────────────────────────────────────────────────

class _Provider:
    def __init__(self, fn):
        self.get_price = fn


class TestPricerStatus:

    def test_exception_becomes_error_with_blank_cost(self):
        def boom(_):
            raise TypeError("type str doesn't define __round__")
        [row] = pricer.enrich([dict(VM)], _Provider(boom))
        assert row["price_status"] == "error"
        assert row["estimated_cost_usd"] is None
        assert "TypeError" in row["price_note"]

    def test_unpriced_status_forces_blank_even_if_provider_says_zero(self):
        [row] = pricer.enrich([dict(VM)], _Provider(lambda r: {
            "unit": "1 Hour", "quantity": 730, "unit_price_usd": 0.0,
            "estimated_cost_usd": 0.0, "price_status": "lookup_failed"}))
        assert row["estimated_cost_usd"] is None
        assert row["quantity"] is None

    def test_legacy_provider_without_status_counts_as_priced(self):
        [row] = pricer.enrich([dict(VM)], _Provider(lambda r: {
            "unit": "1 Hour", "quantity": 730, "unit_price_usd": 0.1,
            "estimated_cost_usd": 73.0}))
        assert row["price_status"] == "priced"
        assert row["estimated_cost_usd"] == 73.0

    def test_summary_line_counts_unpriced(self, capsys):
        rows = [dict(VM), {**VM, "resource_type": "Microsoft.ContainerService/managedClusters"}]
        with patch("requests.get", return_value=_resp(items=GOOD)):
            pricer.enrich(rows, _Provider(pricing.get_price))
        out = capsys.readouterr().out
        assert "Costed: 1" in out and "Unpriced: 1" in out and "unsupported_type: 1" in out


# ── Exporter ───────────────────────────────────────────────

def _row(name, status, cost, rtype="Microsoft.Compute/virtualMachines"):
    costed = status in ("priced", "no_direct_cost")
    return {
        "subscription_id": "s", "subscription_name": "Sub", "resource_group": "rg",
        "resource_name": name, "resource_type": rtype, "location": "eastus",
        "sku": "", "size": "", "unit": "1 Hour",
        "quantity": 730 if costed else None,
        "unit_price_usd": (cost / 730) if costed else None,
        "estimated_cost_usd": cost if costed else None,
        "price_status": status, "price_note": "" if costed else "why",
        "resource_id": f"/subscriptions/s/resourceGroups/rg/providers/x/{name}",
        "tags": json.dumps({"costCenter": "cc-1"}),
    }


class TestExporter:

    def test_unpriced_cost_is_blank_in_csv_not_zero(self, tmp_path):
        out = tmp_path / "o.csv"
        exporter.export_csv([_row("a", "priced", 73.0),
                             _row("b", "lookup_failed", None),
                             _row("v", "no_direct_cost", 0.0)], str(out))
        df = pd.read_csv(out, encoding="utf-8-sig", keep_default_na=False)
        by = df.set_index("resource_name")
        assert by.loc["b", "estimated_cost_usd"] == ""
        assert by.loc["b", "unit_price_usd"] == ""
        assert by.loc["b", "price_status"] == "lookup_failed"
        assert float(by.loc["v", "estimated_cost_usd"]) == 0.0   # real zero stays 0
        assert float(by.loc["a", "estimated_cost_usd"]) == 73.0

    def test_resource_id_and_tags_are_exported(self, tmp_path):
        out = tmp_path / "o.csv"
        exporter.export_csv([_row("a", "priced", 1.0)], str(out))
        df = pd.read_csv(out, encoding="utf-8-sig", dtype=str)
        assert df.loc[0, "resource_id"].endswith("/a")
        assert json.loads(df.loc[0, "tags"]) == {"costCenter": "cc-1"}

    def test_summary_total_excludes_unpriced_and_says_so(self, tmp_path, capsys):
        exporter.export_csv([_row("a", "priced", 73.0),
                             _row("b", "lookup_failed", None),
                             _row("c", "unsupported_type", None,
                                  "Microsoft.ContainerService/managedClusters")],
                            str(tmp_path / "o.csv"))
        out = capsys.readouterr().out
        assert "lower bound" in out
        assert "73.00" in out
        assert "2 of 3 resource(s) have NO cost" in out
        assert "NO COST: 1 row(s)" in out

    def test_legacy_rows_without_status_keep_their_numbers(self, tmp_path):
        out = tmp_path / "o.csv"
        legacy = {k: v for k, v in _row("a", "priced", 0.0).items()
                  if k not in ("price_status", "price_note")}
        exporter.export_csv([legacy], str(out))
        df = pd.read_csv(out, encoding="utf-8-sig")
        assert df.loc[0, "estimated_cost_usd"] == 0.0

    def test_import_round_trip_keeps_blank_cost_blank(self, tmp_path):
        out = tmp_path / "o.csv"
        exporter.export_csv([_row("b", "lookup_failed", None)], str(out))
        [row] = exporter.import_csv(str(out))
        assert row["estimated_cost_usd"] is None
        assert row["price_status"] == "lookup_failed"

    def test_add_tag_columns_is_case_insensitive(self):
        rows = [{"tags": json.dumps({"CostCenter": "cc-9", "Owner": "ana"})},
                {"tags": "{}"}, {"tags": "not json"}, {}]
        exporter.add_tag_columns(rows, ["costcenter", "owner"])
        assert rows[0]["tag:costcenter"] == "cc-9"
        assert rows[0]["tag:owner"] == "ana"
        assert all(r["tag:costcenter"] == "" for r in rows[1:])


# ── Extraction keeps ID and tags ───────────────────────────

class TestExtractionKeepsAttribution:

    def _res(self, name, tags):
        return SimpleNamespace(
            id=f"/subscriptions/s/resourceGroups/rg-a/providers/Microsoft.Storage/storageAccounts/{name}",
            name=name, location="eastus", tags=tags,
            sku=SimpleNamespace(name="Standard_LRS", tier="Standard"),
            properties=None,
        )

    def test_top_level_rows_have_id_and_tags(self):
        client = MagicMock()
        client.resources.list.return_value = [self._res("st1", {"owner": "ana", "env": "prod"}),
                                              self._res("st2", None)]
        rows = resources._list_top_level_resources(
            client, "s", "Sub", "Microsoft.Storage/storageAccounts")
        assert rows[0]["resource_id"].endswith("/storageAccounts/st1")
        assert json.loads(rows[0]["tags"]) == {"env": "prod", "owner": "ana"}
        assert rows[1]["tags"] == "{}"

    def test_nested_rows_have_child_id_and_tags(self):
        parent = SimpleNamespace(id="/subscriptions/s/resourceGroups/rg-a/providers/Microsoft.Sql/servers/srv",
                                 name="srv", location="eastus")
        child = SimpleNamespace(id=parent.id + "/databases/db1", name="db1", location="eastus",
                                tags={"costCenter": "cc-2"}, sku=None)
        client = MagicMock()
        client.resources.list.return_value = [parent]
        client.resources.list_by_resource_group.return_value = [child]
        rows = resources._list_nested_resources(client, "s", "Sub", "Microsoft.Sql/servers/databases")
        assert rows[0]["resource_id"].endswith("/databases/db1")
        assert json.loads(rows[0]["tags"]) == {"costCenter": "cc-2"}


# ── CLI exit status ────────────────────────────────────────

class TestMainExitStatus:

    def _run(self, monkeypatch, tmp_path, get_side_effect):
        import main
        src = tmp_path / "in.csv"
        pd.DataFrame([{k: VM[k] for k in ("resource_name", "resource_type", "location", "size")}]
                     ).to_csv(src, index=False)
        out = tmp_path / "out.csv"
        monkeypatch.setattr("sys.argv", ["main.py", "--provider", "azure",
                                         "--input", str(src), "--output", str(out)])
        monkeypatch.setattr("providers.azure.provider.AzureProvider.authenticate", lambda self: None)
        monkeypatch.setattr(pricing, "_sleep", lambda s: None)
        with patch("requests.get", side_effect=get_side_effect):
            try:
                main.main()
                code = 0
            except SystemExit as e:
                code = e.code
        return code, pd.read_csv(out, encoding="utf-8-sig", keep_default_na=False)

    def test_failed_lookups_write_csv_then_exit_2(self, monkeypatch, tmp_path):
        code, df = self._run(monkeypatch, tmp_path, lambda *a, **k: _resp(503))
        assert code == 2
        assert df.loc[0, "price_status"] == "lookup_failed"
        assert df.loc[0, "estimated_cost_usd"] == ""

    def test_clean_run_exits_0(self, monkeypatch, tmp_path):
        code, df = self._run(monkeypatch, tmp_path, lambda *a, **k: _resp(items=GOOD))
        assert code == 0
        assert df.loc[0, "price_status"] == "priced"
