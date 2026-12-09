# core/exporter.py
# ============================================================
# CSV Exporter / Importer
# ============================================================
# Handles all file I/O for the tool:
#
#   export_csv()  — write a list of enriched resource dicts
#                   to a CSV file with a consistent column order
#
#   import_csv()  — load a pre-existing CSV file back into the
#                   same list-of-dicts format so it can be
#                   re-priced or re-exported without hitting
#                   the cloud APIs again
#
# Missing data convention:
#   Text fields with no data use "NDF" (No Data Found).
#   Cost fields (quantity, unit_price_usd, estimated_cost_usd)
#   are left BLANK when a row could not be priced, never 0:
#   a blank is "unknown", a 0 would claim "free". Excel's SUM
#   and pandas' sum both skip blanks. price_status says why.
#
# We use pandas for CSV handling because it deals gracefully
# with encoding issues, mixed types, and missing columns.
# ============================================================

import json
import pandas as pd
import os
import logging
from typing import List, Dict, Any, Optional

from core.console import header, success, warn, error, info, dim, highlight, item
from core.spreadsheet_safety import neutralise

logger = logging.getLogger(__name__)

# Minimum required columns for valid resource data
REQUIRED_COLUMNS = {"resource_name", "resource_type", "location"}


# ── Column schema ──────────────────────────────────────────
# Canonical column order for the output CSV.
# Extra keys in the resource dicts are appended at the end.

COLUMNS = [
    "subscription_id",
    "subscription_name",
    "resource_group",
    "resource_name",
    "resource_type",
    "location",
    "sku",
    "size",
    "sku_capacity",
    "kind",
    "os_type",
    "cost",
    "currency",
    "cost_basis",
    "unit",
    "quantity",
    "unit_price_usd",
    "estimated_cost_usd",
    "price_status",
    "price_note",
    "cost_note",
    "billing_period",
    "resource_id",
    "tags",
]

# Numeric cost columns: blank when unpriced, numeric otherwise.
COST_COLUMNS = ("quantity", "unit_price_usd", "estimated_cost_usd")

# price_status values whose cost columns hold a real figure.
COSTED_STATUSES = {"priced", "no_direct_cost"}

# Cost of record (see core/billing.py): billed cost, or the list-price
# estimate when no billed cost is available. Blank when neither exists.
COST_OF_RECORD_COLUMN = "cost"

# Free-text columns where empty is a meaningful value (no NDF).
OPTIONAL_TEXT_COLUMNS = {"price_note", "tags", "currency", "cost_basis",
                         "cost_note", "billing_period",
                         # Pricing inputs; blank means "not known"
                         "sku_capacity", "kind", "os_type"}
TAG_COLUMN_PREFIX = "tag:"

# Text columns that should show "NDF" when empty.
# Numeric columns are intentionally excluded — 0 is more useful than "NDF"
# in a cell that Excel expects to be a number.
NDF = "NDF"
TEXT_COLUMNS = {
    "subscription_id", "subscription_name", "resource_group",
    "resource_name", "resource_type", "location", "sku", "size", "unit",
    "price_status", "resource_id",
}


