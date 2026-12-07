# providers/base.py
# ============================================================
# Abstract Base Provider
# ============================================================
# This class defines the interface that ALL cloud providers
# must implement. By enforcing this contract, we ensure that
# the core logic (extractor, pricer, exporter) never needs to
# know which provider it is talking to.
#
# To add a new provider (e.g. AWS, GCP):
#   1. Create a new folder under providers/ (e.g. providers/aws/)
#   2. Create a class that inherits from BaseProvider
#   3. Implement all abstract methods below
# ============================================================

from abc import ABC, abstractmethod
from datetime import date
from typing import List, Dict, Any


class BillingUnavailable(Exception):
    """
    Raised by get_billed_costs() when billed cost data cannot be read
    for a subscription. The caller falls back to list-price estimates.

    kind is one of:
        "permission"  - the identity may not read cost data (401/403),
                        or the billing account hides charges from it
        "unsupported" - the offer/agreement has no cost data (e.g.
                        classic CSP, sponsorship) or the provider has
                        no billing integration
        "transient"   - throttled or a server/network error that
                        persisted after retries; a re-run may succeed
    """

    def __init__(self, kind: str, message: str):
        super().__init__(message)
        self.kind = kind
        self.message = message


class BaseProvider(ABC):
    """
    Abstract base class for all cloud providers.
    Every provider must implement authenticate(), get_subscriptions(),
    get_resources(), and get_price().
    """

    @abstractmethod
    def authenticate(self) -> None:
        """
        Authenticate with the cloud provider.
        For CLI-based auth (e.g. az login / aws configure), this method
        should set up the credential object used by subsequent calls.
        """
        pass

    @abstractmethod
    def get_subscriptions(self) -> List[Dict[str, str]]:
        """
        Return a list of all accessible subscriptions/accounts/projects.

        Expected return format (list of dicts):
        [
            {"id": "<subscription_id>", "name": "<subscription_name>"},
            ...
        ]
        """
        pass

    @abstractmethod
    def get_resources(
        self,
        subscription_id: str,
        resource_types: List[str]
    ) -> List[Dict[str, Any]]:
        """
        Extract all resources of the specified types from a given subscription.

        Args:
            subscription_id: The subscription/account to query.
            resource_types:  List of resource type strings from resources.yaml.

        Expected return format (list of dicts), one entry per resource:
        [
            {
                "subscription_id":   str,
                "subscription_name": str,
                "resource_group":    str,
                "resource_name":     str,
                "resource_type":     str,
                "location":          str,
                "sku":               str,   # SKU/tier if available
                "size":              str,   # VM size, storage tier, etc.
                "resource_id":       str,   # full provider resource ID
                "tags":              str,   # JSON object of tags, "{}" if none
            },
            ...
        ]
        """
        pass

    @abstractmethod
    def get_price(
        self,
        resource: Dict[str, Any]
    ) -> Dict[str, Any]:
        """
        Look up the retail price for a single resource.

        Args:
            resource: A resource dict as returned by get_resources().

        Expected return format:
        {
            "unit":               str,   # e.g. "1 Hour", "1 GB/Month"
            "quantity":           float, # estimated quantity consumed
            "unit_price_usd":     float, # retail price per unit
            "estimated_cost_usd": float, # unit_price * quantity
            "price_status":       str,   # "priced", "no_direct_cost", or
                                         # why it is unpriced
            "price_note":         str,   # human-readable reason
        }
        When the price is unknown, the three numeric fields are None
        (never 0) and price_status explains why.
        """
        pass

    def get_billed_costs(
        self,
        subscription_id: str,
        start: date,
        end: date,
        metric: str = "amortized",
    ) -> Dict[str, Any]:
        """
        Return what was actually billed per resource for [start, end].

        Not abstract: providers without a billing integration inherit
        this default, which makes every caller fall back to estimates.

        Args:
            subscription_id: The subscription/account to query.
            start, end:      Inclusive date range.
            metric:          "amortized" (reservation and savings plan
                             purchases spread over the resources that
                             used them) or "actual" (as invoiced).

        Expected return format:
        {
            "rows": [
                {"resource_id": str,      # as returned by the provider
                 "cost":        float,
                 "currency":    str,      # billing currency, e.g. "EUR"
                 "location":    str},     # may be ""
                ...
            ],
        }

        Raises:
            BillingUnavailable: when no billed data can be read.
        """
        raise BillingUnavailable(
            "unsupported",
            f"{type(self).__name__} has no billed-cost integration",
        )
