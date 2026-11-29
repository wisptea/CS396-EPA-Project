import math

import pandas as pd
import numpy as np

try:  # SciPy powers the optional statistical tests; everything else works without it
    from scipy import stats as sp_stats
except ImportError:  # pragma: no cover
    sp_stats = None

SHORT_TON_TO_KG = 907.18474  # Exact EPA conversion factor per Phase 2 spec

# Verified EPA TRACI 2.2 air-emission characterization factors fallback
DEFAULT_TRACI_FACTORS = [
    {"traci_version": "2.2", "substance": "Carbon dioxide", "pollutant_key": "co2", "medium": "Air",
     "category": "Global Warming", "factor": 1.0, "unit": "kg CO2 eq / kg", "output_unit": "kg CO2 eq"},
    {"traci_version": "2.2", "substance": "Sulfur dioxide", "pollutant_key": "so2", "medium": "Air",
     "category": "Acidification", "factor": 1.0, "unit": "kg SO2 eq / kg", "output_unit": "kg SO2 eq"},
    {"traci_version": "2.2", "substance": "Nitrogen oxides", "pollutant_key": "nox", "medium": "Air",
     "category": "Acidification", "factor": 0.70, "unit": "kg SO2 eq / kg", "output_unit": "kg SO2 eq"},
    {"traci_version": "2.2", "substance": "Nitrogen oxides", "pollutant_key": "nox", "medium": "Air",
     "category": "Smog Formation", "factor": 24.8, "unit": "kg O3 eq / kg", "output_unit": "kg O3 eq"},
    {"traci_version": "2.2", "substance": "Sulfur dioxide", "pollutant_key": "so2", "medium": "Air",
     "category": "Human Health Particulate", "factor": 0.145, "unit": "kg PM2.5 eq / kg", "output_unit": "kg PM2.5 eq"},
    {"traci_version": "2.2", "substance": "Nitrogen oxides", "pollutant_key": "nox", "medium": "Air",
     "category": "Human Health Particulate", "factor": 0.0156, "unit": "kg PM2.5 eq / kg", "output_unit": "kg PM2.5 eq"},
]


TRACI_VERSION = "2.2"

# Variables offered for descriptive / grouped statistics (raw measures + derived indicators)
ANALYSIS_VARIABLES = [
    "co2_mass_short_tons", "so2_mass_short_tons", "nox_mass_short_tons",
    "gross_load_mwh", "heat_input_mmbtu", "sum_of_the_operating_time",
    "co2_intensity", "so2_intensity", "nox_intensity", "heat_rate",
    "operating_utilization_pct",
]


def calculate_derived_indicators(df):
    """
    Calculates normalized performance indicators while safely handling
    missing values and division by zero (returning NaN instead of 0).
    """
    df = df.copy()

    numeric_cols = [
        'gross_load_mwh', 'heat_input_mmbtu', 'co2_mass_short_tons',
        'so2_mass_short_tons', 'nox_mass_short_tons', 'sum_of_the_operating_time'
    ]
    for col in numeric_cols:
        if col in df.columns:
            df[col] = pd.to_numeric(df[col], errors='coerce')

    def safe_divide(numerator, denominator):
        num = df.get(numerator)
        den = df.get(denominator)
        if num is not None and den is not None:
            result = num / den
            result = result.replace([np.inf, -np.inf], np.nan)
            result[den <= 0] = np.nan
            return result
        return pd.Series([np.nan] * len(df), index=df.index)

    df['co2_intensity'] = safe_divide('co2_mass_short_tons', 'gross_load_mwh')
    df['so2_intensity'] = safe_divide('so2_mass_short_tons', 'gross_load_mwh')
    df['nox_intensity'] = safe_divide('nox_mass_short_tons', 'gross_load_mwh')
    df['heat_rate'] = safe_divide('heat_input_mmbtu', 'gross_load_mwh')

    # Operating utilization = operating hours / hours in the reporting year (8760, or 8784 in leap years)
    if 'sum_of_the_operating_time' in df.columns:
        hours_in_year = pd.Series(8760.0, index=df.index)
        if 'reporting_year' in df.columns:
            yr = pd.to_numeric(df['reporting_year'], errors='coerce')
            is_leap = ((yr % 4 == 0) & (yr % 100 != 0)) | (yr % 400 == 0)
            hours_in_year = hours_in_year.where(~is_leap, 8784.0)
        df['operating_utilization_pct'] = (df['sum_of_the_operating_time'] / hours_in_year) * 100.0
        df.loc[df['sum_of_the_operating_time'] < 0, 'operating_utilization_pct'] = np.nan

    # Year-over-year change per facility/unit when multi-year data exists
    if {'facility_id', 'unit_id', 'reporting_year', 'co2_mass_short_tons'}.issubset(df.columns):
        df['reporting_year'] = pd.to_numeric(df['reporting_year'], errors='coerce')
        df = df.sort_values(['facility_id', 'unit_id', 'reporting_year'])
        grp = df.groupby(['facility_id', 'unit_id'])
        prev_co2 = grp['co2_mass_short_tons'].shift(1)
        prev_year = grp['reporting_year'].shift(1)
        # A change is only defined against the previous calendar year; gaps stay missing (not zero).
        consecutive = (df['reporting_year'] - prev_year) == 1
        df['co2_yoy_abs_change'] = (df['co2_mass_short_tons'] - prev_co2).where(consecutive)
        df['co2_yoy_pct_change'] = pd.Series(
            np.where(
                consecutive & prev_co2.notna() & (prev_co2 > 0),
                ((df['co2_mass_short_tons'] - prev_co2) / prev_co2) * 100.0,
                np.nan
            ),
            index=df.index,
        )

    return df


