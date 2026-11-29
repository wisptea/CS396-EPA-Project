import os
import pandas as pd
import mysql.connector
from dotenv import load_dotenv
from urllib.parse import urlparse

load_dotenv()

SHORT_TON_TO_KG = 907.18474


def get_connection():
    db_url = os.getenv("MYSQL_URL") or os.getenv("DATABASE_URL")
    if db_url:
        parsed = urlparse(db_url)
        return mysql.connector.connect(
            host=parsed.hostname or "localhost",
            port=parsed.port or 3306,
            user=parsed.username or "root",
            password=parsed.password or "",
            database=(parsed.path or "/epadata").lstrip("/"),
            allow_local_infile=True,
            use_pure=True,
        )

    return mysql.connector.connect(
        host=os.getenv("DB_HOST", "localhost"),
        port=int(os.getenv("DB_PORT", 3306)),
        user=os.getenv("DB_USER", "root"),
        password=os.getenv("DB_PASSWORD", ""),
        database=os.getenv("DB_NAME", "epadata"),
        allow_local_infile=True,
        use_pure=True,
    )


conn = get_connection()
cursor = conn.cursor(dictionary=True)
print("Connected to MySQL!")

FACILITIES_FILE = "data/seed/clean_facilities.parquet"
UNITS_FILE = "data/seed/clean_units.parquet"
EMISSIONS_FILE = "data/seed/clean_annual_records.parquet"
METADATA_FILE = "data/seed/clean_datasets_metadata.parquet"
TRACI_FILE = "data/seed/clean_traci_factors.parquet"
HOURLY_EMISSIONS_FILE = "data/seed/clean_hourly_emissions.parquet"
DAILY_EMISSIONS_FILE = "data/seed/clean_daily_emissions.parquet"


def normalize_df_columns(df):
    df.columns = df.columns.str.strip().str.lower()
    return df


def resolve_metadata_id(cursor, granularity, default_name):
    cursor.execute(
        "SELECT metadata_id FROM Dataset_Metadata WHERE granularity = %s ORDER BY metadata_id DESC LIMIT 1",
        (granularity,),
    )
    row = cursor.fetchone()
    if row:
        return row["metadata_id"]

    cursor.execute(
        "SELECT metadata_id FROM Dataset_Metadata ORDER BY metadata_id DESC LIMIT 1"
    )
    any_row = cursor.fetchone()
    if any_row:
        return any_row["metadata_id"]

    cursor.execute(
        "INSERT INTO Dataset_Metadata (dataset_name, data_source, granularity, notes) VALUES (%s, %s, %s, %s)",
        (default_name, "EPA CAMPD", granularity, "Auto-created batch metadata during seed load."),
    )
    return cursor.lastrowid


# -----------------------------
# 1. SEED MEASUREMENT METHODS
# -----------------------------
seed_methods = [
    ("CEMS", "Continuous Emission Monitoring System", "Direct real-time measurement via installed stack monitors.", "Primary"),
    ("SUB", "Missing Data Substitution", "EPA Part 75 conservative value substitution for system downtime.", "Substitute"),
    ("APP_D", "Appendix D Fuel Sampling", "Mass flow meter and fuel sampling protocol for oil/gas units.", "Calculated"),
    ("APP_E", "Appendix E NOx Estimation", "Mass flow meter/correlation curve method for gas-fired peaking units.", "Calculated"),
    ("DEFAULT", "Default Emission Factor", "Standard default EPA emission factor applied based on fuel type.", "Estimated"),
]

methods_sql = """
INSERT IGNORE INTO Measurement_Methods (
    method_code, method_name, method_description, data_tier
) VALUES (%s, %s, %s, %s)
"""
cursor.executemany(methods_sql, seed_methods)
conn.commit()
print(f"Seeded {len(seed_methods)} measurement methods.")