def export_csv(
    resources: List[Dict[str, Any]],
    output_path: str,
) -> None:
    """
    Write a list of enriched resource dicts to a CSV file.

    Columns are written in the order defined in COLUMNS above.
    Additional keys are appended as extra columns at the right.
    Empty text fields are written as "NDF"; numeric fields as 0.

    Args:
        resources:   List of resource dicts (from pricer.enrich()).
        output_path: Full path to the output CSV file.

    Raises:
        SystemExit: If the file cannot be written.
    """
    if not resources:
        warn("[EXPORT] No resources to export. Output file not created.")
        return

    # Every row gets a cost of record. Rows that never went through
    # core.billing (estimate-only runs, --no-pricing) use their estimate.
    from core.billing import ensure_cost_of_record   # avoid import cycle
    resources = [dict(r) for r in resources]
    ensure_cost_of_record(resources)

    # Build a DataFrame from the list of dicts
    df = pd.DataFrame(resources)

    # Every canonical column is always present so the schema is stable.
    for col in COLUMNS:
        if col not in df.columns:
            df[col] = pd.NA

    # Reorder: canonical columns first, then any extras
    extra_cols   = [c for c in df.columns if c not in COLUMNS]
    ordered_cols = [c for c in COLUMNS if c in df.columns] + extra_cols
    df = df[ordered_cols]

    # Apply NDF / 0 defaults to missing or empty cells
    _apply_ndf_defaults(df)

    # Whole-number quantities (730 h, 100 GB) stay whole even when blanks or
    # fractional ones (30.4167 days) would force the column to float.
    if "quantity" in df.columns:
        q = pd.to_numeric(df["quantity"], errors="coerce")
        df["quantity"] = pd.Series(
            [None if pd.isna(v) else (int(v) if v % 1 == 0 else v) for v in q],
            index=df.index, dtype=object)

    # Round cost columns for readability. Blanks stay blank.
    for col in ["unit_price_usd", "estimated_cost_usd", COST_OF_RECORD_COLUMN]:
        if col in df.columns:
            df[col] = pd.to_numeric(df[col], errors="coerce").round(4)

    # Neutralise spreadsheet formula injection. Resource names, SKUs and any
    # value carried through from an --input CSV are attacker-influenced, and a
    # name like "=cmd|'/c calc'!A1" is executed when the file is opened in a
    # spreadsheet. Numeric columns are already coerced above, so they cannot
    # hold a formula-like string and are left alone.
    for col in df.columns:
        # quantity is object dtype (ints and floats) but numbers only, and
        # map() would turn its whole numbers back into floats
        if col == "quantity" or pd.api.types.is_numeric_dtype(df[col]):
            continue
        df[col] = df[col].map(neutralise)

    try:
        # utf-8-sig adds a BOM so Excel opens the file with correct encoding
        df.to_csv(output_path, index=False, encoding="utf-8-sig")

        success(f"\n[EXPORT] Wrote {len(df)} rows → {output_path}")
        _print_summary(df)

    except IOError as e:
        error(f"[EXPORT] Failed to write file: {e}")
        raise SystemExit(1)


def import_csv(input_path: str) -> List[Dict[str, Any]]:
    """
    Load a pre-existing CSV file into the tool's internal format.

    Minimum required columns: resource_name, resource_type, location.
    All other canonical columns are added with NDF/0 defaults if absent.

    Args:
        input_path: Path to the existing CSV file.

    Returns:
        List of resource dicts matching the extractor output format.

    Raises:
        SystemExit: If the file cannot be read, is empty, or is missing required columns.
    """
    if not os.path.exists(input_path):
        error(f"[IMPORT] File not found: {input_path}")
        raise SystemExit(1)

    try:
        # Read all values as strings initially — pandas type inference
        # can silently corrupt IDs and version strings.
        # pd.read_csv raises EmptyDataError for a completely empty file
        # (no headers at all) before we reach the df.empty guard below.
        try:
            df = pd.read_csv(input_path, dtype=str, encoding="utf-8-sig")
        except pd.errors.EmptyDataError:
            warn(f"[IMPORT] The file {input_path} is empty.")
            raise SystemExit(1)

        if df.empty:
            warn(f"[IMPORT] The file {input_path} is empty.")
            raise SystemExit(1)

        # ─── Validate required columns ─────────────────────
        missing_columns = REQUIRED_COLUMNS - set(df.columns)
        if missing_columns:
            error(f"[IMPORT] CSV is missing required columns: {missing_columns}")
            error(f"[IMPORT] Found columns: {list(df.columns)}")
            raise SystemExit(1)

        header(f"[IMPORT] Loaded {len(df)} rows from: {input_path}")
        dim(f"[IMPORT] Columns found: {list(df.columns)}\n")
        logger.info(f"CSV schema validation passed: all required columns present")

        # Add any missing canonical columns
        _fill_missing_columns(df)

        # Convert back to list of plain dicts
        resources = df.to_dict(orient="records")

        # Normalise any remaining NaN values to NDF or 0
        for row in resources:
            for key, value in row.items():
                is_nan = False
                try:
                    is_nan = pd.isna(value)
                except (TypeError, ValueError):
                    pass

                if is_nan or value == "nan":
                    if key in TEXT_COLUMNS:
                        row[key] = NDF
                    elif key in COST_COLUMNS or key == COST_OF_RECORD_COLUMN:
                        # Blank cost in the file means "unknown" — keep it so
                        # a --no-pricing round-trip doesn't turn it into $0.
                        row[key] = None
                    elif key in OPTIONAL_TEXT_COLUMNS or key.startswith(TAG_COLUMN_PREFIX):
                        row[key] = ""
                    else:
                        row[key] = 0

        return resources

    except pd.errors.ParserError as e:
        error(f"[IMPORT] Failed to parse CSV: {e}")
        raise SystemExit(1)


