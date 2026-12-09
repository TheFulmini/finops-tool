# providers/azure/resources.py
# ============================================================
# Azure Resource Extractor
# ============================================================
# Connects to each accessible subscription and lists all
# resources that match the types defined in resources.yaml.
#
# For each resource we extract:
#   - Identity fields  (subscription, resource group, name, type, location)
#   - Sizing fields    (SKU name, SKU tier, VM size) where available
#
# Note on VM sizes:
#   The generic resources list API returns identity, SKU and tags
#   only: it never returns `properties` (its $expand accepts just
#   createdTime, changedTime and provisioningState). A VM's size
#   lives in properties.hardwareProfile.vmSize, so we read it from
#   the Compute API (virtual_machines.list_all) and join on the
#   resource ID. Without this every VM is priced at $0.
#
# Note on nested resource types:
#   Types like Microsoft.Sql/servers/databases have two segments
#   after the namespace (servers AND databases). The generic
#   resources list API does NOT return these — we detect them
#   and use a dedicated sub-resource query instead.
# ============================================================

import json
from typing import List, Dict, Any

from azure.mgmt.compute import ComputeManagementClient
from azure.mgmt.resource.resources import ResourceManagementClient
from azure.mgmt.subscription import SubscriptionClient
from azure.core.exceptions import HttpResponseError

from core.console import header, success, warn, info, dim


VM_TYPE = "Microsoft.Compute/virtualMachines"


# ── Helpers ────────────────────────────────────────────────

def _is_nested_type(resource_type: str) -> bool:
    """
    Return True if the resource type string has more than one
    segment after the namespace, e.g.:
        Microsoft.Sql/servers/databases   → True  (nested)
        Microsoft.Compute/virtualMachines → False (top-level)
    """
    # Split on '/' and count segments after the namespace prefix
    parts = resource_type.split("/")
    # parts[0] = "Microsoft.Sql", parts[1] = "servers", parts[2] = "databases"
    return len(parts) > 2


def _safe_sku(resource) -> tuple:
    """
    Safely extract SKU name and tier from a resource object.
    Many resource types have no SKU block — we return empty
    strings rather than crashing.
    """
    sku_name = ""
    sku_tier = ""
    if resource.sku:
        sku_name = resource.sku.name or ""
        sku_tier = resource.sku.tier or ""
    return sku_name, sku_tier


def _safe_size(resource) -> str:
    """
    Extract a VM size from a resource's `properties`, if it carries one.

    The SDK deserialises GenericResource.properties as a plain dict in the
    raw ARM camelCase shape, i.e. {"hardwareProfile": {"vmSize": "..."}}.
    Compute SDK models expose an object with `.hardware_profile.vm_size`
    instead. Both shapes are accepted.

    Note: resources.list() never populates `properties`, so for listed VMs
    this returns "" and the size comes from _list_vm_sizes() instead.
    Returns "" for anything without a hardware profile.
    """
    props = getattr(resource, "properties", None)
    if not props:
        return ""

    if isinstance(props, dict):
        hw = props.get("hardwareProfile") or props.get("hardware_profile")
        if isinstance(hw, dict):
            return hw.get("vmSize") or hw.get("vm_size") or ""
        return ""

    hw = getattr(props, "hardware_profile", None)
    size = getattr(hw, "vm_size", None) if hw is not None else None
    return size if isinstance(size, str) else ""


def _list_vm_details(credential, subscription_id: str) -> Dict[str, Dict[str, str]]:
    """
    Return {lower-cased VM resource ID: {"size": ..., "os_type": ...}} for
    every VM in a subscription.

    Uses the Compute API's virtual_machines.list_all(), one paged call per
    subscription, because the generic resource list does not return VM
    properties. Needs only Reader on the subscription.

    os_type is "Windows", "Linux", "Windows (Azure Hybrid Benefit)" when the
    VM's licenseType says the Windows licence is brought by the customer,
    or "" when unknown. Windows pay-as-you-go rates include the licence and
    are often about double the Linux rate, so pricing needs it.

    On failure it warns and returns {}: the VMs are still listed, but with
    no size, and get_resources() reports how many could not be sized.
    """
    details: Dict[str, Dict[str, str]] = {}
    try:
        compute = ComputeManagementClient(credential, subscription_id)
        for vm in compute.virtual_machines.list_all():
            hw = getattr(vm, "hardware_profile", None)
            size = getattr(hw, "vm_size", None) if hw is not None else None
            # vm_size is a str; older SDKs typed it as a str-Enum
            size = getattr(size, "value", size)
            if vm.id and size:
                details[vm.id.lower()] = {"size": str(size), "os_type": _vm_os_type(vm)}
    except HttpResponseError as e:
        warn(f"  [WARN] Could not read VM sizes from the Compute API: {e.message}")
    return details