# -----------------------------
# 2. LOAD DATASET METADATA
# -----------------------------
if os.path.exists(METADATA_FILE):
    metadata_df = pd.read_parquet(METADATA_FILE)
    metadata_df = normalize_df_columns(metadata_df)
    metadata_df = metadata_df.astype(object).where(pd.notnull(metadata_df), None)

    metadata_sql = """
    INSERT IGNORE INTO Dataset_Metadata (
        dataset_name, data_source, reporting_year, granularity, processed_date,
        original_filename, raw_records_count, accepted_records_count, rejected_records_count, notes
    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
    """

    metadata_records = [
        (
            row.get("dataset_name"),
            row.get("data_source"),
            row.get("reporting_year"),
            row.get("granularity", "Annual"),
            row.get("processed_date"),
            row.get("original_filename"),
            row.get("raw_records_count"),
            row.get("accepted_records_count"),
            row.get("rejected_records_count"),
            row.get("notes"),
        )
        for _, row in metadata_df.iterrows()
    ]
    cursor.executemany(metadata_sql, metadata_records)
    conn.commit()
    print(f"Loaded {len(metadata_records)} metadata records.")


# -----------------------------
# 3. LOAD TRACI FACTORS
# -----------------------------
if os.path.exists(TRACI_FILE):
    traci_df = pd.read_parquet(TRACI_FILE)
    traci_df = normalize_df_columns(traci_df)
    traci_df = traci_df.astype(object).where(pd.notnull(traci_df), None)

    traci_sql = """
    INSERT IGNORE INTO TRACI_Factors (
        traci_version, substance, cas_number, medium, category, factor, unit
    ) VALUES (%s, %s, %s, %s, %s, %s, %s)
    """

    traci_records = []
    category_mappings = [
        ("global_climate_air", "Global Warming", "kg CO2 eq / kg"),
        ("acidification_air", "Acidification", "kg SO2 eq / kg"),
        ("photochemical_oxidation_formation_air", "Smog Formation", "kg O3 eq / kg"),
        ("ozone_depletion_air", "Ozone Depletion", "kg CFC-11 eq / kg"),
        ("hh_particulate_air", "Human Health Particulate", "kg PM2.5 eq / kg"),
    ]

    for _, row in traci_df.iterrows():
        substance = row.get("substance_name") or row.get("substance")
        cas_number = row.get("cas_#") or row.get("formatted_cas_#") or row.get("cas_number")
        if not substance:
            continue

        for col_prefix, category_name, unit_str in category_mappings:
            matching_cols = [c for c in traci_df.columns if col_prefix in c]
            if matching_cols:
                factor_val = row.get(matching_cols[0])
                if factor_val is not None and not pd.isna(factor_val):
                    try:
                        traci_records.append((
                            "2.2",
                            str(substance).strip(),
                            str(cas_number).strip() if cas_number else None,
                            "Air",
                            category_name,
                            float(factor_val),
                            unit_str,
                        ))
                    except ValueError:
                        pass

    if traci_records:
        cursor.executemany(traci_sql, traci_records)
        conn.commit()
    print(f"Loaded {len(traci_records)} TRACI factors.")


# -----------------------------
# 4. LOAD FACILITIES
# -----------------------------
if os.path.exists(FACILITIES_FILE):
    facilities_df = pd.read_parquet(FACILITIES_FILE)
    facilities_df = normalize_df_columns(facilities_df)
    facilities_df = facilities_df.astype(object).where(pd.notnull(facilities_df), None)

    facility_sql = """
    INSERT IGNORE INTO Facilities (
        facility_id, facility_name, state, county, latitude, longitude, source_category
    ) VALUES (%s, %s, %s, %s, %s, %s, %s)
    """

    facility_records = [
        (
            row.get("facility_id"), row.get("facility_name"), row.get("state"),
            row.get("county"), row.get("latitude"), row.get("longitude"), row.get("source_category")
        )
        for _, row in facilities_df.iterrows()
    ]
    cursor.executemany(facility_sql, facility_records)
    conn.commit()
    print(f"Loaded {len(facility_records)} facilities.")