def get_missing_value_summary(df):
    """Returns missing value counts and percentages for each variable."""
    missing_counts = df.isnull().sum()
    missing_percentage = (df.isnull().mean() * 100).round(2)
    summary_df = pd.DataFrame({
        'missing_count': missing_counts.astype(int),
        'missing_percentage': missing_percentage
    })
    return summary_df.to_dict(orient='index')


def compute_descriptive_stats(df, variable):
    """
    Computes full descriptive statistics required by Phase 2 Section 4.2:
    count, missing count, min, max, mean, median, std, Q1, Q3, IQR, P10, P90.
    """
    if variable not in df.columns:
        return None

    series = pd.to_numeric(df[variable], errors='coerce')
    missing_count = int(series.isna().sum())
    valid = series.dropna()

    if valid.empty:
        return {
            "variable": variable,
            "count": 0,
            "missing_count": missing_count,
            "min": None,
            "max": None,
            "mean": None,
            "median": None,
            "std": None,
            "q1": None,
            "q3": None,
            "iqr": None,
            "p10": None,
            "p90": None,
        }

    q1 = float(valid.quantile(0.25))
    q3 = float(valid.quantile(0.75))
    return {
        "variable": variable,
        "count": int(valid.count()),
        "missing_count": missing_count,
        "min": round(float(valid.min()), 4),
        "max": round(float(valid.max()), 4),
        "mean": round(float(valid.mean()), 4),
        "median": round(float(valid.median()), 4),
        "std": round(float(valid.std(ddof=1)), 4) if len(valid) > 1 else 0.0,
        "q1": round(q1, 4),
        "q3": round(q3, 4),
        "iqr": round(q3 - q1, 4),
        "p10": round(float(valid.quantile(0.10)), 4),
        "p90": round(float(valid.quantile(0.90)), 4),
    }


def compute_grouped_stats(df, group_by, variable):
    """Computes grouped count, sum, mean, median, min, max for a variable."""
    if group_by not in df.columns or variable not in df.columns:
        return []

    temp = df[[group_by, variable]].copy()
    temp[variable] = pd.to_numeric(temp[variable], errors='coerce')
    temp = temp.dropna(subset=[group_by, variable])
    if temp.empty:
        return []

    grouped = (
        temp.groupby(group_by)[variable]
        .agg(
            count='count',
            total='sum',
            mean='mean',
            median='median',
            min='min',
            max='max'
        )
        .reset_index()
        .sort_values('total', ascending=False)
    )

    records = []
    for _, row in grouped.iterrows():
        records.append({
            "group": str(row[group_by]),
            "count": int(row["count"]),
            "total": round(float(row["total"]), 4),
            "mean": round(float(row["mean"]), 4),
            "median": round(float(row["median"]), 4),
            "min": round(float(row["min"]), 4),
            "max": round(float(row["max"]), 4),
        })
    return records


def compute_all_descriptive_stats(df, variables=None):
    """Descriptive statistics for every analysis variable present in the dataset."""
    out = {}
    for var in (variables or ANALYSIS_VARIABLES):
        if var in df.columns:
            out[var] = compute_descriptive_stats(df, var)
    return out