def _vm_os_type(vm) -> str:
    """OS of a Compute VM model, as used for pricing (see _list_vm_details)."""
    storage = getattr(vm, "storage_profile", None)
    os_disk = getattr(storage, "os_disk", None) if storage is not None else None
    os_type = getattr(os_disk, "os_type", None) if os_disk is not None else None
    os_type = str(getattr(os_type, "value", os_type) or "")
    if os_type.lower() == "windows":
        license_type = str(getattr(vm, "license_type", None) or "")
        if license_type.lower() in ("windows_server", "windows_client"):
            return "Windows (Azure Hybrid Benefit)"
        return "Windows"
    if os_type.lower() == "linux":
        return "Linux"
    return ""


def _list_vm_sizes(credential, subscription_id: str) -> Dict[str, str]:
    """{lower-cased VM resource ID: VM size}; see _list_vm_details()."""
    return {k: v["size"] for k, v in _list_vm_details(credential, subscription_id).items()}


def _safe_capacity(resource) -> str:
    """
    SKU capacity as text, or "". Its meaning depends on the type: instance
    count for App Service plans, vCores or DTUs for SQL databases.
    """
    sku = getattr(resource, "sku", None)
    capacity = getattr(sku, "capacity", None) if sku is not None else None
    if isinstance(capacity, bool) or not isinstance(capacity, (int, float)):
        return ""
    return str(int(capacity))


def _safe_kind(resource) -> str:
    kind = getattr(resource, "kind", None)
    return kind if isinstance(kind, str) else ""


def _tags_json(resource) -> str:
    """
    Serialise a resource's tags as compact JSON with sorted keys, so the
    CSV keeps every tag for showback/chargeback. Untagged → "{}".
    """
    tags = getattr(resource, "tags", None) or {}
    if not isinstance(tags, dict):
        return "{}"
    return json.dumps({str(k): "" if v is None else str(v) for k, v in tags.items()},
                      sort_keys=True, ensure_ascii=False)


def _parse_resource_group(resource_id: str) -> str:
    """
    Extract the resource group name from a full Azure resource ID.

    Azure resource IDs follow this pattern:
    /subscriptions/<sub>/resourceGroups/<rg>/providers/<type>/<name>

    We split on '/' and grab the segment after 'resourcegroups'.
    """
    parts = resource_id.lower().split("/")
    try:
        idx = parts.index("resourcegroups")
        # The original (non-lowercased) ID preserves correct casing
        original_parts = resource_id.split("/")
        return original_parts[idx + 1]
    except (ValueError, IndexError):
        return ""


# ── Subscription listing ───────────────────────────────────

def list_subscriptions(credential) -> List[Dict[str, str]]:
    """
    Return all subscriptions accessible to the authenticated identity.

    Uses the SubscriptionClient to enumerate subscriptions.
    Only returns subscriptions in 'Enabled' state — skips disabled ones.

    Args:
        credential: An authenticated DefaultAzureCredential object.

    Returns:
        List of dicts: [{"id": "...", "name": "..."}, ...]
    """
    client = SubscriptionClient(credential)
    subscriptions = []

    header("[SUBSCRIPTIONS] Discovering accessible subscriptions...")

    for sub in client.subscriptions.list():
        # Skip disabled/cancelled subscriptions — they won't return resources
        if sub.state.value.lower() != "enabled":
            warn(f"  [SKIP] {sub.display_name} — state: {sub.state.value}")
            continue

        subscriptions.append({
            "id":   sub.subscription_id,
            "name": sub.display_name,
        })
        success(f"  [FOUND] {sub.display_name} ({sub.subscription_id})")

    info(f"[SUBSCRIPTIONS] Total enabled: {len(subscriptions)}\n")
    return subscriptions


# ── Top-level resource listing ─────────────────────────────