# -----------------------------
# 5. LOAD UNITS
# -----------------------------
if os.path.exists(UNITS_FILE):
    units_df = pd.read_parquet(UNITS_FILE)
    units_df = normalize_df_columns(units_df)
    units_df = units_df.astype(object).where(pd.notnull(units_df), None)
    units_df["unit_id"] = units_df["unit_id"].apply(lambda x: str(x) if x is not None else None)

    unit_sql = """
    INSERT IGNORE INTO Units (
        facility_id, unit_id, unit_type, so2_controls, nox_controls, pm_controls
    ) VALUES (%s, %s, %s, %s, %s, %s)
    """

    unit_records = [
        (
            row.get("facility_id"), row.get("unit_id"), row.get("unit_type"),
            row.get("so2_controls"), row.get("nox_controls"), row.get("pm_controls")
        )
        for _, row in units_df.iterrows()
    ]
    cursor.executemany(unit_sql, unit_records)
    conn.commit()
    print(f"Loaded {len(unit_records)} units.")


# -----------------------------
# 6. LOAD ANNUAL EMISSIONS
# -----------------------------
if os.path.exists(EMISSIONS_FILE):
    annual_meta_id = resolve_metadata_id(cursor, "Annual", "CAMPD Annual Emissions")
    emissions_df = pd.read_parquet(EMISSIONS_FILE)
    emissions_df = normalize_df_columns(emissions_df)
    emissions_df = emissions_df.astype(object).where(pd.notnull(emissions_df), None)
    emissions_df["unit_id"] = emissions_df["unit_id"].apply(lambda x: str(x) if x is not None else None)

    emissions_sql = """
    INSERT IGNORE INTO Annual_Emissions (
        facility_id, unit_id, metadata_id, reporting_year, associated_stacks,
        operating_time_count, sum_of_the_operating_time, gross_load_mwh, steam_load_1000_lb,
        so2_mass_short_tons, so2_rate_lbs_mmbtu, co2_mass_short_tons, co2_rate_short_tons_mmbtu,
        nox_mass_short_tons, nox_rate_lbs_mmbtu, heat_input_mmbtu, primary_fuel_type,
        secondary_fuel_type, hg_controls, program_code
    ) VALUES (
        %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s
    )
    """

    emissions_records = [
        (
            row.get("facility_id"),
            row.get("unit_id"),
            row.get("metadata_id") or annual_meta_id,
            row.get("reporting_year"),
            row.get("associated_stacks"),
            row.get("operating_time_count"),
            row.get("sum_of_the_operating_time"),
            row.get("gross_load_(mwh)") or row.get("gross_load_mwh"),
            row.get("steam_load_(1000_lb)") or row.get("steam_load_1000_lb"),
            row.get("so2_mass_(short_tons)") or row.get("so2_mass_short_tons"),
            row.get("so2_rate_(lbs/mmbtu)") or row.get("so2_rate_lbs_mmbtu"),
            row.get("co2_mass_(short_tons)") or row.get("co2_mass_short_tons"),
            row.get("co2_rate_(short_tons/mmbtu)") or row.get("co2_rate_short_tons_mmbtu"),
            row.get("nox_mass_(short_tons)") or row.get("nox_mass_short_tons"),
            row.get("nox_rate_(lbs/mmbtu)") or row.get("nox_rate_lbs_mmbtu"),
            row.get("heat_input_(mmbtu)") or row.get("heat_input_mmbtu"),
            row.get("primary_fuel_type"),
            row.get("secondary_fuel_type"),
            row.get("hg_controls"),
            row.get("program_code"),
        )
        for _, row in emissions_df.iterrows()
    ]
    cursor.executemany(emissions_sql, emissions_records)
    conn.commit()
    print(f"Loaded {len(emissions_records)} annual emissions records.")