def compute_all_grouped_stats(df, group_by, variables=None, limit=50):
    """Grouped statistics (Section 4.2) for every analysis variable, top `limit` groups each."""
    out = {}
    for var in (variables or ANALYSIS_VARIABLES):
        if var in df.columns:
            out[var] = compute_grouped_stats(df, group_by, var)[:limit]
    return out


def summarize_selection(df):
    """Section 4.1: number of selected records, facilities, units and years, plus usable variables."""
    def _nunique_pairs(cols):
        if all(c in df.columns for c in cols):
            return int(df[cols].dropna().drop_duplicates().shape[0])
        return 0

    years = []
    if 'reporting_year' in df.columns:
        yrs = pd.to_numeric(df['reporting_year'], errors='coerce').dropna().astype(int)
        years = sorted(int(y) for y in yrs.unique())

    return {
        "records": int(len(df)),
        "facilities": int(df['facility_id'].nunique()) if 'facility_id' in df.columns else 0,
        "units": _nunique_pairs(['facility_id', 'unit_id']),
        "years": years,
        "year_count": len(years),
        "year_min": years[0] if years else None,
        "year_max": years[-1] if years else None,
        "variables_available": [v for v in ANALYSIS_VARIABLES if v in df.columns],
    }


def select_traci_factors(db_factors=None, traci_version=TRACI_VERSION):
    """Chooses the TRACI factor rows to apply: qualifying database rows, else the verified fallback.

    Returns (factors, source) where source is "database" or "built-in fallback".
    """
    factors_to_use = []
    seen = set()
    if db_factors:
        for f in db_factors:
            medium = str(f.get("medium") or "Air").strip().lower()
            if "air" not in medium:
                continue  # Phase 2 uses air-emission factors only
            row_version = str(f.get("traci_version") or traci_version).strip()
            if str(traci_version) not in row_version:
                continue
            try:
                factor_value = float(f.get("factor"))
            except (TypeError, ValueError):
                continue
            if not f.get("category"):
                continue
            sub = str(f.get("substance", "")).strip().lower()
            if sub in ("carbon dioxide", "co2"):
                pkey = "co2"
            elif sub in ("sulfur dioxide", "so2"):
                pkey = "so2"
            elif sub in ("nitrogen oxides", "nox"):
                pkey = "nox"
            else:
                continue
            dedupe_key = (pkey, f.get("category"))
            if dedupe_key in seen:
                continue
            seen.add(dedupe_key)
            unit_str = str(f.get("unit", ""))
            out_unit = unit_str.split("/")[0].strip() if "/" in unit_str else unit_str
            factors_to_use.append({
                "traci_version": row_version,
                "substance": f.get("substance"),
                "pollutant_key": pkey,
                "medium": f.get("medium") or "Air",
                "category": f.get("category"),
                "factor": factor_value,
                "unit": unit_str,
                "output_unit": out_unit,
            })

    factor_source = "database"
    if not factors_to_use:
        factors_to_use = DEFAULT_TRACI_FACTORS
        factor_source = "built-in fallback"
    return factors_to_use, factor_source


