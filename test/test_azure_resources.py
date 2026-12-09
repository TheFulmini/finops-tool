# tests/test_azure_resources.py
# ============================================================
# Tests for providers/azure/resources.py
# ============================================================
# Tests Azure resource extraction helpers:
#   - _is_nested_type() correctly identifies nested types
#   - _parse_resource_group() extracts RG from resource IDs
#   - _safe_sku() handles missing SKU gracefully
#   - _safe_size() reads VM sizes from the real SDK dict shape
#   - _list_vm_sizes() / get_resources() size VMs via the Compute API
# ============================================================

import pytest
from unittest.mock import MagicMock

from providers.azure import resources


class TestIsNestedType:
    """Tests for _is_nested_type() function."""

    def test_identifies_top_level_types(self):
        """Top-level resource types should return False."""
        top_level_types = [
            "Microsoft.Compute/virtualMachines",
            "Microsoft.Storage/storageAccounts",
            "Microsoft.Network/virtualNetworks",
            "Microsoft.Web/serverfarms",
        ]
        
        for rtype in top_level_types:
            assert not resources._is_nested_type(rtype), \
                f"{rtype} should be detected as top-level"

    def test_identifies_nested_types(self):
        """Nested resource types should return True."""
        nested_types = [
            "Microsoft.Sql/servers/databases",
            "Microsoft.Sql/servers/elasticPools",
            # Microsoft.Authorization/roleAssignments has only 2 path segments
            # (Provider/Type) — it is a top-level resource, not nested.
            "Microsoft.Network/virtualNetworks/subnets",
        ]
        
        for rtype in nested_types:
            assert resources._is_nested_type(rtype), \
                f"{rtype} should be detected as nested"

    def test_handles_malformed_types(self):
        """Should handle edge cases gracefully."""
        # Single segment (no /)
        assert not resources._is_nested_type("InvalidType")
        # Empty string
        assert not resources._is_nested_type("")


class TestParseResourceGroup:
    """Tests for _parse_resource_group() function."""

    def test_parses_standard_resource_id(self):
        """Should extract resource group name from standard Azure resource ID."""
        resource_id = "/subscriptions/12345/resourceGroups/my-rg/providers/Microsoft.Compute/virtualMachines/vm-1"
        
        rg = resources._parse_resource_group(resource_id)
        
        assert rg == "my-rg"

    def test_handles_case_insensitivity(self):
        """Should handle 'resourcegroups' in any case."""
        resource_id = "/subscriptions/12345/ResourceGroups/MY-RG/providers/Microsoft.Compute/virtualMachines/vm-1"
        
        rg = resources._parse_resource_group(resource_id)
        
        # Should preserve original casing from input
        assert rg == "MY-RG"

    def test_handles_rg_with_special_characters(self):
        """Should handle resource group names with special characters."""
        resource_id = "/subscriptions/12345/resourceGroups/rg-test_prod.123/providers/Microsoft.Compute/virtualMachines/vm-1"
        
        rg = resources._parse_resource_group(resource_id)
        
        assert rg == "rg-test_prod.123"

    def test_returns_empty_string_on_invalid_id(self):
        """Should return empty string if resourceGroups not found in ID."""
        invalid_id = "/subscriptions/12345/providers/Microsoft.Storage/storageAccounts/myaccount"
        
        rg = resources._parse_resource_group(invalid_id)
        
        assert rg == ""

    def test_handles_empty_string(self):
        """Should handle empty input gracefully."""
        rg = resources._parse_resource_group("")
        
        assert rg == ""


class TestSafeSku:
    """Tests for _safe_sku() function."""

    def test_extracts_sku_name_and_tier(self):
        """Should extract both name and tier from resource SKU."""
        mock_resource = MagicMock()
        mock_resource.sku.name = "Standard_LRS"
        mock_resource.sku.tier = "Standard"
        
        name, tier = resources._safe_sku(mock_resource)
        
        assert name == "Standard_LRS"
        assert tier == "Standard"

    def test_handles_missing_sku(self):
        """Should return empty strings if SKU is None."""
        mock_resource = MagicMock()
        mock_resource.sku = None
        
        name, tier = resources._safe_sku(mock_resource)
        
        assert name == ""
        assert tier == ""

    def test_handles_none_name_and_tier(self):
        """Should return empty strings if name/tier are None."""
        mock_resource = MagicMock()
        mock_resource.sku.name = None
        mock_resource.sku.tier = None
        
        name, tier = resources._safe_sku(mock_resource)
        
        assert name == ""
        assert tier == ""

    def test_handles_missing_tier(self):
        """Should handle when only tier is missing."""
        mock_resource = MagicMock()
        mock_resource.sku.name = "Standard_D2s_v3"
        mock_resource.sku.tier = None
        
        name, tier = resources._safe_sku(mock_resource)
        
        assert name == "Standard_D2s_v3"
        assert tier == ""


