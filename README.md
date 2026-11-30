# CS396 EPA Full-Stack Air Emissions Data Analysis Application

- **Status:** Phase 2 complete (analysis, visualization, TRACI impact assessment, prediction, sensitivity/scenario analysis)
- **Course:** CS396
- **Pipeline version:** 2.3.0

---

## Table of Contents

1. [Project Overview](#1-project-overview)
2. [Tech Stack](#2-tech-stack)
3. [Repository Structure](#3-repository-structure)
4. [Database Architecture](#4-database-architecture)
5. [Local Setup and Installation](#5-local-setup-and-installation)
6. [Data Preparation and Database Seeding](#6-data-preparation-and-database-seeding)
7. [Running the Web Application](#7-running-the-web-application)
8. [Running the Tests](#8-running-the-tests)
9. [Web Pages and API Endpoints](#9-web-pages-and-api-endpoints)
10. [Features](#10-features)
11. [Analytical Methods and Assumptions](#11-analytical-methods-and-assumptions)
12. [Exports and Reproducibility](#12-exports-and-reproducibility)
13. [Known Limitations](#13-known-limitations)

---

## 1. Project Overview

This project is a full-stack web application for collecting, storing, querying, analyzing, modeling, and visualizing power-sector air emissions data.

It integrates three kinds of data:

- **EPA CAMPD** (Clean Air Markets Program Data): measured CO2, SO2 and NOx emissions, gross load, heat input, and facility/unit attributes, for multiple reporting years.
- **EPA TRACI 2.2** characterization factors, used to convert CO2, SO2 and NOx emissions into potential-impact indicators.
- **User-uploaded datasets**, validated and imported into the same database.

**Phase 1** built the database foundation: download, upload, validation, storage, search, filtering, sorting, pagination, record details, and filtered export.

**Phase 2** extends it into a data analysis and decision-support system: dataset builder, descriptive statistics, derived indicators, group comparisons and rankings, TRACI impact assessment, an interactive Plotly dashboard, prediction models with a baseline, one-variable sensitivity analysis, scenario comparison, and metadata-rich exports.

---

## 2. Tech Stack

**Backend**
- Python 3.9+, Flask 3.0.3, Flask-Cors 5.0.0
- pandas 2.0.3, NumPy 1.24.4, openpyxl 3.1.5
- scikit-learn (models, pipelines, metrics) and SciPy (Welch t-test, Mann-Whitney)
- python-dotenv 1.0.1

**Database**
- MySQL with mysql-connector-python 9.0.0

**Frontend**
- Jinja2 templates, CSS (Flexbox / Grid), vanilla JavaScript (Fetch API)
- Plotly.js 2.35.2 (Visualization dashboard), Chart.js (Analysis and Prediction pages), jStat 1.9.6 (client-side t-test and ANOVA)

**Testing**
- pytest, openpyxl (for reading exported workbooks in tests), and Node.js (optional, for the JavaScript helper tests)

> Exact pinned versions are in `requirements.txt`. Make sure it includes `scikit-learn`, `scipy`, `pytest`, and `openpyxl`.

---

## 3. Repository Structure

```text
CS396-EPA-Air-Emissions/
  |-- DataTest/
  |     |-- invalidDataTest.csv        (upload-validation fixture: should be rejected)
  |     |-- validDataTest.csv          (upload-validation fixture: should pass)
  |-- data/
  |     |-- raw/                       (CAMPD downloads; not committed)
  |     |-- seed/                      (cleaned tables produced by cleaner.py)
  |           |-- clean_annual_records.csv / .parquet
  |           |-- clean_daily_emissions.csv / .parquet
  |           |-- clean_datasets_metadata.csv / .parquet
  |           |-- clean_facilities.csv / .parquet
  |           |-- clean_hourly_emissions.parquet
  |           |-- clean_traci_factors.csv / .parquet
  |           |-- clean_units.csv / .parquet
  |           |-- rejected_records_report.csv
  |-- database/
  |     |-- DatabaseCreation.sql
  |-- templates/
  |     |-- Homepage.html
  |     |-- Explorepage.html
  |     |-- Facility-detail.html
  |     |-- retrievelpage.html
  |     |-- Uploadpage.html
  |     |-- Download.html
  |     |-- Analysis.html
  |     |-- Visualization.html
  |     |-- Prediction.html
  |-- tests/
  |     |-- conftest.py
  |     |-- test_prediction_and_export.py
  |     |-- test_visualization_backend.py
  |     |-- viz_helpers.test.js
  |-- .env.example
  |-- .gitignore
  |-- NatLangSearch.py                 (natural-language query parser)
  |-- README.md
  |-- analytics.py                     (indicators, statistics, TRACI, comparisons, rankings)
  |-- app.py                           (Flask app and all routes)
  |-- cleaner.py                       (raw CAMPD -> seed tables, with rejection report)
  |-- load_database.py                 (seed tables -> MySQL)
  |-- normalization.py                 (aligns older raw CSV columns to the 2025 layout)
  |-- prediction.py                    (models, sensitivity, scenarios, forecast)
  |-- requirements.txt
```

---

## 4. Database Architecture

| Table | Schema and key constraints |
|---|---|
| `Dataset_Metadata` | `metadata_id` (PK), dataset_name, data_source, reporting_year, granularity, raw_records_count, accepted_records_count, rejected_records_count |
| `Measurement_Methods` | `method_code` (PK), method_name, method_description, data_tier |
| `TRACI_factors` | `traci_id` (PK), substance, cas_number, category, factor, unit |
| `Facilities` | `facility_id` (PK), facility_name, state, county, latitude, longitude, source_category |
| `Units` | PK `(facility_id, unit_id)`, unit_type, so2_controls, nox_controls, pm_controls |
| `Annual_Emissions` | `emission_id` (PK), facility_id, unit_id, metadata_id, reporting_year, associated_stacks, operating_time_count, sum_of_the_operating_time, gross_load_mwh, steam_load_1000_lb, so2/co2/nox mass (short tons) and rate columns, heat_input_mmbtu, primary_fuel_type, secondary_fuel_type, hg_controls, program_code |
| `Hourly_Emissions` | `hourly_emission_id` (PK), facility_id, unit_id, metadata_id, op_date, op_hour, op_time, load, mass/rate and method-code columns, fuel types, program_code |
| `Daily_Emissions` | `daily_emission_id` (PK), facility_id, unit_id, metadata_id, op_date, operating time, load, mass/rate and method-code columns, fuel types, program_code |
| `Emissions_TRACI_Impacts` | `impact_id` (PK), emission_id, daily_emission_id, hourly_emission_id, traci_id, calculated_impact_value |
| `Uploaded_Datasets` | `upload_id` (PK), file_name, file_type, total_records, status, file_data, uploaded_at (created automatically at app start if missing) |

All Phase 2 analysis runs on `Annual_Emissions` joined to `Facilities`, `Units` and `Dataset_Metadata`. The hourly and daily tables are loaded but not used by the Phase 2 analyses.

---

## 5. Local Setup and Installation

**Prerequisites**

- Python 3.9+
- A running MySQL server
- Git
- Node.js (optional, JavaScript tests only)

#### Step 1: Clone
```bash
git clone https://github.com/your-username/CS396-EPA-Air-Emissions.git
cd CS396-EPA-Air-Emissions
```

#### Step 2: Virtual environment
```bash
# macOS / Linux
python3 -m venv venv
source venv/bin/activate

# Windows (PowerShell, recommended)
python -m venv venv; Set-ExecutionPolicy -ExecutionPolicy RemoteSigned -Scope CurrentUser -Force; .\venv\Scripts\Activate.ps1
```

#### Step 3: Install dependencies
```bash
pip install -r requirements.txt
```

#### Step 4: Configure environment variables

Copy `.env.example` to `.env` and fill it in. Never commit `.env`.

| Variable | Default | Purpose |
|---|---|---|
| `DB_HOST` | `localhost` | MySQL host |
| `DB_PORT` | `3306` | MySQL port |
| `DB_USER` | `root` | MySQL user |
| `DB_PASSWORD` | *(empty)* | MySQL password |
| `DB_NAME` | `epadata` | Database name |
| `MYSQL_URL` or `DATABASE_URL` | none | Optional single connection URL. If set, it overrides the `DB_*` variables. |

---

## 6. Data Preparation and Database Seeding

The repository already includes cleaned seed files in `data/seed/`. To rebuild them from raw CAMPD downloads:

1. Put the raw CSVs in `data/raw/` (for example `emissions-2023.csv`, `emissions-2024.csv`, `emissions-2025.csv`, `facility-*.csv`).
2. If older years use different column names, align them to the 2025 layout:
   ```bash
   python normalization.py
   ```
3. Clean and validate the raw data. This writes `data/seed/*` and `rejected_records_report.csv`:
   ```bash
   python cleaner.py
   ```

To create and populate the database:

1. In your MySQL client, create the schema:
   ```sql
   SOURCE database/DatabaseCreation.sql;
   ```
2. Load the seed data (facilities, units, annual/daily/hourly emissions, metadata, TRACI factors):
   ```bash
   python load_database.py
   ```

TRACI factors are read from the `TRACI_factors` table. If no qualifying TRACI 2.2 air-emission rows are found there, the app falls back to a built-in factor set and **states which source was used** in every result and export (`factor_source`).

---

## 7. Running the Web Application

```bash
python app.py
```

Open http://127.0.0.1:5000/ in your browser.

---

## 8. Running the Tests

The tests do **not** need MySQL. The database layer, `dotenv`, and the MySQL connector are stubbed, and a small synthetic fixture (20 facilities x 2 units x several years, with deliberate gaps) stands in for real data.

```bash
pip install pytest openpyxl
pytest tests
```

JavaScript helper tests (optional; skipped automatically if Node.js is not installed):

```bash
node tests/viz_helpers.test.js Visualization.html
```

| Test file | What it covers |
|---|---|
| `test_prediction_and_export.py` | Chronological train/validation/test split and disjointness; **target-leakage checks** (no same-year inputs for any target, lags only from the exact previous year of the same unit, test-year drivers and actuals cannot influence test predictions); recursive forecast; baseline plus two candidate models with MAE/RMSE/R²/MAPE; disclosure when no validation year exists; random-split fallback for single-year data; leakage note and JSON validity; sensitivity curve, scenario percentage-change math, out-of-range flags, unseen-category warnings; export routes (XLSX/CSV/JSON), metadata contents, and clean 404s when no rows match |
| `test_visualization_backend.py` | Dashboard filter semantics (a missing value never satisfies a minimum); filter parsing; visualization data carrying export metadata and nulls instead of zeros; TRACI endpoint (each category keeps its own unit, groups sum to the overall total, result matches a manual calculation, intensity undefined rather than zero without load); TRACI and filtered-record exports; error responses |
| `viz_helpers.test.js` | Pure front-end helpers extracted from `Visualization.html` (the block between the `BEGIN viz-helpers` / `END viz-helpers` markers): missing values stay missing, intensity aggregates as total/total, division by zero is undefined, leap-year utilization hours, filter and URL-parameter round trips, CSV escaping, and Plotly-trace flattening |

> Keep the `// ==== BEGIN viz-helpers` and `// ==== END viz-helpers ====` markers in `Visualization.html`; the JavaScript test locates the helper code by them.

---

## 9. Web Pages and API Endpoints

### Web pages

| Route | Page |
|---|---|
| `GET /` | Homepage |
| `GET /explore` | Data Explorer and search |
| `GET /facility-detail` | Facility detail (unit-level annual metrics) |
| `GET /retrieve` | Data retrieval wizard |
| `GET /upload` | Spreadsheet upload and validation |
| `GET /download` | Data export |
| `GET /analysis` | Analysis: statistics, comparisons, rankings, TRACI impacts |
| `GET /visualization` | Interactive Plotly dashboard |
| `GET /prediction` | Prediction, sensitivity and scenario analysis |

### Phase 1 API (search, facilities, upload)

| Endpoint | Description |
|---|---|
| `GET /api/meta/options` | Distinct states, years, fuel types, unit types and dataset sources for filter menus |
| `GET /api/search/advanced` | Multi-parameter search (state, facility, fuel, year, pollutant ranges) with sorting and pagination |
| `GET /api/search/natural` | Plain-English query parsing (for example "coal plants in Kentucky with CO2 over 500,000 in 2024") |
| `GET /api/facility-detail` | Combined facility, unit and annual-metric query |
| `POST /api/upload/validate` | Validates a CSV/Excel upload (schema, types, nulls, duplicates) without writing |
| `POST /api/upload/import` | Imports a validated upload into MySQL |
| `GET /api/uploads/history` | History of imported uploads |

### Phase 2 API (analysis, impact, visualization, prediction)

All Phase 2 endpoints accept the shared filter parameters: `state`, `facility_id`, `facility_name`, `unit_id`, `unit_type`, `fuel`, `program_code`, `controls`, `year` or `year_from`/`year_to`, `min_co2`/`max_co2`, `min_so2`/`max_so2`, `min_nox`/`max_nox`, `min_op_time`, `min_gross_load`.

| Endpoint | Description |
|---|---|
| `GET /api/analytics/dataset` | Analytical dataset builder: record, facility, unit and year counts; missing-value summary; descriptive statistics for `variable`; grouped statistics for `group_by` |
| `GET /api/analysis` | Analysis summary for the Analysis page (includes analysis date and pipeline version) |
| `GET /api/analysis/groups` | Groups available for a `dimension` (state, fuel, unit_type, year, facility, unit, so2_control, nox_control) |
| `GET /api/analysis/compare` | Compares `group_a` and `group_b` within a `dimension`: summary statistics, absolute and percentage differences, Welch t-test with 95% CI, Mann-Whitney, TRACI comparison, plain-language interpretation, and assumptions |
| `GET /api/analysis/rank` | Highest and lowest `top_n` groups for a `metric` within a `dimension` |
| `GET /api/traci/calculate` | TRACI impact assessment, optionally grouped with `group_by` |
| `GET /api/visualization/impact` | TRACI impacts by `group_by`, with the dashboard filters applied |
| `GET /api/visualization/data` | Filtered flat records plus yearly, state, fuel and top-facility summaries, derived-indicator formulas and dataset/software identifiers. Also accepts dashboard filters `states`, `years`, `fuel`, `unit_type`, `so2_control`, `nox_control`, `min_gross_load`, `min_op_time`. `/api/visualizations` is an alias. |
| `GET` or `POST /api/predict` | Trains the baseline and candidate models and returns metrics, sample predictions, training ranges, and a multi-year forecast. Parameters: `target`, `test_year`, `forecast_year`. |
| `POST /api/predict/sensitivity` | One-variable-at-a-time sensitivity curve and the named scenarios. JSON body: `filters`, `target`, `model_choice` (`best`, `ridge`, `rf`), `baseline_inputs`, `sweep_variable`, `min_multiplier`, `max_multiplier`, `steps`, `custom_fuel`. |
| `GET /api/export` | Downloads in `csv`, `xlsx` or `json`. `export_type` is one of `emissions`, `facilities`, `units`, `summary`, `traci`, `predictions`, `sensitivity` (the Download page's `dataset` parameter maps onto these). |

All JSON endpoints use one envelope: `{"status": "success" | "error", "data": ..., ...metadata}`. Errors return a clear message with a 400, 404 or 500 status.

---

## 10. Features

**Phase 1**
- **Data Explorer and faceted search:** filter by facility name or ID, state, year, pollutant and data source, with server-side pagination and sorting.
- **Natural-language search:** converts plain-English phrases into structured filters (state, fuel, year, pollutant thresholds, gross load, operating time).
- **Facility detail:** coordinates, operating hours, heat input, gross load and pollutant emissions per unit and year.
- **Validation and import engine:** checks headers, data types, nulls and duplicate rows before writing uploads to MySQL.

**Phase 2**
- **Analytical dataset builder:** reproducible filters (URL parameters), counts of selected records/facilities/units/years, missing-value summary, and the list of usable variables.
- **Descriptive statistics:** count, missing count, min, max, mean, median, standard deviation, Q1, Q3, IQR, P10 and P90; grouped statistics by state, fuel, unit type, year, facility, unit, or control status.
- **Derived indicators:** CO2, SO2 and NOx intensity, heat rate, operating utilization, and CO2 year-over-year change.
- **Comparisons and rankings:** facilities, units, states, fuels, unit types, reporting years, and units with versus without a SO2 or NOx control.
- **TRACI impact assessment:** potential impacts by facility, unit, state, fuel or year, each category in its own unit, optionally per MWh.
- **Interactive dashboard (Plotly):** line, bar, histogram, box, scatter, correlation heat map, rankings, and a US facility map, with filters, tooltips, descriptive titles and units, PNG export, and chart-data export.
- **Prediction (leak-free):** a mean baseline plus Ridge regression and Random Forest, evaluated on a chronological split using only previous-year information, with a recursive multi-year forecast.
- **Sensitivity and scenarios:** a sensitivity curve with the baseline marked and out-of-training-range inputs flagged, plus a bar chart comparing named scenarios with the baseline.

---

## 11. Analytical Methods and Assumptions

### Derived indicators

| Indicator | Definition |
|---|---|
| CO2 / SO2 / NOx intensity | pollutant mass (short tons) / gross load (MWh) |
| Heat rate | heat input (MMBtu) / gross load (MWh) |
| Operating utilization | operating hours / hours in the year x 100 (8760, or 8784 in leap years) |
| CO2 year-over-year change | change versus the same unit's previous *calendar* year |

**Missing data:** division by zero, a missing denominator, or a gap in the year sequence yields a *missing* value, never zero. Group intensities are computed as total numerator / total gross load over records with load > 0 (not an average of ratios).

### TRACI impact assessment

1. Convert each pollutant from short tons to kilograms: `kg = short tons x 907.18474`.
2. Match the pollutant to an air-emission TRACI 2.2 factor (CO2, SO2, and NOx as nitrogen oxides only; no approximate name matching).
3. `Impact(c) = sum over pollutants of (mass_kg x CF(i, c))`, summed only *within* the same impact category.
4. Optional intensity: `Impact(c) / gross load (MWh)`.

Impact categories (Global Warming, Acidification, Smog Formation, Human Health Particulate) are never added together. Every result records the TRACI version, factor, factor unit, and factor source.

> These are *potential* impact indicators for comparison. They do not measure actual illness, local exposure, or proven environmental damage.

### Comparisons

Each record (one unit in one year) is treated as an independent observation, but the same unit appears in several years, so p-values can look stronger than they should. The Welch t-test compares means and tolerates unequal variances but is sensitive to extreme values. Mann-Whitney compares rankings and is more robust to skewed emissions data. A significant difference does not show that the grouping characteristic caused it.

### Prediction

- **Targets:** CO2, SO2 or NOx mass, gross load, heat input, or operating time.
- **Features:** previous-calendar-year values of the same unit (`prev_year_<target>`, `prev_year_gross_load_mwh`, `prev_year_heat_input_mmbtu`, `prev_year_sum_of_the_operating_time`) plus primary fuel type, unit type and state.
- **Split:** earlier years train, the year before the test year validates, and the most recent year is the final test. Model selection uses validation MAE so the test year stays untouched. With only two years there is no validation year and test scores are labeled optimistic. With a single year the app uses a random 80/20 split and says so.
- **Models:** mean baseline, Ridge regression, and Random Forest (hyperparameters are returned with every result).
- **Metrics:** MAE, RMSE, R², and MAPE (computed over non-zero actuals only).
- **Target leakage control:** same-year gross load, heat input, operating time and steam load are **not** model inputs, because for emission targets they almost determine the answer (emissions = fuel burned x emission factor). A lag is taken only from the same facility/unit in *exactly* the previous reporting year; gaps are never bridged or filled with zero. Rows with no previous-year record (every unit in the first year of data, and any unit that skipped a year) are excluded, because there is no history to predict from. Gaps in the load/heat-input/operating-time lags are filled with the training median plus a missing-flag. The result reports `leakage_controls` (what was excluded and used), and tests verify that changing the test year's same-year values or actuals cannot change its predictions.
- **Single-year data:** no history exists, so only fuel, unit type and state are used and the app says so; expect weak predictions.
- **Forecast:** recursive and leak-free. The first forecast year uses the last actual year; later years use the model's own earlier prediction for the target and a damped (half-slope) per-unit linear trend for load, heat input and operating time. Only units that reported in the latest known year are forecast, and uncertainty grows with the horizon, so treat it as a scenario illustration rather than a validated forecast.

### Sensitivity and scenarios

The sensitivity model is **explanatory, not predictive**: the Phase 2 spec asks users to vary same-year gross load and heat input, so this model deliberately keeps them as inputs (it is labeled `model_scope: explanatory` in the output). It describes how the fitted model responds; it is separate from the leak-free predictive model evaluated above.

The model is fit on all selected records, then one input is varied (as a multiplier of its baseline) while all other inputs are held constant. Output includes input value, prediction, absolute change, and percentage change: `(scenario - baseline) / baseline x 100`. Named scenarios are: Baseline, Gross Load +10%, Heat Input -5%, Fuel Switch, and High-Efficiency Combined. Any input outside the training range, or a category never seen in training, is flagged.

> Sensitivity output describes how the fitted model behaves. It is not evidence of a real-world causal effect.

---

## 12. Exports and Reproducibility

Every export (CSV, XLSX or JSON) carries reproducibility metadata:

- analysis date (UTC) and dataset identifier
- selected filters and variables
- definitions of derived indicators
- TRACI version, factor source, conversion factor, and impact formula (for TRACI exports)
- model name, features, parameters, and training/validation/testing periods (for prediction exports)
- sweep configuration and baseline inputs (for sensitivity exports)
- pipeline/software version

Format layouts: **CSV** puts metadata in `# key: value` comment lines above the header row; **XLSX** puts it on a separate `Metadata` sheet (other sheets depend on the export, for example `Impact Summary`, `Factors Used`, `Test Predictions`, `OAT Curve`, `Scenarios`); **JSON** nests it under a `metadata` key. Exports that would hit the 100,000-row query limit note it in their metadata.

Dashboard charts can be exported as PNG images or as flattened chart data (CSV with the same metadata header).

---

## 13. Known Limitations

- Prediction needs history, so the first reporting year is used only as the source of previous-year values, not as a prediction row. With three years of data (for example 2023-2025) that leaves two usable years: the model trains on 2024 and is tested on 2025, with no separate validation year, so model selection falls back to the test year and is labeled optimistic. Four or more years restore a validation year. Units new to the data or that skip a year are not predicted. Scores are lower than a same-year model, but they measure genuine next-year prediction.
- The sensitivity model is explanatory and uses same-year drivers on purpose (see Section 11).
- Models are refit on each request; they are not persisted.
- Comparisons treat records as independent even though units repeat across years.
- Queries are capped at 100,000 annual records per request.
- Analysis uses annual records only; hourly and daily tables are stored but not analyzed.
- Only CO2, SO2 and NOx are mapped to TRACI factors.
- Year-over-year change is computed for CO2 only.