def compute_traci_impacts(df, db_factors=None, traci_version=TRACI_VERSION):
    """
    Implements Phase 2 Section 4.6 TRACI impact assessment:
    1. Convert short tons to kg using 1 short ton = 907.18474 kg.
    2. Match verified TRACI 2.2 air-emission factors for CO2, SO2, NOx.
    3. Multiply mass_kg * factor and sum within each impact category separately.
    4. Compute optional impact intensity per MWh when gross_load_mwh > 0.

    Database factors are used only when they are air-medium rows for the requested TRACI
    version; duplicates of the same pollutant/category are ignored so nothing is double
    counted. The built-in verified fallback is used only if no database factor qualifies,
    and the result says which source was used.
    """
    co2_tons = float(pd.to_numeric(df.get('co2_mass_short_tons', pd.Series(dtype=float)), errors='coerce').fillna(0.0).sum())
    so2_tons = float(pd.to_numeric(df.get('so2_mass_short_tons', pd.Series(dtype=float)), errors='coerce').fillna(0.0).sum())
    nox_tons = float(pd.to_numeric(df.get('nox_mass_short_tons', pd.Series(dtype=float)), errors='coerce').fillna(0.0).sum())
    gross_load_mwh = float(pd.to_numeric(df.get('gross_load_mwh', pd.Series(dtype=float)), errors='coerce').fillna(0.0).sum())

    mass_kg = {
        "co2": co2_tons * SHORT_TON_TO_KG,
        "so2": so2_tons * SHORT_TON_TO_KG,
        "nox": nox_tons * SHORT_TON_TO_KG,
    }

    factors_to_use, factor_source = select_traci_factors(db_factors, traci_version)

    categories = {}
    audit_trail = []

    for item in factors_to_use:
        pkey = item["pollutant_key"]
        m_kg = mass_kg[pkey]
        impact_val = m_kg * item["factor"]
        cat = item["category"]

        if cat not in categories:
            categories[cat] = {
                "category": cat,
                "total_impact": 0.0,
                "output_unit": item["output_unit"],
                "traci_version": item["traci_version"],
                "contributions": []
            }

        categories[cat]["total_impact"] += impact_val
        categories[cat]["contributions"].append({
            "pollutant": pkey.upper(),
            "substance": item["substance"],
            "medium": item["medium"],
            "mass_kg": round(m_kg, 4),
            "factor": item["factor"],
            "factor_unit": item["unit"],
            "traci_version": item["traci_version"],
            "impact_value": round(impact_val, 4),
            "output_unit": item["output_unit"]
        })

        audit_trail.append({
            "category": cat,
            "pollutant": pkey.upper(),
            "substance": item["substance"],
            "medium": item["medium"],
            "traci_version": item["traci_version"],
            "factor": item["factor"],
            "factor_unit": item["unit"],
            "mass_short_tons": round(m_kg / SHORT_TON_TO_KG, 4),
            "mass_kg": round(m_kg, 4),
            "impact_value": round(impact_val, 4),
            "output_unit": item["output_unit"]
        })

    for cat_obj in categories.values():
        total_imp = cat_obj["total_impact"]
        cat_obj["total_impact"] = round(total_imp, 4)
        if gross_load_mwh > 0:
            cat_obj["impact_intensity_per_mwh"] = round(total_imp / gross_load_mwh, 6)
            cat_obj["intensity_unit"] = f"{cat_obj['output_unit']} / MWh"
        else:
            cat_obj["impact_intensity_per_mwh"] = None
            cat_obj["intensity_unit"] = f"{cat_obj['output_unit']} / MWh"

    return {
        "traci_version": str(traci_version),
        "factor_source": factor_source,
        "conversion_factor_kg_per_short_ton": SHORT_TON_TO_KG,
        "records_aggregated": int(len(df)),
        "total_gross_load_mwh": round(gross_load_mwh, 4),
        "pollutant_masses_short_tons": {
            "CO2": round(co2_tons, 4),
            "SO2": round(so2_tons, 4),
            "NOx": round(nox_tons, 4),
        },
        "pollutant_masses_kg": {
            "CO2": round(mass_kg["co2"], 4),
            "SO2": round(mass_kg["so2"], 4),
            "NOx": round(mass_kg["nox"], 4),
        },
        "categories": list(categories.values()),
        "factors_used": audit_trail,
        "disclaimer": (
            "TRACI results represent potential environmental or health impacts for comparative evaluation; "
            "they do not measure actual illness, local exposure, or proven environmental damage."
        )
    }


# =============================================================================
# Grouping dimensions shared by grouped statistics, rankings and comparisons
# =============================================================================
GROUP_DIMENSIONS = {
    "state": "state",
    "fuel": "primary_fuel_type",
    "unit_type": "unit_type",
    "year": "reporting_year",
    "facility": "facility_label",
    "unit": "unit_label",
    "so2_control": "so2_control_status",
    "nox_control": "nox_control_status",
}

_NO_CONTROL_VALUES = {"", "none", "n/a", "na", "nan", "null"}


def add_group_labels(df):
    """Adds readable facility/unit labels and with/without-control status columns."""
    df = df.copy()
    if {"facility_name", "facility_id"}.issubset(df.columns):
        df["facility_label"] = (
            df["facility_name"].fillna("Unnamed facility").astype(str)
            + " (ID " + df["facility_id"].astype(str) + ")"
        )
        if "unit_id" in df.columns:
            df["unit_label"] = df["facility_label"] + " / Unit " + df["unit_id"].astype(str)
    for src, dst, name in (
        ("so2_controls", "so2_control_status", "SO2"),
        ("nox_controls", "nox_control_status", "NOx"),
    ):
        if src in df.columns:
            text = df[src].fillna("").astype(str).str.strip().str.lower()
            has_control = ~text.isin(_NO_CONTROL_VALUES)
            df[dst] = np.where(has_control, f"With {name} control", f"Without {name} control")
    return df


