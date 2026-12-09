# FinOps Tool

A portable, modular tool to extract cloud resource usage, map it to retail
prices, and export the results as CSV. Currently supports Azure, with
placeholders ready for AWS and GCP.

---

## Requirements

- Python 3.9 or higher
- Azure CLI installed and logged in (`az login`)

---

## First-Time Setup — Python Virtual Environment

A virtual environment keeps this project's dependencies isolated from your
system Python. Do this once, the first time you clone or download the project.

```bash
# 1. Navigate to the project folder
cd finops-tool

# 2. Create the virtual environment (creates a folder called .venv)
python3 -m venv .venv

# 3. Activate it
#    On macOS / Linux:
source .venv/bin/activate
#    On Windows (PowerShell):
.venv\Scripts\Activate.ps1

# 4. Install dependencies
pip install -r requirements.txt
```

You will see `(.venv)` in your terminal prompt when the environment is active.

---

## Every Time You Return to the Project

You only need to re-activate the virtual environment — no need to reinstall.

```bash
# macOS / Linux
source .venv/bin/activate

# Windows
.venv\Scripts\Activate.ps1
```

---

## Azure Authentication

This tool uses your existing Azure CLI session. Before running, make sure
you are logged in:

```bash
az login
```

If you manage multiple tenants, specify the one you want:

```bash
az login --tenant <tenant-id>
```

---

## Running the Tool

```bash
# Extract live data from Azure and write to CSV
python main.py --provider azure --output costs.csv

# Extract and also generate an Excel dashboard
python main.py --provider azure --output costs.csv --dashboard dashboard.xlsx

# Target specific subscriptions only
python main.py --provider azure --output costs.csv --subscription <id1> <id2>

# Use a pre-existing CSV file instead of querying Azure
python main.py --provider azure --input existing_usage.csv --output costs_with_prices.csv

# Inventory only — skip pricing API calls
python main.py --provider azure --output inventory.csv --no-pricing

# Test with sample data (no Azure login required)
python main.py --provider azure --input data/sample_data.csv --output costs.csv --dashboard dashboard.xlsx

# List-price estimates only (no Cost Management permission needed)
python main.py --provider azure --output costs.csv --cost-source estimate

# Copy chosen tags into their own columns for showback (all tags are always in `tags`)
python main.py --provider azure --output costs.csv --tag-columns costCenter owner
```

### Reading the output: unpriced rows are blank, not $0

Every row has a `price_status`. Only `priced` and `no_direct_cost` (e.g. VNets)
carry a cost; for every other status the cost cells are **blank**, so an unknown
price is never shown or summed as $0. The console total is labelled a lower
bound whenever any row is unpriced.

| `price_status` | Meaning |
|---|---|
| `priced` | Retail list price found |
| `no_direct_cost` | Genuinely $0 (VNet; peering/egress billed elsewhere) |
| `unsupported_type` | No pricing handler for this resource type yet |
| `missing_input` | No VM size / SKU / location to look up |
| `no_price_found` | Price API answered but had no matching row |
| `lookup_failed` | Price API unreachable after retries |
| `invalid_price` | Price API returned an unusable value (missing, negative, non-numeric) |
| `error` | Unexpected error while pricing (see `price_note`) |
| `not_priced` | Run with `--no-pricing` |

`price_note` gives the reason; `resource_id` and `tags` (JSON) identify the
resource and its owner/cost centre.

Transient price-API errors (network, timeouts, 429, 5xx) are retried up to 4
times with backoff, honouring `Retry-After`. Failed lookups are never cached.
After 5 lookups fail in a row the API is skipped for the rest of the run.
If any row ends as `lookup_failed`, the CSV is still written and the tool
**exits with status 2** so a scheduler notices the numbers are incomplete.

### Billed cost vs list-price estimate (`cost`, `cost_basis`)

Use the **`cost`** column. By default (`--cost-source hybrid`) it is what Azure
actually billed for the previous full month, read from the Cost Management
Query API, so reservations, savings plans, negotiated rates and Azure Hybrid
Benefit are included. Where no billed cost is available it falls back to the
list-price estimate, and `cost_basis` says which one you are looking at:

| `cost_basis` | Meaning |
|---|---|
| `amortized` | Billed, with reservation/savings plan purchases spread over the resources that used them (default) |
| `actual` | Billed, as invoiced (`--cost-metric actual`) |
| `list_estimate` | Retail list price estimate in USD (the `estimated_cost_usd` column); `cost_note` says why |
| `none` | Neither billed cost nor an estimate; `cost` is blank |

`currency` is the billing currency (e.g. EUR) for billed rows and USD for
estimates. The console summary and dashboard total one currency only and list
the others apart: billed EUR and estimated USD are never added together.

Live runs also add rows for billed items that are not in the scanned
inventory (managed disks, public IPs, bandwidth, types not in
`resources.yaml`), with `price_status = not_estimated`, so the total matches
the bill. Every target subscription is read, including ones with nothing in
the scanned types. `--input` re-pricing keeps the file's own rows.

**What the list-price estimate assumes** (see `price_note` on each row):

| Type | Estimate |
|---|---|
| Virtual machine | Pay-as-you-go hourly rate x 730 h. The OS (`os_type` column, read from the Compute API) picks the Windows or Linux rate; Windows with Azure Hybrid Benefit gets the Linux rate. Unknown OS: Linux rate, flagged. Deallocated VMs are still counted as running. |
| SQL database, DTU (Basic/S/P) | Per-day rate x 30.4 days. |
| SQL database, vCore (GP/BC/HS) | Hourly compute rate x 730 h. **Compute only**: the SQL licence (unless Hybrid Benefit) and storage are not included, so this is low. Serverless has no fixed estimate. |
| App Service plan | Per-instance hourly rate x 730 h x instance count (`sku_capacity`), Linux or Windows from the plan's `kind`. Consumption/Elastic Premium plans have no fixed estimate. |
| Storage account | Rate for the first 100 GB band x a **100 GB placeholder** (real usage isn't in ARM). General-purpose v2 accounts assume the Hot access tier. |
| Virtual network | $0 (no direct charge). |

**Permissions for billed cost:** the identity needs **Cost Management
Reader** (or Reader) on each subscription. On an Enterprise Agreement the
enterprise admin must enable *Account owners can view charges*; on a
Microsoft Customer Agreement the billing profile owner must enable *Azure
charges*. Classic CSP and sponsorship subscriptions have no Cost Management
data. Without access the tool warns once per subscription and uses estimates;
use `--cost-source estimate` to skip the billing API entirely.

Billed data is pre-tax and excludes credits, refreshes about every 4 hours, and
can lag up to 48 hours for new resources. `--billing-period month-to-date`
gives fresher but partial figures. If billing reads fail after retries
(throttling, 5xx) the CSV is still written and the tool exits with status 2.

## Sample Data

A realistic sample dataset is included at `data/sample_data.csv`.
It contains 25 resources across two subscriptions (Development and Production)
covering all five supported resource types. Use it to test and explore the
tool without needing an active Azure account:

```bash
python main.py --provider azure \
               --input data/sample_data.csv \
               --output data/sample_costs.csv \
               --dashboard data/sample_dashboard.xlsx
```

---

## Configuring Resource Types

Edit `config/resources.yaml` to add or remove the Azure resource types
you want to extract. Each type must match the official Azure Resource
Manager (ARM) namespace exactly, for example:

    Microsoft.Compute/virtualMachines
    Microsoft.Storage/storageAccounts

A full list of ARM resource types can be found at:
https://learn.microsoft.com/en-us/azure/azure-resource-manager/management/resource-providers-and-types

---

## Project Structure

```
finops-tool/
├── providers/
│   ├── base.py              # Abstract interface all providers must implement
│   ├── azure/
│   │   ├── auth.py          # Azure CLI authentication
│   │   ├── resources.py     # Extract resources from Azure subscriptions
│   │   └── pricing.py       # Fetch Azure retail prices
│   └── aws/                 # Placeholder for future AWS support
├── core/
│   ├── extractor.py         # Orchestrates extraction across subscriptions
│   ├── pricer.py            # Maps usage data to prices
│   └── exporter.py          # CSV import / export
├── config/
│   └── resources.yaml       # Editable list of resource types to extract
├── main.py                  # CLI entry point
└── requirements.txt         # Python dependencies
```

---

## Deactivating the Virtual Environment

When you are done working on the project:

```bash
deactivate
```
