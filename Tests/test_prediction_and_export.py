"""
pytest tests for Phase 2 prediction, sensitivity and export.
Runs without MySQL: the DB layer is stubbed and fed a small synthetic fixture.
    pip install pytest openpyxl && pytest test_prediction_and_export.py
"""
import io
import json
import sys
import types
import warnings

import numpy as np
import pandas as pd
import pytest

warnings.filterwarnings("ignore")

# ---- stubs for things that need a live environment -------------------------
if "mysql.connector" not in sys.modules:
    mc = types.ModuleType("mysql.connector")
    mc.Error = type("Error", (Exception,), {})
    mc.connect = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("no db in tests"))
    pkg = types.ModuleType("mysql")
    pkg.connector = mc
    sys.modules.update({"mysql": pkg, "mysql.connector": mc})

from prediction import run_co2_prediction_pipeline, run_sensitivity_and_scenarios  # noqa: E402


def make_fixture(years, seed=0):
    rng = np.random.default_rng(seed)
    rows = []
    for f in range(1, 21):
        for u in ("1", "2"):
            for y in years:
                heat = rng.uniform(1e5, 1e6) * (1 + 0.02 * (y - years[0]))
                rows.append(dict(
                    facility_id=f, facility_name=f"Plant {f}", unit_id=u, reporting_year=y,
                    state=rng.choice(["KY", "OH"]), primary_fuel_type=rng.choice(["Coal", "Natural Gas"]),
                    unit_type="Boiler", gross_load_mwh=heat / 10, heat_input_mmbtu=heat,
                    sum_of_the_operating_time=rng.uniform(1000, 8000), steam_load_1000_lb=np.nan,
                    co2_mass_short_tons=heat * 0.06 * rng.uniform(0.95, 1.05),
                    so2_mass_short_tons=5.0, nox_mass_short_tons=3.0,
                    dataset_name="fixture", data_source="EPA CAMPD", county="X", latitude=1.0,
                    longitude=2.0, source_category="Electric", so2_controls="Scrubber",
                    nox_controls="SCR", pm_controls="ESP",
                ))
    return pd.DataFrame(rows)


# ---- prediction -------------------------------------------------------------
def test_train_validation_test_are_chronological_and_disjoint():
    r = run_co2_prediction_pipeline(make_fixture([2021, 2022, 2023, 2024]))
    assert (r["training_period"], r["validation_period"], r["testing_period"]) == ("2021-2022", "2023", "2024")
    assert r["train_records"] == 80 and r["validation_records"] == 40 and r["test_records"] == 40
    assert "test year untouched" in r["selection_basis"]


def test_baseline_plus_two_candidates_with_metrics():
    r = run_co2_prediction_pipeline(make_fixture([2021, 2022, 2023, 2024]))
    names = [m["model"] for m in r["model_metrics"]]
    assert len(names) == 3 and names[0].startswith("Baseline")
    for m in r["model_metrics"]:
        assert {"mae", "rmse", "r2_score", "mape_pct", "val_mae", "val_r2"} <= set(m)
    assert r["selected_model"] in names[1:]  # never the baseline


def test_without_validation_year_is_disclosed():
    r = run_co2_prediction_pipeline(make_fixture([2023, 2024]))
    assert r["validation_period"] is None and "optimistic" in r["selection_basis"]


def test_single_year_falls_back_to_random_split_and_says_so():
    r = run_co2_prediction_pipeline(make_fixture([2024]))
    assert r["split_method"].startswith("Random 80/20")


def test_leakage_note_for_emission_targets_and_valid_json():
    r = run_co2_prediction_pipeline(make_fixture([2021, 2022, 2023, 2024]), include_full_predictions=True)
    assert r["leakage_note"]
    assert len(r["full_predictions"]) == r["test_records"] > len(r["sample_predictions"])
    json.dumps(r, allow_nan=False)


# ---- sensitivity ------------------------------------------------------------
def test_oat_curve_scenarios_and_range_flags():
    s = run_sensitivity_and_scenarios(make_fixture([2021, 2022, 2023, 2024]), steps=9,
                                      min_multiplier=0.5, max_multiplier=3.0, model_choice="ridge")
    assert len(s["oat_curve"]) == 9
    assert any(p["out_of_training_range"] for p in s["oat_curve"])  # 3x load exceeds training max
    assert [x["scenario"] for x in s["scenarios"]][0] == "Baseline"
    assert s["scenarios"][0]["percentage_change"] == 0
    pct = s["scenarios"][1]["percentage_change"]
    expected = (s["scenarios"][1]["predicted_value"] - s["baseline_prediction"]) / s["baseline_prediction"] * 100
    assert pct == pytest.approx(expected, abs=0.02)