def _group_values(df, dimension):
    """The grouping column as clean strings (missing groups stay missing)."""
    col = GROUP_DIMENSIONS.get(dimension)
    if col is None or col not in df.columns:
        return None
    values = df[col]
    if dimension == "year":
        values = pd.to_numeric(values, errors="coerce").astype("Int64")
    values = values.astype("string").str.strip()
    return values.where(values.notna() & (values != ""), other=pd.NA)


def list_groups(df, dimension, limit=1000):
    """Groups available for a dimension with their record counts (for comparison pickers)."""
    values = _group_values(df, dimension)
    if values is None:
        return []
    counts = values.dropna().value_counts()
    rows = [{"group": str(k), "records": int(v)} for k, v in counts.items()]
    if dimension in ("so2_control", "nox_control"):
        rows.sort(key=lambda r: (not r["group"].startswith("With "), r["group"]))
    elif dimension == "year":
        rows.sort(key=lambda r: r["group"])
    else:
        rows.sort(key=lambda r: (-r["records"], r["group"]))
    return rows[:limit]


# =============================================================================
# TRACI impacts broken down by group (Section 4.6: by facility, unit, state, fuel, or year)
# =============================================================================
def compute_traci_by_group(df, group_col, db_factors=None, traci_version=TRACI_VERSION, limit=50):
    """Applies the same TRACI calculation to every group, vectorised.

    Each category keeps its own unit; categories are never added together.
    """
    factors, source = select_traci_factors(db_factors, traci_version)
    categories = []
    for f in factors:
        if not any(c["category"] == f["category"] for c in categories):
            categories.append({"category": f["category"], "output_unit": f["output_unit"]})

    if group_col not in df.columns or df.empty:
        return {"categories": categories, "rows": [], "factor_source": source, "groups_total": 0}

    work = pd.DataFrame({"group": df[group_col].astype("string")})
    for key, col in (("co2", "co2_mass_short_tons"), ("so2", "so2_mass_short_tons"),
                     ("nox", "nox_mass_short_tons"), ("load", "gross_load_mwh")):
        work[key] = pd.to_numeric(df[col], errors="coerce") if col in df.columns else np.nan
    work = work.dropna(subset=["group"])
    work = work[work["group"].str.strip() != ""]
    if work.empty:
        return {"categories": categories, "rows": [], "factor_source": source, "groups_total": 0}

    agg = work.groupby("group").agg(
        records=("co2", "size"), co2=("co2", "sum"), so2=("so2", "sum"),
        nox=("nox", "sum"), load=("load", "sum"),
    )

    rows = []
    for group, r in agg.iterrows():
        kg = {k: float(r[k]) * SHORT_TON_TO_KG for k in ("co2", "so2", "nox")}
        load = float(r["load"])
        cats = {}
        for f in factors:
            entry = cats.setdefault(f["category"], {"total_impact": 0.0, "output_unit": f["output_unit"]})
            entry["total_impact"] += kg[f["pollutant_key"]] * f["factor"]
        for entry in cats.values():
            total = entry["total_impact"]
            entry["impact_intensity_per_mwh"] = round(total / load, 6) if load > 0 else None
            entry["total_impact"] = round(total, 4)
        rows.append({
            "group": str(group),
            "records": int(r["records"]),
            "gross_load_mwh": round(load, 4),
            "impacts": cats,
        })

    sort_cat = "Global Warming" if any(c["category"] == "Global Warming" for c in categories) else categories[0]["category"]
    rows.sort(key=lambda x: x["impacts"].get(sort_cat, {}).get("total_impact", 0.0), reverse=True)
    return {
        "categories": categories,
        "rows": rows[:limit],
        "factor_source": source,
        "traci_version": str(traci_version),
        "sorted_by": sort_cat,
        "groups_total": len(rows),
    }


