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
    "unit",
    "quantity",
    "unit_price_usd",
    "estimated_cost_usd",
    "price_status",
    "price_note",
    "resource_id",
    "tags",
]

# Numeric cost columns: blank when unpriced, numeric otherwise.
COST_COLUMNS = ("quantity", "unit_price_usd", "estimated_cost_usd")

# price_status values whose cost columns hold a real figure.
COSTED_STATUSES = {"priced", "no_direct_cost"}

# Free-text columns where empty is a meaningful value (no NDF).
OPTIONAL_TEXT_COLUMNS = {"price_note", "tags"}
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

    # Whole-number quantities (730 h, 100 GB) stay whole even when blanks
    # force the column to float.
    if "quantity" in df.columns:
        q = pd.to_numeric(df["quantity"], errors="coerce")
        if (q.dropna() % 1 == 0).all():
            df["quantity"] = q.astype("Int64")

    # Round cost columns for readability. Blanks stay blank.
    for col in ["unit_price_usd", "estimated_cost_usd"]:
        if col in df.columns:
            df[col] = pd.to_numeric(df[col], errors="coerce").round(4)

    # Neutralise spreadsheet formula injection. Resource names, SKUs and any
    # value carried through from an --input CSV are attacker-influenced, and a
    # name like "=cmd|'/c calc'!A1" is executed when the file is opened in a
    # spreadsheet. Numeric columns are already coerced above, so they cannot
    # hold a formula-like string and are left alone.
    for col in df.columns:
        if pd.api.types.is_numeric_dtype(df[col]):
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
                    elif key in COST_COLUMNS:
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
        if col not in OPTIONAL_TEXT_COLUMNS and col not in {"price_status", "resource_id"}:
            warn(f"  [IMPORT] Missing column '{col}' added with default: {default}")


def _print_summary(df: pd.DataFrame) -> None:
    """
    Print a colour-coded cost summary to the terminal after export.
    Unpriced rows are counted and called out, and the total is labelled
    a lower bound whenever any exist — they are never summed as $0.
    """
    divider = "─" * 57

    highlight(f"\n{divider}")
    highlight(f"  COST SUMMARY — Estimated Monthly (USD)")
    highlight(divider)

    if "estimated_cost_usd" not in df.columns:
        warn("  No pricing data available.")
        highlight(divider + "\n")
        return

    costs    = pd.to_numeric(df["estimated_cost_usd"], errors="coerce")
    costed   = _costed_mask(df) & costs.notna()
    unpriced = ~costed
    total    = costs[costed].sum()
    n_unpriced = int(unpriced.sum())

    label = "Total (priced rows only — lower bound)" if n_unpriced else "Total"
    highlight(f"\n  {label}:  ${total:>12,.2f}\n")

    df_copy = df.copy()
    df_copy["_cost"]     = costs.where(costed)
    df_copy["_unpriced"] = unpriced

    # Breakdown by resource type (case-insensitive so one service is one line)
    if "resource_type" in df.columns:
        info("  By resource type:")
        df_copy["_type"] = df_copy["resource_type"].astype(str).str.lower()
        display = df_copy.groupby("_type")["resource_type"].first()
        by_type = (
            df_copy.groupby("_type")
            .agg(cost=("_cost", "sum"), unpriced=("_unpriced", "sum"), n=("_cost", "size"))
            .sort_values("cost", ascending=False)
        )
        for key, r in by_type.iterrows():
            rtype    = display[key]
            cost_str = f"${r['cost']:>10,.2f}"
            if r["unpriced"] == r["n"]:
                warn(f"    {rtype:<50} {'—':>11}  (UNPRICED: {int(r['n'])} row(s))")
            elif r["unpriced"]:
                warn(f"    {rtype:<50} {cost_str}  (+{int(r['unpriced'])} unpriced row(s))")
            else:
                info(f"    {rtype:<50} {cost_str}")

    # Breakdown by subscription (only if more than one)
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
                info(f"    {sub:<50} ${cost:>10,.2f}")

    if n_unpriced:
        warn(f"\n  {n_unpriced} of {len(df)} resource(s) have NO cost estimate "
             f"and are excluded from the total above.")
        if "price_status" in df.columns:
            for status, n in df.loc[unpriced, "price_status"].value_counts().items():
                warn(f"    {status:<20} {n}")
        warn("  Filter the price_status column in the CSV to see them.")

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