class TestSafeSize:
    """Tests for _safe_size().

    The Azure SDK deserialises GenericResource.properties as a plain dict in
    ARM camelCase. An earlier version of these tests used MagicMock objects
    with `.hardware_profile`, which real Azure never returns, and so hid the
    bug where every live VM got no size and was priced at $0.
    """

    def test_extracts_vm_size_from_real_sdk_dict_shape(self):
        """The shape the SDK really produces: a dict with hardwareProfile.vmSize."""
        from azure.mgmt.resource.resources.models import GenericResourceExpanded
        real = GenericResourceExpanded._deserialize(
            {"id": "/subscriptions/s/resourceGroups/rg/providers/"
                   "Microsoft.Compute/virtualMachines/vm1",
             "name": "vm1",
             "properties": {"hardwareProfile": {"vmSize": "Standard_D2s_v3"}}},
            [],
        )
        assert isinstance(real.properties, dict)   # pin the SDK behaviour
        assert resources._safe_size(real) == "Standard_D2s_v3"

    def test_extracts_vm_size_from_compute_model_shape(self):
        """Compute SDK models expose .hardware_profile.vm_size."""
        mock_resource = MagicMock()
        mock_resource.properties.hardware_profile.vm_size = "Standard_D2s_v3"
        assert resources._safe_size(mock_resource) == "Standard_D2s_v3"

    def test_returns_empty_string_no_properties(self):
        """resources.list() never returns properties: must not crash."""
        mock_resource = MagicMock()
        mock_resource.properties = None
        assert resources._safe_size(mock_resource) == ""

    def test_returns_empty_string_dict_without_hardware_profile(self):
        mock_resource = MagicMock()
        mock_resource.properties = {"addressSpace": {"addressPrefixes": ["10.0.0.0/16"]}}
        assert resources._safe_size(mock_resource) == ""

    def test_returns_empty_string_no_hardware_profile_attr(self):
        mock_resource = MagicMock()
        mock_resource.properties = MagicMock(spec=[])  # No hardware_profile attr
        assert resources._safe_size(mock_resource) == ""

    def test_returns_empty_string_when_vm_size_is_none(self):
        mock_resource = MagicMock()
        mock_resource.properties.hardware_profile.vm_size = None
        assert resources._safe_size(mock_resource) == ""


def _vm(vm_id, size):
    vm = MagicMock()
    vm.id = vm_id
    vm.hardware_profile.vm_size = size
    return vm


VM_ID = "/subscriptions/sub-1/resourceGroups/RG-App/providers/Microsoft.Compute/virtualMachines/vm-web-01"


class TestListVmSizes:
    """Tests for _list_vm_sizes(), which reads sizes from the Compute API."""

    def test_maps_lowercased_id_to_size(self, monkeypatch):
        client = MagicMock()
        client.virtual_machines.list_all.return_value = [_vm(VM_ID, "Standard_B2s")]
        monkeypatch.setattr(resources, "ComputeManagementClient", lambda cred, sub: client)

        assert resources._list_vm_sizes(object(), "sub-1") == {VM_ID.lower(): "Standard_B2s"}

    def test_skips_vms_without_size(self, monkeypatch):
        client = MagicMock()
        client.virtual_machines.list_all.return_value = [_vm(VM_ID, None)]
        monkeypatch.setattr(resources, "ComputeManagementClient", lambda cred, sub: client)

        assert resources._list_vm_sizes(object(), "sub-1") == {}

    def test_http_error_warns_and_returns_empty(self, monkeypatch, capsys):
        from azure.core.exceptions import HttpResponseError
        client = MagicMock()
        client.virtual_machines.list_all.side_effect = HttpResponseError(message="AuthorizationFailed")
        monkeypatch.setattr(resources, "ComputeManagementClient", lambda cred, sub: client)

        assert resources._list_vm_sizes(object(), "sub-1") == {}
        assert "Could not read VM sizes" in capsys.readouterr().out