# -----------------------------
# 7. LOAD DAILY EMISSIONS
# -----------------------------
if os.path.exists(DAILY_EMISSIONS_FILE):
    daily_meta_id = resolve_metadata_id(cursor, "Daily", "CAMPD Daily CEMS Emissions")
    print("Loading Daily Emissions from Parquet...")
    cursor.execute("SET FOREIGN_KEY_CHECKS = 0;")
    cursor.execute("SET UNIQUE_CHECKS = 0;")

    daily_sql = """
    INSERT IGNORE INTO Daily_Emissions (
        facility_id, unit_id, metadata_id, op_date,
        gload_mwh, sload_1000_lb, so2_mass_lbs, so2_mass_short_tons,
        co2_mass_tons, nox_mass_lbs, nox_mass_short_tons, heat_input_mmbtu
    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
    """

    daily_df = pd.read_parquet(DAILY_EMISSIONS_FILE)
    daily_df = normalize_df_columns(daily_df)
    daily_df = daily_df.astype(object).where(pd.notnull(daily_df), None)

    records = [
        (
            row.get("facility_id"),
            str(row.get("unit_id")) if row.get("unit_id") is not None else None,
            daily_meta_id,
            row.get("op_date"),
            row.get("gload_mwh"),
            row.get("sload_1000_lb"),
            row.get("so2_mass_lbs"),
            row.get("so2_mass_short_tons"),
            row.get("co2_mass_tons"),
            row.get("nox_mass_lbs"),
            row.get("nox_mass_short_tons"),
            row.get("heat_input_mmbtu"),
        )
        for _, row in daily_df.iterrows()
    ]

    batch_size = 50000
    for i in range(0, len(records), batch_size):
        batch = records[i:i + batch_size]
        cursor.executemany(daily_sql, batch)
        conn.commit()
        print(f"  Inserted daily batch... ({min(i + batch_size, len(records)):,} / {len(records):,} total records loaded)")

    cursor.execute("SET FOREIGN_KEY_CHECKS = 1;")
    cursor.execute("SET UNIQUE_CHECKS = 1;")
    print(f"Finished loading {len(records):,} daily records!")


# -----------------------------
# 8. LOAD HOURLY EMISSIONS
# -----------------------------
if os.path.exists(HOURLY_EMISSIONS_FILE):
    hourly_meta_id = resolve_metadata_id(cursor, "Hourly", "CAMPD Hourly CEMS Emissions")
    print("Loading Hourly Emissions from Parquet...")
    cursor.execute("SET FOREIGN_KEY_CHECKS = 0;")
    cursor.execute("SET UNIQUE_CHECKS = 0;")

    hourly_sql = """
    INSERT IGNORE INTO Hourly_Emissions (
        facility_id, unit_id, metadata_id, op_date, op_hour,
        op_time, gload_mwh, so2_mass_lbs, nox_mass_lbs,
        co2_mass_tons, heat_input_mmbtu,
        so2_mass_method_code, nox_mass_method_code, co2_mass_method_code
    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'CEMS', 'CEMS', 'CEMS')
    """

    hourly_df = pd.read_parquet(HOURLY_EMISSIONS_FILE)
    hourly_df = normalize_df_columns(hourly_df)
    hourly_df = hourly_df.astype(object).where(pd.notnull(hourly_df), None)

    records = [
        (
            row.get("facility_id"),
            str(row.get("unit_id")) if row.get("unit_id") is not None else None,
            hourly_meta_id,
            row.get("op_date"),
            row.get("op_hour"),
            row.get("op_time"),
            row.get("gload_mwh"),
            row.get("so2_mass_lbs"),
            row.get("nox_mass_lbs"),
            row.get("co2_mass_tons"),
            row.get("heat_input_mmbtu"),
        )
        for _, row in hourly_df.iterrows()
    ]

    batch_size = 50000
    for i in range(0, len(records), batch_size):
        batch = records[i:i + batch_size]
        cursor.executemany(hourly_sql, batch)
        conn.commit()
        print(f"  Inserted hourly batch... ({min(i + batch_size, len(records)):,} / {len(records):,} total records loaded)")

    cursor.execute("SET FOREIGN_KEY_CHECKS = 1;")
    cursor.execute("SET UNIQUE_CHECKS = 1;")
    print(f"Finished loading {len(records):,} hourly records!")