def test_best_model_choice_uses_validation_year():
    s = run_sensitivity_and_scenarios(make_fixture([2021, 2022, 2023, 2024]))
    assert "validation year 2023" in s["model_selection_basis"]


def test_unseen_fuel_scenario_warns():
    s = run_sensitivity_and_scenarios(make_fixture([2021, 2022, 2023, 2024]), custom_fuel="Biomass")
    fuel = next(x for x in s["scenarios"] if x["scenario"].startswith("Fuel Switch"))
    assert any("never appears in the training data" in w for w in fuel["out_of_range_warnings"])


# ---- export route -----------------------------------------------------------
@pytest.fixture()
def client(monkeypatch):
    for name, attrs in {"dotenv": {"load_dotenv": lambda *a, **k: None},
                        "NatLangSearch": {"build_where_clause": None, "get_sorting_sql": None,
                                          "parse_natural_language_query": None}}.items():
        if name not in sys.modules:
            m = types.ModuleType(name)
            m.__dict__.update(attrs)
            sys.modules[name] = m
    import app as A
    data = make_fixture([2021, 2022, 2023, 2024])

    def fake_fetch(filters, limit=100000):
        d = data.copy()
        if filters.get("facility_name"):
            d = d[d.facility_name.str.contains(filters["facility_name"])]
        return d

    monkeypatch.setattr(A, "fetch_emissions_dataframe", fake_fetch)
    return A.app.test_client()


def _wb(resp):
    import openpyxl
    return openpyxl.load_workbook(io.BytesIO(resp.data))


def test_excel_download_is_a_real_xlsx(client):
    r = client.get("/api/export?dataset=annual&format=excel&pollutant=CO2")
    assert r.status_code == 200 and "spreadsheetml" in r.mimetype
    wb = _wb(r)
    assert wb.sheetnames == ["Emissions", "Metadata"]
    header = [c.value for c in next(wb["Emissions"].iter_rows(max_row=1))]
    assert "co2_mass_short_tons" in header and "so2_mass_short_tons" not in header


def test_download_page_facility_text_filters_rows(client):
    r = client.get("/api/export?dataset=facilities&facility=Plant 1&format=json")
    names = {row["facility_name"] for row in json.loads(r.data)["Facilities"]}
    assert names and all("Plant 1" in n for n in names)


def test_predictions_export_has_full_test_set_and_periods(client):
    r = client.get("/api/export?export_type=predictions&format=xlsx&test_year=2024")
    wb = _wb(r)
    assert wb["Test Predictions"].max_row - 1 == 40
    meta = {row[0].value: row[1].value for row in wb["Metadata"].iter_rows(min_row=2)}
    assert meta["training_period"] == "2021-2022" and meta["validation_period"] == "2023"
    assert meta["testing_period"] == "2024" and meta["pipeline_version"]


def test_sensitivity_export_all_formats(client):
    base = {"gross_load_mwh": 50000, "heat_input_mmbtu": 500000, "primary_fuel_type": "Coal", "state": "KY"}
    q = ("/api/export?export_type=sensitivity&sweep_variable=heat_input_mmbtu&min_multiplier=0.5&max_multiplier=1.5"
         f"&steps=5&model_choice=ridge&baseline_inputs={json.dumps(base)}")
    wb = _wb(client.get(q + "&format=xlsx"))
    assert {"OAT Curve", "Scenarios", "Baseline Inputs", "Metadata"} <= set(wb.sheetnames)
    csv_text = client.get(q + "&format=csv&part=scenarios").data.decode()
    assert "# model_used:" in csv_text and "scenario,description,predicted_value" in csv_text
    j = json.loads(client.get(q + "&format=json").data)
    assert j["metadata"]["sweep_variable"] == "heat_input_mmbtu" and len(j["oat_curve"]) == 5


def test_export_with_no_matching_rows_is_a_clean_404(client, monkeypatch):
    import app as A
    monkeypatch.setattr(A, "fetch_emissions_dataframe", lambda f, limit=100000: pd.DataFrame())
    assert client.get("/api/export?export_type=predictions").status_code == 404