# ── Private helpers ────────────────────────────────────────

def _apply_ndf_defaults(df: pd.DataFrame) -> None:
    """
    Replace empty/NaN cells with NDF (text columns) or 0 (numeric columns).
    Modifies df in-place.
    """
    costed = _costed_mask(df)
    for col in df.columns:
        if col in TEXT_COLUMNS:
            # Replace NaN and empty strings with NDF
            df[col] = df[col].fillna(NDF).replace("", NDF)
        elif col in COST_COLUMNS:
            # Costed rows: missing → 0. Unpriced rows: stay blank.
            df.loc[costed, col] = df.loc[costed, col].fillna(0)
        elif col in OPTIONAL_TEXT_COLUMNS or col.startswith(TAG_COLUMN_PREFIX):
            df[col] = df[col].fillna("")
        elif col == COST_OF_RECORD_COLUMN:
            pass                                    # blank = unknown, never 0
        else:
            # Replace NaN with 0 for other (numeric) columns
            df[col] = df[col].fillna(0)


def _costed_mask(df: pd.DataFrame) -> pd.Series:
    """
    True for rows whose cost columns hold a real figure.
    Rows with no price_status (legacy data from before the column
    existed) count as costed so old CSVs behave exactly as before.
    """
    if "price_status" not in df.columns:
        return pd.Series(True, index=df.index)
    status = df["price_status"]
    return status.isin(COSTED_STATUSES) | status.isna() | status.isin(["", NDF])


def _fill_missing_columns(df: pd.DataFrame) -> None:
    """
    Add canonical columns that are absent from an imported CSV.
    Text columns default to NDF; numeric columns default to 0.
    Modifies df in-place.
    """
    # Map each canonical column to its appropriate default
    for col in COLUMNS:
        if col in df.columns:
            continue
        if col in TEXT_COLUMNS:
            default = NDF
        elif col in COST_COLUMNS:
            default = "0"
        else:
            default = ""
        df[col] = default
        # New optional columns are absent from every pre-existing CSV;
        # don't warn about those.
        if (col not in OPTIONAL_TEXT_COLUMNS and col != COST_OF_RECORD_COLUMN
                and col not in {"price_status", "resource_id"}):
            warn(f"  [IMPORT] Missing column '{col}' added with default: {default}")


def primary_currency(df: pd.DataFrame) -> Optional[str]:
    """
    The currency most of the cost of record is in (billing currency when
    billed data was read, else USD). None when nothing has a cost.
    """
    if COST_OF_RECORD_COLUMN not in df.columns or "currency" not in df.columns:
        return None
    costs = pd.to_numeric(df[COST_OF_RECORD_COLUMN], errors="coerce")
    cur   = df["currency"].where(costs.notna()).replace("", pd.NA).dropna()
    if cur.empty:
        return None
    return str(cur.value_counts().index[0])