# =============================================================================
# Rankings (Section 4.4 / 4.5): high- and low-emitting facilities, units, states, ...
# =============================================================================
RANK_METRICS = {
    "co2_mass_short_tons": {"kind": "sum", "col": "co2_mass_short_tons", "label": "Total CO2 mass (short tons)"},
    "so2_mass_short_tons": {"kind": "sum", "col": "so2_mass_short_tons", "label": "Total SO2 mass (short tons)"},
    "nox_mass_short_tons": {"kind": "sum", "col": "nox_mass_short_tons", "label": "Total NOx mass (short tons)"},
    "gross_load_mwh": {"kind": "sum", "col": "gross_load_mwh", "label": "Total gross load (MWh)"},
    "heat_input_mmbtu": {"kind": "sum", "col": "heat_input_mmbtu", "label": "Total heat input (MMBtu)"},
    "co2_intensity": {"kind": "ratio", "num": "co2_mass_short_tons", "den": "gross_load_mwh",
                      "label": "CO2 intensity (short tons / MWh)"},
    "so2_intensity": {"kind": "ratio", "num": "so2_mass_short_tons", "den": "gross_load_mwh",
                      "label": "SO2 intensity (short tons / MWh)"},
    "nox_intensity": {"kind": "ratio", "num": "nox_mass_short_tons", "den": "gross_load_mwh",
                      "label": "NOx intensity (short tons / MWh)"},
    "heat_rate": {"kind": "ratio", "num": "heat_input_mmbtu", "den": "gross_load_mwh",
                  "label": "Heat rate (MMBtu / MWh)"},
}


def compute_rankings(df, dimension, metric, top_n=10):
    """Ranks groups by a metric and returns the highest and lowest `top_n`.

    Totals are sums per group. Intensities and heat rate are load-weighted (sum of numerator
    divided by sum of gross load) using only records with gross load > 0, so a missing or zero
    load never turns into a zero intensity.
    """
    spec = RANK_METRICS.get(metric)
    groups = _group_values(df, dimension)
    if spec is None or groups is None:
        return None

    work = pd.DataFrame({"group": groups})
    if spec["kind"] == "sum":
        work["value"] = pd.to_numeric(df.get(spec["col"]), errors="coerce")
        valid = work.dropna(subset=["group", "value"])
        agg = valid.groupby("group")["value"].agg(total="sum", records="count")
        agg["value"] = agg["total"]
    else:
        work["num"] = pd.to_numeric(df.get(spec["num"]), errors="coerce")
        work["den"] = pd.to_numeric(df.get(spec["den"]), errors="coerce")
        valid = work.dropna(subset=["group", "num", "den"])
        valid = valid[valid["den"] > 0]
        agg = valid.groupby("group").agg(num=("num", "sum"), den=("den", "sum"), records=("num", "count"))
        agg["value"] = agg["num"] / agg["den"]

    agg = agg.replace([np.inf, -np.inf], np.nan).dropna(subset=["value"])
    if agg.empty:
        return {"dimension": dimension, "metric": metric, "metric_label": spec["label"],
                "kind": spec["kind"], "groups_ranked": 0, "highest": [], "lowest": [], "total": None}

    agg = agg.sort_values("value", ascending=False)
    grand_total = float(agg["value"].sum()) if spec["kind"] == "sum" else None
    n = len(agg)

    def _row(position, name, r):
        row = {
            "rank": position,
            "group": str(name),
            "value": round(float(r["value"]), 6),
            "records": int(r["records"]),
        }
        if grand_total:
            row["share_of_total_pct"] = round(float(r["value"]) / grand_total * 100.0, 3)
        return row

    ranked = [_row(i + 1, name, r) for i, (name, r) in enumerate(agg.iterrows())]
    top_n = max(1, min(int(top_n), 50))
    return {
        "dimension": dimension,
        "metric": metric,
        "metric_label": spec["label"],
        "kind": spec["kind"],
        "groups_ranked": n,
        "highest": ranked[:top_n],
        "lowest": list(reversed(ranked[-top_n:])),
        "total": round(grand_total, 4) if grand_total is not None else None,
        "note": (
            "Totals are summed over the selected records."
            if spec["kind"] == "sum" else
            "Load-weighted: sum of the numerator divided by sum of gross load, using records with gross load > 0."
        ),
    }


