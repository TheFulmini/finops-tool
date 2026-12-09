"""Path setup and fixture provisioning for the offline test suite.

Nothing here alters the tool under test.

The generated Azure fixtures (JSON + CSV) are not committed — they are
reproducible byte for byte from `generate_mock_azure.py` with a fixed seed, so
they are built on demand instead.
"""

import hashlib
import subprocess

import pytest
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
for p in (str(REPO), str(HERE)):
    if p not in sys.path:
        sys.path.insert(0, p)

FIXTURES = (
    "azure_subscriptions.json",
    "azure_resources_raw.json",
    "azure_prices.json",
    "azure_resources_normalized.csv",
)


GENERATOR = HERE / "generate_mock_azure.py"
STAMP     = HERE / ".generator.sha256"


def _generator_hash() -> str:
    return hashlib.sha256(GENERATOR.read_bytes()).hexdigest()


def _ensure_fixtures() -> None:
    """Build the fixtures if any is missing or the generator has changed.

    The stamp holds the hash of the generator that built them, so fixtures
    left over from an older checkout are rebuilt instead of failing tests
    for reasons that have nothing to do with the code under test.
    """
    missing = [f for f in FIXTURES if not (HERE / f).exists()]
    current = _generator_hash()
    stale = STAMP.read_text().strip() != current if STAMP.exists() else True
    if not missing and not stale:
        return
    result = subprocess.run(
        [sys.executable, str(GENERATOR)],
        cwd=str(REPO), capture_output=True, text=True, timeout=300,
    )
    if result.returncode != 0:
        reason = f"{', '.join(missing)} missing" if missing else "generator changed"
        raise RuntimeError(
            f"could not generate the mock Azure fixtures ({reason}):\n"
            f"{result.stdout}\n{result.stderr}"
        )
    STAMP.write_text(current)


_ensure_fixtures()


@pytest.fixture(autouse=True)
def _offline_compute(monkeypatch):
    """Never let a test reach the real Compute API.

    Many tests patch only ResourceManagementClient; VM sizes now come from
    ComputeManagementClient, so it is faked for every test in this folder.
    """
    import providers.azure.resources as az_res
    import offline_harness as H
    monkeypatch.setattr(az_res, "ComputeManagementClient", H.FakeComputeManagementClient)
