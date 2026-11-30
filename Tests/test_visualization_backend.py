"""
Backend tests for the visualization / impact / export features.
No database needed: the DB layer is stubbed and fed a small synthetic fixture with deliberate gaps.
    pip install pytest openpyxl && pytest tests
"""
import io
import json
import shutil
import subprocess
import sys
import types
import warnings
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

warnings.filterwarnings("ignore")

from test_prediction_and_export import make_fixture  # noqa: E402  (shared synthetic fixture)


def _fixture_with_gaps():
    d = make_fixture([2021, 2022, 2023, 2024])
    d.loc[(d.state == "OH") & (d.reporting_year == 2021), "co2_mass_short_tons"] = np.nan
    d.loc[d.index % 7 == 0, "gross_load_mwh"] = np.nan
    d["so2_controls"] = np.where(d.primary_fuel_type == "Coal", "Wet Scrubber", None)
    d["nox_controls"] = "SCR"
    return d


@pytest.fixture()
def api(monkeypatch):
    if "mysql.connector" not in sys.modules:
        mc = types.ModuleType("mysql.connector")
        mc.Error = type("Error", (Exception,), {})
        mc.connect = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("no db in tests"))
        pkg = types.ModuleType("mysql")
        pkg.connector = mc
        sys.modules.update({"mysql": pkg, "mysql.connector": mc})
    for name, attrs in {"dotenv": {"load_dotenv": lambda *a, **k: None},
                        "NatLangSearch": {"build_where_clause": None, "get_sorting_sql": None,
                                          "parse_natural_language_query": None}}.items():
        if name not in sys.modules:
            m = types.ModuleType(name)
            m.__dict__.update(attrs)
            sys.modules[name] = m
    import app as A
    data = _fixture_with_gaps()
    monkeypatch.setattr(A, "fetch_emissions_dataframe", lambda f, limit=100000: data.copy())
    monkeypatch.setattr(A, "load_traci_factors", lambda: None)   # built-in verified TRACI 2.2 fallback
    return types.SimpleNamespace(A=A, client=A.app.test_client(), data=data)


def _payload(resp):
    j = resp.get_json()
    return j.get("data", j)


# ---- dashboard filters -------------------------------------------------------
def test_dashboard_filter_semantics(api):
    A, d = api.A, api.data
    assert set(A.apply_dashboard_filters(d, {"states": ["KY"]}).state) == {"KY"}
    assert set(A.apply_dashboard_filters(d, {"years": [2023, 2024]}).reporting_year) == {2023, 2024}
    assert set(A.apply_dashboard_filters(d, {"fuel": "coal"}).primary_fuel_type) == {"Coal"}      # case-insensitive
    assert set(A.apply_dashboard_filters(d, {"so2_control": "Wet Scrubber"}).primary_fuel_type) == {"Coal"}
    only_loaded = A.apply_dashboard_filters(d, {"min_gross_load": 0})
    assert only_loaded.gross_load_mwh.notna().all() and len(only_loaded) < len(d)   # missing never passes a minimum
    assert len(A.apply_dashboard_filters(d, {})) == len(d)


def test_parse_dashboard_filters_ignores_junk(api):
    f = api.A.parse_dashboard_filters({"states": "ky, oh", "years": "2023,abc", "min_gross_load": "x", "fuel": " Coal "})
    assert f == {"states": ["KY", "OH"], "years": [2023], "fuel": "Coal"}


# ---- visualization data ------------------------------------------------------
def test_visualization_data_carries_export_metadata(api):
    j = api.client.get("/api/visualization/data").get_json()
    assert j["dataset_identifier"] and j["software_version"] and "co2_intensity" in j["derived_formulas"]
    assert "operating_utilization_pct" in j["data"][0]
    assert any(r["co2_mass_short_tons"] is None for r in j["data"])        # gaps arrive as null, not 0


def test_visualization_data_accepts_dashboard_filters(api):
    rows = _payload(api.client.get("/api/visualization/data?states=OH&years=2024"))
    assert rows and {r["state"] for r in rows} == {"OH"} and {r["reporting_year"] for r in rows} == {2024}


# ---- TRACI impact endpoint ---------------------------------------------------
def test_impact_every_category_keeps_its_own_unit(api):
    p = _payload(api.client.get("/api/visualization/impact?group_by=state"))
    cats = {c["category"]: c["output_unit"] for c in p["grouped"]["categories"]}
    assert cats["Global Warming"] == "kg CO2 eq" and cats["Acidification"] == "kg SO2 eq"
    assert len(set(cats.values())) == len(cats)                          # no two categories share a unit
    assert p["traci_version"] == "2.2" and p["factors_used"] and "do not measure actual illness" in p["disclaimer"]
    assert p["conversion_factor_kg_per_short_ton"] == 907.18474


