import pandas as pd
import numpy as np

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

    # Operating utilization (assuming 8760 hours/year max for annual data)
    if 'sum_of_the_operating_time' in df.columns:
        df['operating_utilization_pct'] = (df['sum_of_the_operating_time'] / 8760.0) * 100.0
        df.loc[df['sum_of_the_operating_time'] < 0, 'operating_utilization_pct'] = np.nan

    # Year-over-year change per facility/unit when multi-year data exists
    if {'facility_id', 'unit_id', 'reporting_year', 'co2_mass_short_tons'}.issubset(df.columns):
        df = df.sort_values(['facility_id', 'unit_id', 'reporting_year'])
        prev_co2 = df.groupby(['facility_id', 'unit_id'])['co2_mass_short_tons'].shift(1)
        df['co2_yoy_abs_change'] = df['co2_mass_short_tons'] - prev_co2
        df['co2_yoy_pct_change'] = np.where(
            (prev_co2.notna()) & (prev_co2 > 0),
            ((df['co2_mass_short_tons'] - prev_co2) / prev_co2) * 100.0,
            np.nan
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


def compute_traci_impacts(df, db_factors=None):
    """
    Implements Phase 2 Section 4.6 TRACI impact assessment:
    1. Convert short tons to kg using 1 short ton = 907.18474 kg.
    2. Match verified TRACI 2.2 air-emission factors for CO2, SO2, NOx.
    3. Multiply mass_kg * factor and sum within each impact category separately.
    4. Compute optional impact intensity per MWh when gross_load_mwh > 0.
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

    factors_to_use = []
    if db_factors:
        for f in db_factors:
            sub = str(f.get("substance", "")).strip().lower()
            if sub in ("carbon dioxide", "co2"):
                pkey = "co2"
            elif sub in ("sulfur dioxide", "so2"):
                pkey = "so2"
            elif sub in ("nitrogen oxides", "nox"):
                pkey = "nox"
            else:
                continue
            unit_str = str(f.get("unit", ""))
            out_unit = unit_str.split("/")[0].strip() if "/" in unit_str else unit_str
            factors_to_use.append({
                "traci_version": str(f.get("traci_version") or "2.2"),
                "substance": f.get("substance"),
                "pollutant_key": pkey,
                "medium": f.get("medium") or "Air",
                "category": f.get("category"),
                "factor": float(f.get("factor")),
                "unit": unit_str,
                "output_unit": out_unit,
            })

    if not factors_to_use:
        factors_to_use = DEFAULT_TRACI_FACTORS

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