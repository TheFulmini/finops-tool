"""Follow-ups from the 2026-12-08 code review: OData quoting and
reading the subscription list once per run."""

from providers.azure import pricing
from providers.azure import provider as provider_mod


def test_odata_literal_doubles_embedded_quotes():
    assert pricing._q("eastus") == "'eastus'"
    assert pricing._q("O'Brien") == "'O''Brien'"
    assert pricing._q("x' or 1 eq 1 or 'y") == "'x'' or 1 eq 1 or ''y'"


def test_quote_in_csv_value_stays_inside_the_filter(monkeypatch):
    seen = []
    monkeypatch.setattr(pricing, "_fetch_prices", lambda f: seen.append(f) or [])
    pricing.get_price({"resource_type": "Microsoft.Compute/virtualMachines",
                       "size": "Standard_D2s_v3", "location": "east'us"})
    assert "armRegionName eq 'east''us'" in seen[0]


def test_subscriptions_listed_once_per_run(monkeypatch):
    calls = []

    def fake_list(cred):
        calls.append(cred)
        return [{"id": "AAA", "name": "Prod"}, {"id": "bbb", "name": "Dev"}]

    monkeypatch.setattr(provider_mod.azure_resources, "list_subscriptions", fake_list)
    monkeypatch.setattr(provider_mod.azure_resources, "get_resources",
                        lambda cred, sub, types: [sub])
    p = provider_mod.AzureProvider()
    p._credential = object()

    p.get_subscriptions()
    got = [p.get_resources(s, ["t"])[0] for s in ("aaa", "bbb", "ccc")]

    assert len(calls) == 1
    assert [g["name"] for g in got] == ["Prod", "Dev", "ccc"]