def _list_top_level_resources(
    client: ResourceManagementClient,
    subscription_id: str,
    subscription_name: str,
    resource_type: str,
    vm_details: Dict[str, Dict[str, str]] | None = None,
) -> List[Dict[str, Any]]:
    """
    List resources of a single top-level type within a subscription.

    Uses the generic resources.list() API with an OData filter.
    This works for any type where the full path has exactly one
    segment after the provider namespace:
        Microsoft.Compute/virtualMachines   ✓
        Microsoft.Storage/storageAccounts   ✓

    Args:
        client:            ResourceManagementClient for the subscription.
        subscription_id:   Current subscription ID.
        subscription_name: Human-readable subscription name.
        resource_type:     e.g. "Microsoft.Compute/virtualMachines"
        vm_details:        {lower-cased resource ID: {"size", "os_type"}} from
                           _list_vm_details(), used because the list API
                           does not return VM properties.

    Returns:
        List of normalised resource dicts.
    """
    results = []
    vm_details = vm_details or {}

    # OData filter narrows results server-side — faster than filtering locally
    filter_expr = f"resourceType eq '{resource_type}'"

    try:
        for resource in client.resources.list(filter=filter_expr, expand="createdTime,changedTime,provisioningState"):
            sku_name, sku_tier = _safe_sku(resource)
            vm = vm_details.get((resource.id or "").lower(), {})
            size = _safe_size(resource) or vm.get("size", "")
            rg   = _parse_resource_group(resource.id)

            results.append({
                "subscription_id":   subscription_id,
                "subscription_name": subscription_name,
                "resource_group":    rg,
                "resource_name":     resource.name,
                "resource_type":     resource_type,
                "location":          resource.location or "",
                "sku":               sku_name,
                "size":              size or sku_tier,  # fallback to SKU tier
                "sku_capacity":      _safe_capacity(resource),
                "kind":              _safe_kind(resource),
                "os_type":           vm.get("os_type", ""),
                "resource_id":       resource.id or "",
                "tags":              _tags_json(resource),
            })

    except HttpResponseError as e:
        # Some subscriptions may not have the resource provider registered
        warn(f"  [WARN] Could not list {resource_type}: {e.message}")

    return results


# ── Nested resource listing ────────────────────────────────

def _nested_resource_name(owner_name: str, child_name: str) -> str:
    """
    Return the child's name qualified by its owning parent exactly once.

    The ARM generic listing already returns a nested resource's name with its
    ancestry, e.g. "myserver/mydb" for a SQL database, so prefixing the parent
    again would give "myserver/myserver/mydb". A bare leaf name ("mydb") is
    still qualified, so the result is the same whichever form the API returns.
    """
    owner_name = owner_name or ""
    child_name = child_name or ""
    if child_name.lower().startswith(owner_name.lower() + "/"):
        return child_name
    leaf = child_name.rsplit("/", 1)[-1]
    return f"{owner_name}/{leaf}"


def _owning_parent(child_id: str, parents: List[Any]):
    """
    Return the parent resource that owns `child_id`, or None if none does.

    A child's ARM id embeds its whole ancestry, so the owner is the parent
    whose id is the longest prefix of the child's:

        parent  .../providers/Microsoft.Sql/servers/sql-prod-ecom
        child   .../providers/Microsoft.Sql/servers/sql-prod-ecom/databases/maindb

    Longest prefix rather than first match, so a deeper hierarchy still resolves
    to the closest ancestor. The comparison is case-insensitive, as ARM ids are.
    """
    child = (child_id or "").rstrip("/").lower()
    if not child:
        return None

    owner = None
    owner_len = -1
    for parent in parents:
        parent_id = (parent.id or "").rstrip("/").lower()
        if not parent_id:
            continue
        # Require a full segment boundary: ".../servers/sql-prod-ecom" must not
        # match a child of ".../servers/sql-prod-ecom-archive".
        if child.startswith(parent_id + "/") and len(parent_id) > owner_len:
            owner, owner_len = parent, len(parent_id)
    return owner