# -----------------------------
# 9. CALCULATE EMISSIONS TRACI IMPACTS (TRACI 2.2 Air)
# -----------------------------
impacts_sql = f"""
INSERT INTO Emissions_TRACI_Impacts (
    emission_id, traci_id, calculated_impact_value
)
SELECT
    e.emission_id,
    t.traci_id,
    CASE
        WHEN LOWER(t.category) LIKE '%global warming%' AND (LOWER(t.substance) LIKE '%carbon dioxide%' OR LOWER(t.substance) = 'co2') THEN
            (COALESCE(e.co2_mass_short_tons, 0) * {SHORT_TON_TO_KG}) * t.factor
        WHEN LOWER(t.category) LIKE '%acidification%' AND (LOWER(t.substance) LIKE '%sulfur dioxide%' OR LOWER(t.substance) = 'so2') THEN
            (COALESCE(e.so2_mass_short_tons, 0) * {SHORT_TON_TO_KG}) * t.factor
        WHEN LOWER(t.category) LIKE '%acidification%' AND (LOWER(t.substance) LIKE '%nitrogen oxides%' OR LOWER(t.substance) = 'nox') THEN
            (COALESCE(e.nox_mass_short_tons, 0) * {SHORT_TON_TO_KG}) * t.factor
        WHEN (LOWER(t.category) LIKE '%smog%' OR LOWER(t.category) LIKE '%photochemical%') AND (LOWER(t.substance) LIKE '%nitrogen oxides%' OR LOWER(t.substance) = 'nox') THEN
            (COALESCE(e.nox_mass_short_tons, 0) * {SHORT_TON_TO_KG}) * t.factor
        WHEN (LOWER(t.category) LIKE '%particulate%' OR LOWER(t.category) LIKE '%hh_particulate%') AND (LOWER(t.substance) LIKE '%sulfur dioxide%' OR LOWER(t.substance) = 'so2') THEN
            (COALESCE(e.so2_mass_short_tons, 0) * {SHORT_TON_TO_KG}) * t.factor
        WHEN (LOWER(t.category) LIKE '%particulate%' OR LOWER(t.category) LIKE '%hh_particulate%') AND (LOWER(t.substance) LIKE '%nitrogen oxides%' OR LOWER(t.substance) = 'nox') THEN
            (COALESCE(e.nox_mass_short_tons, 0) * {SHORT_TON_TO_KG}) * t.factor
        ELSE 0.0
    END AS calculated_impact_value
FROM Annual_Emissions e
CROSS JOIN TRACI_Factors t
WHERE LOWER(COALESCE(t.medium, 'air')) = 'air'
  AND (
      (LOWER(t.category) LIKE '%global warming%' AND (LOWER(t.substance) LIKE '%carbon dioxide%' OR LOWER(t.substance) = 'co2'))
      OR (LOWER(t.category) LIKE '%acidification%' AND (LOWER(t.substance) LIKE '%sulfur dioxide%' OR LOWER(t.substance) = 'so2'))
      OR (LOWER(t.category) LIKE '%acidification%' AND (LOWER(t.substance) LIKE '%nitrogen oxides%' OR LOWER(t.substance) = 'nox'))
      OR ((LOWER(t.category) LIKE '%smog%' OR LOWER(t.category) LIKE '%photochemical%') AND (LOWER(t.substance) LIKE '%nitrogen oxides%' OR LOWER(t.substance) = 'nox'))
      OR ((LOWER(t.category) LIKE '%particulate%' OR LOWER(t.category) LIKE '%hh_particulate%') AND (LOWER(t.substance) LIKE '%sulfur dioxide%' OR LOWER(t.substance) = 'so2'))
      OR ((LOWER(t.category) LIKE '%particulate%' OR LOWER(t.category) LIKE '%hh_particulate%') AND (LOWER(t.substance) LIKE '%nitrogen oxides%' OR LOWER(t.substance) = 'nox'))
  )
ON DUPLICATE KEY UPDATE
    calculated_impact_value = VALUES(calculated_impact_value);
"""

cursor.execute(impacts_sql)
conn.commit()
print(f"Calculated {cursor.rowcount} TRACI environmental impact records.")

cursor.close()
conn.close()
print("Database loading complete!")