def test_impact_groups_add_up_to_the_overall_total(api):
    p = _payload(api.client.get("/api/visualization/impact?group_by=state"))
    overall = next(c["total_impact"] for c in p["categories"] if c["category"] == "Global Warming")
    by_group = sum(r["impacts"]["Global Warming"]["total_impact"] for r in p["grouped"]["rows"])
    assert by_group == pytest.approx(overall, rel=1e-6)


def test_impact_matches_manual_calculation(api):
    # CO2 only -> Global Warming; factor for CO2 is 1 kg CO2 eq per kg
    p = _payload(api.client.get("/api/visualization/impact?group_by=state&states=KY"))
    ky = api.data[api.data.state == "KY"]
    expected_kg = ky.co2_mass_short_tons.sum() * 907.18474
    gw = next(c for c in p["categories"] if c["category"] == "Global Warming")
    assert gw["total_impact"] == pytest.approx(expected_kg * 1.0, rel=1e-6)


def test_impact_respects_filters_and_year_order(api):
    p = _payload(api.client.get("/api/visualization/impact?group_by=state&states=KY&years=2023,2024&fuel=Coal"))
    assert [r["group"] for r in p["grouped"]["rows"]] == ["KY"]
    expected = len(api.data[(api.data.state == "KY") & api.data.reporting_year.isin([2023, 2024]) & (api.data.primary_fuel_type == "Coal")])
    assert p["records"] == expected
    yrs = [r["group"] for r in _payload(api.client.get("/api/visualization/impact?group_by=year"))["grouped"]["rows"]]
    assert yrs == ["2021", "2022", "2023", "2024"]


def test_impact_intensity_is_undefined_not_zero_without_load(api):
    p = _payload(api.client.get("/api/visualization/impact?group_by=state&min_op_time=0"))
    for row in p["grouped"]["rows"]:
        for e in row["impacts"].values():
            assert e["impact_intensity_per_mwh"] is None or e["impact_intensity_per_mwh"] > 0


def test_impact_errors(api):
    assert api.client.get("/api/visualization/impact?group_by=bogus").status_code == 400
    assert api.client.get("/api/visualization/impact?states=ZZ").status_code == 404


# ---- exports -----------------------------------------------------------------
def _wb(resp):
    import openpyxl
    return openpyxl.load_workbook(io.BytesIO(resp.data))


def test_traci_export_has_summary_factors_grouped_and_metadata(api):
    r = api.client.get("/api/export?export_type=traci&group_by=state&format=xlsx&states=KY,OH")
    wb = _wb(r)
    assert wb.sheetnames == ["Impact Summary", "Factors Used", "Impact by state", "Metadata"]
    header = [c.value for c in next(wb["Impact by state"].iter_rows(max_row=1))]
    assert "Global Warming (kg CO2 eq)" in header and "Global Warming (kg CO2 eq per MWh)" in header
    meta = {row[0].value: row[1].value for row in wb["Metadata"].iter_rows(min_row=2)}
    assert meta["traci_version"] == "2.2" and json.loads(meta["dashboard_filters"]) == {"states": ["KY", "OH"]}
    assert "do not measure" in meta["interpretation_note"] and "907.18474" in meta["impact_formula"]


def test_filtered_records_export_matches_dashboard_filters(api):
    r = api.client.get("/api/export?dataset=annual&format=json&states=KY&years=2024&unit_type=boiler")
    rows = json.loads(r.data)["Emissions"]
    assert rows and {x["state"] for x in rows} == {"KY"} and {x["reporting_year"] for x in rows} == {2024}
    meta = json.loads(r.data)["metadata"]
    assert meta["dashboard_filters"]["states"] == ["KY"] and meta["software_version"]
    assert api.client.get("/api/export?dataset=annual&states=ZZ").status_code == 404


# ---- front-end helper tests (pure JS, run with Node when available) ----------
def test_javascript_helpers_pass_under_node():
    if shutil.which("node") is None:
        pytest.skip("node is not installed")
    root = Path(__file__).resolve().parent.parent
    script, page = root / "tests" / "viz_helpers.test.js", root / "Visualization.html"
    if not script.exists() or not page.exists():
        pytest.skip("viz_helpers.test.js or Visualization.html not found")
    out = subprocess.run(["node", str(script), str(page)], capture_output=True, text=True)
    assert out.returncode == 0, out.stdout + out.stderr