class TestVmOsType:
    """OS for pricing: Windows rows cost more, Hybrid Benefit removes the licence."""

    @staticmethod
    def _model(os_type, license_type=None):
        from types import SimpleNamespace as NS
        return NS(storage_profile=NS(os_disk=NS(os_type=os_type)), license_type=license_type)

    @pytest.mark.parametrize("os_type,license_type,expected", [
        ("Windows", None, "Windows"),
        ("Windows", "Windows_Server", "Windows (Azure Hybrid Benefit)"),
        ("Windows", "Windows_Client", "Windows (Azure Hybrid Benefit)"),
        ("Linux", None, "Linux"),
        ("Linux", "RHEL_BYOS", "Linux"),
        (None, None, ""),
    ])
    def test_os_type(self, os_type, license_type, expected):
        assert resources._vm_os_type(self._model(os_type, license_type)) == expected

    def test_enum_values_are_read(self):
        from enum import Enum

        class OS(str, Enum):
            WINDOWS = "Windows"
        assert resources._vm_os_type(self._model(OS.WINDOWS)) == "Windows"

    def test_details_carry_size_and_os(self, monkeypatch):
        vm = _vm(VM_ID, "Standard_D2s_v3")
        vm.storage_profile.os_disk.os_type = "Windows"
        vm.license_type = None
        client = MagicMock()
        client.virtual_machines.list_all.return_value = [vm]
        monkeypatch.setattr(resources, "ComputeManagementClient", lambda cred, sub: client)
        assert resources._list_vm_details(object(), "sub-1") == {
            VM_ID.lower(): {"size": "Standard_D2s_v3", "os_type": "Windows"}}


class TestSafeCapacityAndKind:
    def test_capacity(self):
        from types import SimpleNamespace as NS
        assert resources._safe_capacity(NS(sku=NS(capacity=3))) == "3"
        assert resources._safe_capacity(NS(sku=NS(capacity=None))) == ""
        assert resources._safe_capacity(NS(sku=None)) == ""
        assert resources._safe_capacity(NS(sku=NS(capacity=True))) == ""

    def test_kind(self):
        from types import SimpleNamespace as NS
        assert resources._safe_kind(NS(kind="app,linux")) == "app,linux"
        assert resources._safe_kind(NS(kind=None)) == ""


class TestGetResourcesVmSizing:
    """get_resources() must size VMs even though the list API omits properties."""

    def _list_client(self, monkeypatch):
        listed = MagicMock()
        listed.id = VM_ID.upper()            # ARM ids are case-insensitive
        listed.name = "vm-web-01"
        listed.location = "westeurope"
        listed.sku = None
        listed.properties = None             # what resources.list() really returns
        rmc = MagicMock()
        rmc.resources.list.return_value = [listed]
        monkeypatch.setattr(resources, "ResourceManagementClient", lambda cred, sub: rmc)

    def test_vm_size_joined_from_compute_api(self, monkeypatch):
        self._list_client(monkeypatch)
        compute = MagicMock()
        compute.virtual_machines.list_all.return_value = [_vm(VM_ID, "Standard_D4s_v5")]
        monkeypatch.setattr(resources, "ComputeManagementClient", lambda cred, sub: compute)

        rows = resources.get_resources(object(), {"id": "sub-1", "name": "Prod"},
                                       ["Microsoft.Compute/virtualMachines"])
        assert [r["size"] for r in rows] == ["Standard_D4s_v5"]

    def test_unsized_vms_are_reported_not_silent(self, monkeypatch, capsys):
        self._list_client(monkeypatch)
        compute = MagicMock()
        compute.virtual_machines.list_all.return_value = []
        monkeypatch.setattr(resources, "ComputeManagementClient", lambda cred, sub: compute)

        rows = resources.get_resources(object(), {"id": "sub-1", "name": "Prod"},
                                       ["Microsoft.Compute/virtualMachines"])
        assert rows[0]["size"] == ""
        out = capsys.readouterr().out
        assert "1 VM(s) have no size" in out and "vm-web-01" in out

    def test_compute_api_not_called_without_vms(self, monkeypatch):
        rmc = MagicMock()
        rmc.resources.list.return_value = []
        monkeypatch.setattr(resources, "ResourceManagementClient", lambda cred, sub: rmc)
        called = []
        monkeypatch.setattr(resources, "ComputeManagementClient",
                            lambda cred, sub: called.append(sub))

        resources.get_resources(object(), {"id": "sub-1", "name": "Prod"},
                                ["Microsoft.Storage/storageAccounts"])
        assert called == []


class TestResourceTypeFormatting:
    """Integration tests for resource type handling."""

    def test_nested_type_parsing(self):
        """Test parsing of a realistic nested type."""
        nested_type = "Microsoft.Sql/servers/databases"
        
        parts = nested_type.split("/")
        assert parts[0] == "Microsoft.Sql"
        assert parts[1] == "servers"
        assert parts[2] == "databases"
        assert len(parts) == 3
        
        # Verify is_nested_type catches it
        assert resources._is_nested_type(nested_type)

    def test_top_level_type_parsing(self):
        """Test parsing of a realistic top-level type."""
        top_level_type = "Microsoft.Compute/virtualMachines"
        
        parts = top_level_type.split("/")
        assert parts[0] == "Microsoft.Compute"
        assert parts[1] == "virtualMachines"
        assert len(parts) == 2
        
        # Verify is_nested_type doesn't catch it
        assert not resources._is_nested_type(top_level_type)