# =============================================================================
# Comparisons (Section 4.5): two groups, absolute / percentage differences, optional tests
# =============================================================================
def _basic_stats(values):
    n = int(len(values))
    if n == 0:
        return {"n": 0, "mean": None, "median": None, "std": None, "min": None, "max": None, "sum": None}
    return {
        "n": n,
        "mean": round(float(values.mean()), 6),
        "median": round(float(values.median()), 6),
        "std": round(float(values.std(ddof=1)), 6) if n > 1 else None,
        "min": round(float(values.min()), 6),
        "max": round(float(values.max()), 6),
        "sum": round(float(values.sum()), 6),
    }


def _safe_p(p):
    return None if p is None or (isinstance(p, float) and math.isnan(p)) else round(float(p), 6)


def _welch_test(a, b):
    """Welch two-sample t-test and 95% CI for the difference in means (B minus A)."""
    if sp_stats is None or len(a) < 2 or len(b) < 2:
        return None
    va, vb = float(a.var(ddof=1)), float(b.var(ddof=1))
    na, nb = len(a), len(b)
    se2 = va / na + vb / nb
    if se2 <= 0:
        return None
    se = math.sqrt(se2)
    diff = float(b.mean() - a.mean())
    denom = ((va / na) ** 2) / (na - 1) + ((vb / nb) ** 2) / (nb - 1)
    dof = se2 ** 2 / denom if denom > 0 else float(na + nb - 2)
    t_stat = diff / se
    p_val = float(2 * sp_stats.t.sf(abs(t_stat), dof))
    t_crit = float(sp_stats.t.ppf(0.975, dof))
    return {
        "t_statistic": round(t_stat, 4),
        "p_value": _safe_p(p_val),
        "ci95_diff_low": round(diff - t_crit * se, 6),
        "ci95_diff_high": round(diff + t_crit * se, 6),
    }


def _mann_whitney(a, b):
    if sp_stats is None or len(a) < 2 or len(b) < 2:
        return None
    try:
        res = sp_stats.mannwhitneyu(a, b, alternative="two-sided")
        return {"u_statistic": round(float(res.statistic), 4), "p_value": _safe_p(float(res.pvalue))}
    except ValueError:  # e.g. all values identical
        return None


def _fmt_p(p):
    return "p < 0.001" if p is not None and p < 0.001 else f"p = {p:.3f}"


def _interpret(variable, name_a, name_b, stats_a, stats_b, pct_diff, welch, mwu):
    label = variable.replace("_", " ")
    if stats_a["n"] < 2 or stats_b["n"] < 2:
        return (f"There are not enough records with a valid {label} (need at least 2 in each group) "
                "to test whether the groups differ.")
    if stats_a["mean"] is None or stats_b["mean"] is None:
        return f"{label} is missing for one of the groups."

    direction = "higher" if stats_b["mean"] > stats_a["mean"] else "lower"
    if stats_b["mean"] == stats_a["mean"]:
        lead = f"The average {label} is identical in {name_a} and {name_b}."
    elif pct_diff is None:
        lead = (f"The average {label} is {direction} in {name_b} "
                f"({stats_b['mean']:,.4g}) than in {name_a} ({stats_a['mean']:,.4g}).")
    else:
        lead = (f"On average, {name_b} has {abs(pct_diff):,.1f}% {direction} {label} than {name_a} "
                f"({stats_b['mean']:,.4g} vs {stats_a['mean']:,.4g}).")

    if welch is None and mwu is None:
        return lead + (" Statistical tests were not run (SciPy is not installed, or the values do not vary)."
                       if sp_stats is None else " The values do not vary enough to run a statistical test.")

    sig_w = welch is not None and welch["p_value"] is not None and welch["p_value"] < 0.05
    sig_m = mwu is not None and mwu["p_value"] is not None and mwu["p_value"] < 0.05
    pieces = []
    if welch is not None and welch["p_value"] is not None:
        pieces.append(f"Welch t-test {_fmt_p(welch['p_value'])}")
    if mwu is not None and mwu["p_value"] is not None:
        pieces.append(f"Mann-Whitney {_fmt_p(mwu['p_value'])}")
    tests = " and ".join(pieces)

    if sig_w and sig_m:
        verdict = f"Both tests ({tests}) suggest the difference is unlikely to be due to chance alone."
    elif sig_w or sig_m:
        verdict = (f"The tests disagree ({tests}); emissions data are usually skewed, so treat the result "
                   "as suggestive and check the distributions.")
    else:
        verdict = (f"Neither test ({tests}) shows a difference that is clearly larger than ordinary "
                   "record-to-record variation.")
    return f"{lead} {verdict}"