def _list_nested_resources(
    client: ResourceManagementClient,
    subscription_id: str,
    subscription_name: str,
    resource_type: str,
) -> List[Dict[str, Any]]:
    """
    List nested resources such as Microsoft.Sql/servers/databases.

    For nested types we must:
      1. First list the parent resources (e.g. SQL servers)
      2. Then list the children of each parent (e.g. databases)

    Azure's generic list API does not surface nested resources directly, and it
    cannot be scoped to a single parent: a resource-group-scoped query filtered
    by type returns *every* resource of that type in the group, whichever parent
    it hangs off. So we ask once per resource group and attribute each child to
    the parent whose ARM id prefixes the child's id.

    Asking per group rather than per parent is also fewer calls: two SQL servers
    sharing a resource group cost one child query, not two.

    Args:
        client:            ResourceManagementClient for the subscription.
        subscription_id:   Current subscription ID.
        subscription_name: Human-readable subscription name.
        resource_type:     e.g. "Microsoft.Sql/servers/databases"

    Returns:
        List of normalised resource dicts.
    """
    results = []

    # Split the type into: namespace, parent type, child type
    # e.g. "Microsoft.Sql/servers/databases"
    #       → namespace    = "Microsoft.Sql"
    #       → parent_type  = "servers"
    #       → child_type   = "databases"
    parts       = resource_type.split("/")
    namespace   = parts[0]                        # e.g. Microsoft.Sql
    parent_type = f"{namespace}/{parts[1]}"       # e.g. Microsoft.Sql/servers
    child_type  = parts[2]                        # e.g. databases

    # Step 1: list all parent resources (e.g. all SQL servers)
    parent_filter = f"resourceType eq '{parent_type}'"
    try:
        parents = list(client.resources.list(filter=parent_filter))
    except HttpResponseError as e:
        warn(f"  [WARN] Could not list parent {parent_type}: {e.message}")
        return results

    if not parents:
        return results

    # Group the parents by resource group so each group is queried exactly once.
    parents_by_rg: Dict[str, List[Any]] = {}
    for parent in parents:
        parent_rg = _parse_resource_group(parent.id)
        if not parent_rg:
            warn(f"  [WARN] Skipping {parent.name}: no resource group in its id")
            continue
        parents_by_rg.setdefault(parent_rg, []).append(parent)

    # Step 2: per resource group, list the children and attribute each one
    for parent_rg, rg_parents in parents_by_rg.items():
        try:
            children = list(client.resources.list_by_resource_group(
                resource_group_name=parent_rg,
                filter=f"resourceType eq '{resource_type}'",
                expand="createdTime",
            ))
        except HttpResponseError as e:
            warn(f"  [WARN] Could not list children in {parent_rg}: {e.message}")
            continue

        for child in children:
            owner = _owning_parent(child.id, rg_parents)
            if owner is None:
                # Never invent an attribution. A child that matches no parent in
                # this group is reported and dropped, rather than being hung off
                # whichever parent happened to be iterating.
                warn(f"  [WARN] Skipping {child.name}: no parent in {parent_rg} owns it")
                continue

            sku_name, sku_tier = _safe_sku(child)

            results.append({
                "subscription_id":   subscription_id,
                "subscription_name": subscription_name,
                "resource_group":    parent_rg,
                # Qualified by the owning parent once, e.g. "myserver/mydb"
                "resource_name":     _nested_resource_name(owner.name, child.name),
                "resource_type":     resource_type,
                "location":          child.location or owner.location or "",
                "sku":               sku_name,
                "size":              sku_tier,
                "sku_capacity":      _safe_capacity(child),
                "kind":              _safe_kind(child),
                "os_type":           "",
                "resource_id":       child.id or "",
                "tags":              _tags_json(child),
            })

    return results


# ── Public interface ───────────────────────────────────────

def get_resources(
    credential,
    subscription: Dict[str, str],
    resource_types: List[str],
) -> List[Dict[str, Any]]:
    """
    Extract all resources of the configured types from one subscription.

    This is the main entry point called by the extractor.
    It dispatches each resource type to either the top-level
    or nested listing function as appropriate.

    Args:
        credential:     An authenticated DefaultAzureCredential.
        subscription:   Dict with 'id' and 'name' keys.
        resource_types: List of resource type strings from resources.yaml.

    Returns:
        Combined list of all found resources as normalised dicts.
    """
    sub_id   = subscription["id"]
    sub_name = subscription["name"]

    # Create a resource management client scoped to this subscription
    client = ResourceManagementClient(credential, sub_id)

    all_resources = []

    header(f"[RESOURCES] Scanning subscription: {sub_name}")

    for rtype in resource_types:
        info(f"  → {rtype}")

        if _is_nested_type(rtype):
            # e.g. Microsoft.Sql/servers/databases
            found = _list_nested_resources(client, sub_id, sub_name, rtype)
        elif rtype.lower() == VM_TYPE.lower():
            # The list API omits VM properties, so sizes come from Compute
            vm_details = _list_vm_details(credential, sub_id)
            found = _list_top_level_resources(client, sub_id, sub_name, rtype, vm_details)
            unsized = [r["resource_name"] for r in found if not r["size"]]
            if unsized:
                warn(f"     [WARN] {len(unsized)} VM(s) have no size and will be left unpriced: "
                     + ", ".join(unsized[:5]) + (" ..." if len(unsized) > 5 else ""))
        else:
            # e.g. Microsoft.Storage/storageAccounts
            found = _list_top_level_resources(client, sub_id, sub_name, rtype)

        success(f"     Found: {len(found)}")
        all_resources.extend(found)

    info(f"[RESOURCES] Total resources in {sub_name}: {len(all_resources)}\n")
    return all_resources