def _print_summary(df: pd.DataFrame) -> None:
    """
    Print a colour-coded cost summary to the terminal after export.

    Totals use the cost of record (billed where available, list-price
    estimate otherwise), in one currency at a time: billed EUR and
    estimated USD are never added together. Rows with no cost are counted
    and called out, never summed as 0.
    """
    divider = "─" * 57

    if COST_OF_RECORD_COLUMN not in df.columns:
        highlight(f"\n{divider}")
        warn("  No pricing data available.")
        highlight(divider + "\n")
        return

    costs    = pd.to_numeric(df[COST_OF_RECORD_COLUMN], errors="coerce")
    currency = df["currency"].fillna("").astype(str) if "currency" in df.columns \
        else pd.Series("USD", index=df.index)
    basis    = df["cost_basis"].fillna("").astype(str) if "cost_basis" in df.columns \
        else pd.Series("", index=df.index)
    primary  = primary_currency(df) or "USD"

    in_total = costs.notna() & (currency == primary)
    no_cost  = costs.isna()
    other    = costs.notna() & (currency != primary)
    total    = costs[in_total].sum()

    billed_n = int((in_total & basis.isin(["amortized", "actual"])).sum())
    est_n    = int((in_total & (basis == "list_estimate")).sum())

    highlight(f"\n{divider}")
    highlight(f"  COST SUMMARY — {primary}")
    highlight(divider)

    lower_bound = bool(no_cost.any() or other.any())
    label = "Total (rows with a cost only — lower bound)" if lower_bound else "Total"
    highlight(f"\n  {label}:  {total:>14,.2f} {primary}")
    info(f"    from billed cost:         {billed_n} row(s)")
    info(f"    from list-price estimate: {est_n} row(s)")
    if billed_n and est_n:
        warn("    Billed and estimated figures are mixed in this total; "
             "filter cost_basis to separate them.")

    df_copy = df.copy()
    df_copy["_cost"]    = costs.where(in_total)
    df_copy["_no_cost"] = ~in_total

    if "resource_type" in df.columns:
        info("\n  By resource type:")
        df_copy["_type"] = df_copy["resource_type"].astype(str).str.lower()
        display = df_copy.groupby("_type")["resource_type"].first()
        by_type = (
            df_copy.groupby("_type")
            .agg(cost=("_cost", "sum"), missing=("_no_cost", "sum"), n=("_cost", "size"))
            .sort_values("cost", ascending=False)
        )
        for key, r in by_type.iterrows():
            rtype    = display[key]
            cost_str = f"{r['cost']:>12,.2f}"
            if r["missing"] == r["n"]:
                warn(f"    {rtype:<50} {'—':>12}  (NO COST: {int(r['n'])} row(s))")
            elif r["missing"]:
                warn(f"    {rtype:<50} {cost_str}  (+{int(r['missing'])} row(s) without a cost)")
            else:
                info(f"    {rtype:<50} {cost_str}")

    if "subscription_name" in df.columns:
        valid_subs = df["subscription_name"].replace(NDF, pd.NA).dropna()
        if valid_subs.nunique() > 1:
            info("\n  By subscription:")
            by_sub = (
                df_copy.groupby("subscription_name")["_cost"]
                .sum()
                .sort_values(ascending=False)
            )
            for sub, cost in by_sub.items():
                info(f"    {sub:<50} {cost:>12,.2f}")

    if other.any():
        warn(f"\n  {int(other.sum())} row(s) are in another currency and are not "
             f"in the total above:")
        for cur, amount in costs[other].groupby(currency[other]).sum().items():
            warn(f"    {cur or '?':<8} {amount:>14,.2f}")

    if no_cost.any():
        warn(f"\n  {int(no_cost.sum())} of {len(df)} resource(s) have NO cost "
             f"(no billed cost and no estimate) and are excluded from the total.")
        if "price_status" in df.columns:
            for status, n in df.loc[no_cost, "price_status"].value_counts().items():
                warn(f"    {status:<20} {n}")
        warn("  Filter cost_basis = none in the CSV to see them.")

    highlight(f"\n{divider}\n")


# ── Tag helpers ────────────────────────────────────────────

def parse_tags(value: Any) -> Dict[str, str]:
    """Parse the JSON `tags` cell back into a dict ({} if absent/invalid)."""
    if isinstance(value, dict):
        return value
    if not isinstance(value, str) or not value.strip() or value == NDF:
        return {}
    try:
        parsed = json.loads(value)
    except ValueError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def add_tag_columns(
    resources: List[Dict[str, Any]],
    tag_keys: Optional[List[str]],
) -> List[Dict[str, Any]]:
    """
    Copy selected tags into their own `tag:<key>` columns so cost can be
    pivoted by e.g. costCenter or owner in Excel. Tag names are matched
    case-insensitively, as Azure treats them. Modifies rows in place.
    """
    keys = [k.strip() for k in (tag_keys or []) if k and k.strip()]
    if not keys:
        return resources
    for row in resources:
        tags = {str(k).lower(): v for k, v in parse_tags(row.get("tags")).items()}
        for key in keys:
            value = tags.get(key.lower())
            row[f"{TAG_COLUMN_PREFIX}{key}"] = "" if value is None else str(value)
    return resources