COMPARISON_ASSUMPTIONS = [
    "Each record (one unit in one reporting year) is treated as an independent observation. Records from the "
    "same unit in different years are related, so p-values can look more convincing than they should.",
    "Percentage difference is (mean of Group B − mean of Group A) ÷ mean of Group A × 100; it is left undefined "
    "when the Group A mean is zero or missing.",
    "The Welch t-test compares means and does not assume equal variances, but it is sensitive to extreme values. "
    "The Mann-Whitney test compares the overall ranking of values and is more robust to skewed emissions data.",
    "A statistically significant difference describes these groups only; it does not show that the grouping "
    "characteristic caused the difference. Units with and without a control can also differ in size, fuel and age.",
    "A record with a missing value for a variable is left out of that variable's comparison; it is never counted as zero.",
]


def compare_groups(df, dimension, group_a, group_b, db_factors=None):
    """Compares two groups on every analysis variable and on each TRACI impact category."""
    values = _group_values(df, dimension)
    if values is None:
        return None
    mask_a = (values == str(group_a)).fillna(False).to_numpy(dtype=bool)
    mask_b = (values == str(group_b)).fillna(False).to_numpy(dtype=bool)
    df_a, df_b = df[mask_a], df[mask_b]
    if df_a.empty or df_b.empty:
        return {"empty_groups": [g for g, d in ((group_a, df_a), (group_b, df_b)) if d.empty]}

    variables = {}
    for var in ANALYSIS_VARIABLES:
        if var not in df.columns:
            continue
        a = pd.to_numeric(df_a[var], errors="coerce").dropna()
        b = pd.to_numeric(df_b[var], errors="coerce").dropna()
        sa, sb = _basic_stats(a), _basic_stats(b)

        abs_diff = pct_diff = None
        if sa["mean"] is not None and sb["mean"] is not None:
            abs_diff = round(sb["mean"] - sa["mean"], 6)
            if sa["mean"] != 0:
                pct_diff = round((sb["mean"] - sa["mean"]) / abs(sa["mean"]) * 100.0, 3)

        welch, mwu = _welch_test(a, b), _mann_whitney(a, b)
        variables[var] = {
            "group_a": sa,
            "group_b": sb,
            "mean_abs_diff": abs_diff,
            "mean_pct_diff": pct_diff,
            "median_abs_diff": (round(sb["median"] - sa["median"], 6)
                                if sa["median"] is not None and sb["median"] is not None else None),
            "welch_t_test": welch,
            "mann_whitney_u": mwu,
            "interpretation": _interpret(var, str(group_a), str(group_b), sa, sb, pct_diff, welch, mwu),
        }

    impacts_a = compute_traci_impacts(df_a, db_factors=db_factors)
    impacts_b = compute_traci_impacts(df_b, db_factors=db_factors)
    map_a = {c["category"]: c for c in impacts_a["categories"]}
    map_b = {c["category"]: c for c in impacts_b["categories"]}
    traci_rows = []
    for cat, ca in map_a.items():
        cb = map_b.get(cat)
        if cb is None:
            continue
        diff = round(cb["total_impact"] - ca["total_impact"], 4)
        pct = round(diff / ca["total_impact"] * 100.0, 3) if ca["total_impact"] else None
        ia, ib = ca.get("impact_intensity_per_mwh"), cb.get("impact_intensity_per_mwh")
        traci_rows.append({
            "category": cat,
            "output_unit": ca["output_unit"],
            "group_a_total": ca["total_impact"],
            "group_b_total": cb["total_impact"],
            "abs_diff": diff,
            "pct_diff": pct,
            "group_a_intensity": ia,
            "group_b_intensity": ib,
            "intensity_unit": ca.get("intensity_unit"),
            "intensity_pct_diff": (round((ib - ia) / ia * 100.0, 3)
                                   if ia not in (None, 0) and ib is not None else None),
        })

    return {
        "dimension": dimension,
        "group_a": str(group_a),
        "group_b": str(group_b),
        "records_a": int(len(df_a)),
        "records_b": int(len(df_b)),
        "variables": variables,
        "traci": traci_rows,
        "traci_version": impacts_a["traci_version"],
        "factor_source": impacts_a["factor_source"],
        "tests_available": sp_stats is not None,
        "assumptions": COMPARISON_ASSUMPTIONS,
    }