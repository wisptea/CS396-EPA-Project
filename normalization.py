from pathlib import Path
import pandas as pd

RAW_DIR = Path("data/raw")
TEMPLATE_PATH = RAW_DIR / "emissions-2025.csv"

RENAME_MAP = {
    "stateCode": "State",
    "facilityName": "Facility Name",
    "facilityId": "Facility ID",
    "unitId": "Unit ID",
    "associatedStacks": "Associated Stacks",
    "year": "Year",
    "countOpTime": "Operating Time Count",
    "sumOpTime": "Sum of the Operating Time",
    "grossLoad": "Gross Load (MWh)",
    "steamLoad": "Steam Load (1000 lb)",
    "so2Mass": "SO2 Mass (short tons)",
    "so2Rate": "SO2 Rate (lbs/mmBtu)",
    "co2Mass": "CO2 Mass (short tons)",
    "co2Rate": "CO2 Rate (short tons/mmBtu)",
    "noxMass": "NOx Mass (short tons)",
    "noxRate": "NOx Rate (lbs/mmBtu)",
    "heatInput": "Heat Input (mmBtu)",
    "primaryFuelInfo": "Primary Fuel Type",
    "secondaryFuelInfo": "Secondary Fuel Type",
    "unitType": "Unit Type",
    "so2ControlInfo": "SO2 Controls",
    "noxControlInfo": "NOx Controls",
    "pmControlInfo": "PM Controls",
    "hgControlInfo": "Hg Controls",
    "programCodeInfo": "Program Code",
}

template_cols = list(pd.read_csv(TEMPLATE_PATH, nrows=1).columns)

for year in (2023, 2024):
    path = RAW_DIR / f"emissions-{year}.csv"
    df = (
        pd.read_csv(path)
        .drop(columns=["unit_id"], errors="ignore")
        .rename(columns=RENAME_MAP)
    )
    missing = [col for col in template_cols if col not in df.columns]
    if missing:
        raise ValueError(f"{path} is missing expected columns: {missing}")

    df = df[template_cols]
    df.to_csv(path, index=False)
    print(f"Normalized {path}: {len(df)} rows, {len(df.columns)} columns")