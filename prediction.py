import numpy as np
import pandas as pd
from sklearn.compose import ColumnTransformer
from sklearn.dummy import DummyRegressor
from sklearn.ensemble import RandomForestRegressor
from sklearn.impute import SimpleImputer
from sklearn.linear_model import LinearRegression, Ridge
from sklearn.metrics import mean_absolute_error, mean_squared_error, r2_score
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import OneHotEncoder, StandardScaler

PIPELINE_VERSION = "2.3.0"

MODEL_HYPERPARAMETERS = {
    "Baseline (Mean Predictor)": {"strategy": "mean"},
    "Candidate 1 (Ridge Regression)": {"alpha": 1.0, "random_state": 42},
    "Candidate 2 (Random Forest)": {
        "n_estimators": 50,
        "max_depth": 10,
        "random_state": 42,
        "n_jobs": -1,
    },
}

NUMERIC_CANDIDATES = [
    "gross_load_mwh",
    "heat_input_mmbtu",
    "sum_of_the_operating_time",
    "steam_load_1000_lb",
]
CATEGORICAL_CANDIDATES = ["primary_fuel_type", "unit_type", "state"]

ALLOWED_TARGETS = {
    "co2_mass_short_tons",
    "so2_mass_short_tons",
    "nox_mass_short_tons",
    "gross_load_mwh",
    "heat_input_mmbtu",
    "sum_of_the_operating_time",
}


def _resolve_target(target_col):
    return target_col if target_col in ALLOWED_TARGETS else "co2_mass_short_tons"


def _build_regressor(kind="rf"):
    if kind == "ridge":
        params = MODEL_HYPERPARAMETERS["Candidate 1 (Ridge Regression)"]
        return Ridge(**params)
    params = MODEL_HYPERPARAMETERS["Candidate 2 (Random Forest)"]
    return RandomForestRegressor(**params)


EMISSION_TARGETS = {"co2_mass_short_tons", "so2_mass_short_tons", "nox_mass_short_tons"}

# Target-leakage control (prediction module)
# -----------------------------------------
# Same-year gross load, heat input and operating time (almost) determine same-year
# emissions, so they must not be inputs to a model that claims to PREDICT. The prediction
# module therefore uses only information from the previous calendar year of the same unit
# (prev_year_<column>) plus static categories (fuel, unit type, state).
# The sensitivity module intentionally keeps same-year drivers: the Phase 2 spec asks users
# to vary gross load / heat input and watch the model respond, which describes model
# behaviour and is labelled "explanatory", not predictive.
LAG_PREFIX = "prev_year_"
LAG_DRIVER_COLUMNS = ["gross_load_mwh", "heat_input_mmbtu", "sum_of_the_operating_time"]


def add_lag_features(df, target_col):
    """Adds previous-calendar-year values of the target and the driver columns, per unit.

    A lag exists only when the same (facility_id, unit_id) has a record in exactly the
    previous reporting year; gaps stay missing (NaN) and are never filled with zero.
    Returns (frame_with_lags, lag_column_names). The original index is preserved.
    """
    out = df.copy()
    keys = ["facility_id", "unit_id", "reporting_year"]
    if not set(keys).issubset(out.columns):
        return out, []

    out["reporting_year"] = pd.to_numeric(out["reporting_year"], errors="coerce")
    sources = [target_col] + [c for c in LAG_DRIVER_COLUMNS if c != target_col and c in out.columns]
    for col in sources:
        out[col] = pd.to_numeric(out[col], errors="coerce")

    prior = out[keys + sources].copy()
    prior = prior.dropna(subset=["reporting_year"])
    prior["reporting_year"] = prior["reporting_year"] + 1          # value of year Y feeds year Y+1
    prior = prior.rename(columns={c: LAG_PREFIX + c for c in sources})
    prior = prior.drop_duplicates(subset=keys)

    original_index = out.index
    out = out.reset_index(drop=True).merge(prior, on=keys, how="left")
    out.index = original_index
    lag_cols = [LAG_PREFIX + c for c in sources]
    return out, lag_cols


def _prepare_leak_free_frame(df, target_col):
    """Coerces numerics, adds lag features, drops rows without a target.

    Returns (frame, lag_feature_names, categorical_features, raw_numeric_columns).
    Lag columns that are empty everywhere (for example single-year data) are dropped.
    """
    raw_numeric = [c for c in NUMERIC_CANDIDATES if c in df.columns and c != target_col]
    work = df.copy()
    for col in raw_numeric + [target_col]:
        work[col] = pd.to_numeric(work[col], errors="coerce")

    work, lag_cols = add_lag_features(work, target_col)
    work = work.dropna(subset=[target_col]).copy()
    lag_cols = [c for c in lag_cols if work[c].notna().any()]

    # A unit with no record in the previous reporting year has no history to predict from
    # (this includes every unit in the first year of data). Keeping those rows would put an
    # all-empty lag column into the training years, so the models could not learn from
    # history at all. They are excluded instead; units that skipped a year are excluded too.
    target_lag = LAG_PREFIX + target_col
    if target_lag in lag_cols:
        work = work[work[target_lag].notna()].copy()
        lag_cols = [c for c in lag_cols if work[c].notna().any()]
    categorical = [c for c in CATEGORICAL_CANDIDATES if c in work.columns]
    return work, lag_cols, categorical, raw_numeric


def _finite(x, ndigits=4):
    """Rounded float, or None when the value is NaN/inf (keeps JSON valid)."""
    try:
        x = float(x)
    except (TypeError, ValueError):
        return None
    return round(x, ndigits) if np.isfinite(x) else None


def _mape(y_true, y_pred):
    """Mean absolute percentage error over non-zero actuals; None if undefined."""
    y_true = np.asarray(y_true, dtype=float)
    y_pred = np.asarray(y_pred, dtype=float)
    mask = y_true != 0
    if not mask.any():
        return None
    return _finite(np.mean(np.abs((y_true[mask] - y_pred[mask]) / y_true[mask])) * 100.0, 2)


def _regression_metrics(y_true, y_pred):
    return {
        "mae": _finite(mean_absolute_error(y_true, y_pred), 2),
        "rmse": _finite(np.sqrt(mean_squared_error(y_true, y_pred)), 2),
        "r2": _finite(r2_score(y_true, y_pred), 4) if len(y_true) >= 2 else None,
        "mape_pct": _mape(y_true, y_pred),
    }


def _chronological_frames(clean_df, test_year=None):
    """
    Earlier years -> train, the year before the test year -> validation,
    the test year (default: most recent) -> final test.
    With only two usable years there is no validation period (val is None).
    Returns None when a chronological split is not possible.
    """
    if "reporting_year" not in clean_df.columns:
        return None
    yr = pd.to_numeric(clean_df["reporting_year"], errors="coerce")
    years = sorted(int(y) for y in yr.dropna().unique())
    if len(years) < 2:
        return None
    split_year = int(test_year) if (test_year and int(test_year) in years) else years[-1]
    prior = [y for y in years if y < split_year]
    if not prior:
        return None

    test_df = clean_df[yr == split_year]
    if len(prior) >= 2:
        val_year = prior[-1]
        train_df = clean_df[yr < val_year]
        val_df = clean_df[yr == val_year]
        train_years = [y for y in prior if y < val_year]
    else:
        val_year = None
        train_df = clean_df[yr < split_year]
        val_df = None
        train_years = prior
    if len(train_df) == 0 or len(test_df) == 0:
        return None
    return {
        "train": train_df, "val": val_df, "test": test_df,
        "train_years": train_years,
        "val_year": val_year,
        "test_year": split_year,
    }


def _pick_best_candidate(train_df, eval_df, numeric_features, categorical_features, target_col):
    """Fit Ridge and RF on train_df and return the key with the lowest MAE on eval_df."""
    feats = numeric_features + categorical_features
    best_key, best_mae = "rf", np.inf
    for key in ("ridge", "rf"):
        p = Pipeline([
            ("preprocessor", build_preprocessor(numeric_features, categorical_features)),
            ("regressor", _build_regressor(key)),
        ])
        p.fit(train_df[feats], train_df[target_col])
        mae = mean_absolute_error(eval_df[target_col], p.predict(eval_df[feats]))
        if mae < best_mae:
            best_key, best_mae = key, mae
    return best_key


def run_co2_prediction_pipeline(
    df, target_col="co2_mass_short_tons", test_year=None, forecast_year=None,
    include_full_predictions=False,
):
    target_col = _resolve_target(target_col)
    # Leak-free inputs: previous-year values of the same unit + static categories only.
    clean_df, numeric_features, categorical_features, raw_numeric = _prepare_leak_free_frame(df, target_col)
    all_features = numeric_features + categorical_features

    if len(clean_df) < 10:
        raise ValueError("Not enough valid records (minimum 10 required) to train and evaluate models.")

    if not all_features:
        raise ValueError("No valid feature columns available for training.")

    unique_years = (
        sorted([int(y) for y in clean_df["reporting_year"].dropna().unique()])
        if "reporting_year" in clean_df.columns
        else []
    )

    frames = _chronological_frames(clean_df, test_year)
    val_df = None
    training_period = testing_period = validation_period = None
    if frames:
        train_df, val_df, test_df = frames["train"], frames["val"], frames["test"]
        tr_y = frames["train_years"]
        training_period = f"{tr_y[0]}-{tr_y[-1]}" if len(tr_y) > 1 else str(tr_y[0])
        testing_period = str(frames["test_year"])
        if val_df is not None and len(val_df) > 0:
            validation_period = str(frames["val_year"])
            split_method = (
                f"Chronological Split (Train: {training_period}, "
                f"Validation: {validation_period}, Test: {testing_period})"
            )
        else:
            val_df = None
            split_method = (
                f"Chronological Split (Train: {training_period}, Test: {testing_period}; "
                "no validation year available)"
            )
        X_train, y_train = train_df[all_features], train_df[target_col]
        X_test, y_test = test_df[all_features], test_df[target_col]
    else:
        split_method = (
            "Random 80/20 Split (Single Year Dataset)" if len(unique_years) <= 1
            else "Random 80/20 Split (chronological split not possible)"
        )
        X_train, X_test, y_train, y_test = train_test_split_custom(clean_df, all_features, target_col)
        train_df = clean_df.loc[X_train.index]

    models = [
        ("Baseline (Mean Predictor)", "baseline", DummyRegressor(strategy="mean")),
        ("Candidate 1 (Ridge Regression)", "ridge", _build_regressor("ridge")),
        ("Candidate 2 (Random Forest)", "rf", _build_regressor("rf")),
    ]

    evaluation_results = []
    predictions_full = pd.DataFrame({"actual_target": y_test.values})
    test_indices = y_test.index
    for id_col in ["facility_id", "facility_name", "unit_id", "reporting_year"]:
        if id_col in clean_df.columns:
            predictions_full[id_col] = clean_df.loc[test_indices, id_col].values

    selection_scores = {}
    candidate_idx = 0
    for model_name, kind, regressor in models:
        clf = Pipeline(steps=[
            ("preprocessor", build_preprocessor(numeric_features, categorical_features, add_indicator=True)),
            ("regressor", regressor),
        ])
        clf.fit(X_train, y_train)
        y_pred = clf.predict(X_test)
        test_m = _regression_metrics(y_test, y_pred)

        row = {
            "model": model_name,
            "parameters": MODEL_HYPERPARAMETERS.get(model_name, {}),
            "mae": test_m["mae"],
            "rmse": test_m["rmse"],
            "mae_short_tons": test_m["mae"],
            "rmse_short_tons": test_m["rmse"],
            "r2_score": test_m["r2"],
            "mape_pct": test_m["mape_pct"],
        }
        sel_mae = test_m["mae"]
        if val_df is not None:
            val_m = _regression_metrics(val_df[target_col], clf.predict(val_df[all_features]))
            row.update({
                "val_mae": val_m["mae"], "val_rmse": val_m["rmse"],
                "val_r2": val_m["r2"], "val_mape_pct": val_m["mape_pct"],
            })
            sel_mae = val_m["mae"]
        evaluation_results.append(row)

        if kind == "baseline":
            predictions_full["baseline_pred"] = np.round(y_pred, 2)
        else:
            candidate_idx += 1
            predictions_full[f"candidate_{candidate_idx}_pred"] = np.round(y_pred, 2)
            selection_scores[kind] = (model_name, sel_mae if sel_mae is not None else np.inf)

    # Model selection uses the validation year when one exists, so the final test
    # year stays untouched. Without a validation year it falls back to the test set
    # (optimistic) and says so.
    best_kind = min(selection_scores, key=lambda k: selection_scores[k][1])
    best_model_label = selection_scores[best_kind][0]
    if val_df is not None:
        selection_basis = f"Lowest MAE on validation year {validation_period} (test year untouched)"
    else:
        selection_basis = "Lowest MAE on the test set (no validation year available; test scores are optimistic)"

    training_ranges = {}
    for feat in raw_numeric + numeric_features:
        valid_s = clean_df[feat].dropna()
        if not valid_s.empty:
            training_ranges[feat] = {
                "min": round(float(valid_s.min()), 2),
                "max": round(float(valid_s.max()), 2),
                "median": round(float(valid_s.median()), 2),
            }

    future_forecast = generate_future_forecast(
        clean_df=clean_df,
        numeric_features=numeric_features,
        categorical_features=categorical_features,
        target_col=target_col,
        best_regressor=_build_regressor(best_kind),
        best_model_label=best_model_label,
        forecast_year=forecast_year,
    )

    baseline_units = []
    if {"facility_id", "unit_id"}.issubset(clean_df.columns):
        latest_per_unit = (
            clean_df.sort_values("reporting_year")
            .groupby(["facility_id", "unit_id"], as_index=False)
            .last()
            .sort_values(target_col, ascending=False)
            .head(30)
        )
        for _, r in latest_per_unit.iterrows():
            unit_dict = {
                "key": f"{int(r['facility_id'])}::{r['unit_id']}",
                "label": f"{r.get('facility_name', 'Facility')} (ID {int(r['facility_id'])}) - Unit {r['unit_id']} [{int(r.get('reporting_year', 0))}]",
                "facility_id": int(r["facility_id"]),
                "facility_name": str(r.get("facility_name", "Unknown")),
                "unit_id": str(r["unit_id"]),
                "state": str(r.get("state", "Unknown")),
                "primary_fuel_type": str(r.get("primary_fuel_type", "Unknown")),
                "unit_type": str(r.get("unit_type", "Unknown")),
                "actual_target": round(float(r[target_col]), 2),
            }
            for feat in raw_numeric:
                unit_dict[feat] = round(float(r[feat]), 2) if pd.notna(r[feat]) else 0.0
            baseline_units.append(unit_dict)

    excluded_same_year = [c for c in NUMERIC_CANDIDATES if c in df.columns and c != target_col]
    if numeric_features:
        leakage_note = (
            "Target leakage is controlled: same-year "
            + ", ".join(excluded_same_year)
            + " are NOT used as inputs. Predictions use only the previous calendar year's values "
            "for the same unit (prev_year_* features) plus fuel, unit type and state. Units with no "
            "previous-year record get a median fill with a missing-flag, and the final test year is "
            "predicted without any information from that year. Rows with no previous-year record "
            "(including the first year in the data) are excluded because there is no history to predict from."
        )
    else:
        leakage_note = (
            "Only one reporting year was found, so no previous-year history exists. Same-year "
            "load, heat input and operating time are still excluded to avoid leakage, which leaves "
            "only fuel, unit type and state as inputs; expect weak predictions. Load more years "
            "for a genuine forecast."
        )
    leakage_controls = {
        "same_year_features_excluded": excluded_same_year,
        "lag_features_used": numeric_features,
        "lag_rule": "value from the same facility/unit in exactly the previous reporting year; gaps stay missing",
        "rows_excluded": "units with no record in the previous reporting year (including the first year of data)",
        "missing_driver_lag_handling": "median imputation plus a missing-indicator flag (fit on training data only)",
    }

    result = {
        "pipeline_version": PIPELINE_VERSION,
        "target": target_col,
        "features_used": all_features,
        "numeric_features": numeric_features,
        "categorical_features": categorical_features,
        "model_hyperparameters": MODEL_HYPERPARAMETERS,
        "split_method": split_method,
        "training_period": training_period,
        "validation_period": validation_period,
        "testing_period": testing_period,
        "train_records": int(len(X_train)),
        "validation_records": int(len(val_df)) if val_df is not None else 0,
        "test_records": int(len(X_test)),
        "known_years": unique_years,
        "selected_model": best_model_label,
        "selection_basis": selection_basis,
        "leakage_note": leakage_note,
        "leakage_controls": leakage_controls,
        "training_ranges": training_ranges,
        "baseline_units": baseline_units,
        "model_metrics": evaluation_results,
        "sample_predictions": predictions_full.head(25).replace({np.nan: None}).to_dict(orient="records"),
        "future_forecast": future_forecast,
    }
    if include_full_predictions:
        result["full_predictions"] = predictions_full.replace({np.nan: None}).to_dict(orient="records")
    return result


def run_sensitivity_and_scenarios(
    df,
    target_col="co2_mass_short_tons",
    model_choice="best",
    baseline_inputs=None,
    sweep_variable="gross_load_mwh",
    min_multiplier=0.6,
    max_multiplier=1.4,
    steps=17,
    custom_fuel=None,
):
    target_col = _resolve_target(target_col)
    numeric_features = [c for c in NUMERIC_CANDIDATES if c in df.columns and c != target_col]
    categorical_features = [c for c in CATEGORICAL_CANDIDATES if c in df.columns]
    all_features = numeric_features + categorical_features

    clean_df = df.dropna(subset=[target_col]).copy()
    for col in numeric_features + [target_col]:
        clean_df[col] = pd.to_numeric(clean_df[col], errors="coerce")
    clean_df = clean_df.dropna(subset=[target_col])

    if len(clean_df) < 10:
        raise ValueError("Insufficient records to fit sensitivity model.")

    if not all_features:
        raise ValueError("No valid feature columns available for sensitivity analysis.")

    min_m = float(min_multiplier)
    max_m = float(max_multiplier)
    if min_m < 0 or max_m <= min_m:
        raise ValueError("Invalid sweep range: min_multiplier must be >= 0 and less than max_multiplier.")

    training_ranges = {}
    for feat in numeric_features:
        s = clean_df[feat].dropna()
        training_ranges[feat] = {
            "min": float(s.min()) if not s.empty else 0.0,
            "max": float(s.max()) if not s.empty else 0.0,
        }

    selection_basis = "Chosen by user"
    if model_choice == "ridge":
        regressor = _build_regressor("ridge")
        model_label = "Candidate 1 (Ridge Regression)"
        params_used = MODEL_HYPERPARAMETERS["Candidate 1 (Ridge Regression)"]
    elif model_choice == "rf":
        regressor = _build_regressor("rf")
        model_label = "Candidate 2 (Random Forest)"
        params_used = MODEL_HYPERPARAMETERS["Candidate 2 (Random Forest)"]
    else:
        # "Best" uses the same chronological train/validation logic as the prediction
        # module (validation year if available, else the test year), never a random cut.
        frames = _chronological_frames(clean_df)
        best_choice = "rf"
        if frames is not None:
            eval_df = frames["val"] if frames["val"] is not None else frames["test"]
            best_choice = _pick_best_candidate(
                frames["train"], eval_df, numeric_features, categorical_features, target_col
            )
            selection_basis = (
                f"Lowest MAE on validation year {frames['val_year']}" if frames["val"] is not None
                else f"Lowest MAE on test year {frames['test_year']} (no validation year available)"
            )
        else:
            selection_basis = "Default (Random Forest): chronological selection not possible"
        cand_lbl = (
            "Candidate 1 (Ridge Regression)" if best_choice == "ridge" else "Candidate 2 (Random Forest)"
        )
        model_label = f"{cand_lbl} (Auto-Best)"
        params_used = MODEL_HYPERPARAMETERS[cand_lbl]
        regressor = _build_regressor(best_choice)

    pipeline = Pipeline(steps=[
        ("preprocessor", build_preprocessor(numeric_features, categorical_features)),
        ("regressor", regressor),
    ])
    pipeline.fit(clean_df[all_features], clean_df[target_col])

    base_row = {}
    for feat in numeric_features:
        if baseline_inputs and feat in baseline_inputs and baseline_inputs[feat] is not None:
            base_row[feat] = float(baseline_inputs[feat])
        else:
            med = clean_df[feat].median()
            base_row[feat] = float(med) if pd.notna(med) else 0.0

    for cat in categorical_features:
        if baseline_inputs and cat in baseline_inputs and baseline_inputs[cat]:
            base_row[cat] = str(baseline_inputs[cat])
        else:
            mode_val = clean_df[cat].dropna().mode()
            base_row[cat] = str(mode_val.iloc[0]) if not mode_val.empty else "Unknown"

    baseline_pred = float(max(0.0, pipeline.predict(pd.DataFrame([base_row])[all_features])[0]))

    if sweep_variable not in numeric_features:
        sweep_variable = numeric_features[0]

    base_var_val = base_row.get(sweep_variable, 0.0)
    if base_var_val <= 0:
        base_var_val = max(1.0, training_ranges[sweep_variable]["max"] * 0.25)

    multipliers = np.linspace(min_m, max_m, max(3, int(steps)))
    sweep_rows = []
    for m in multipliers:
        r = dict(base_row)
        r[sweep_variable] = max(0.0, base_var_val * float(m))
        sweep_rows.append(r)

    sweep_preds = np.maximum(0.0, pipeline.predict(pd.DataFrame(sweep_rows)[all_features]))
    var_range = training_ranges.get(sweep_variable, {"min": 0.0, "max": np.inf})

    oat_curve = []
    for m, r, pred in zip(multipliers, sweep_rows, sweep_preds):
        in_val = float(r[sweep_variable])
        abs_change = float(pred) - baseline_pred
        pct_change = ((abs_change / baseline_pred) * 100.0) if baseline_pred > 0 else 0.0
        out_of_range = bool(in_val < var_range["min"] or in_val > var_range["max"])
        oat_curve.append({
            "multiplier": round(float(m), 3),
            "multiplier_pct": round((float(m) - 1.0) * 100.0, 1),
            "input_value": round(in_val, 2),
            "predicted_value": round(float(pred), 2),
            "absolute_change": round(abs_change, 2),
            "percentage_change": round(pct_change, 2),
            "out_of_training_range": out_of_range,
        })

    alt_fuel = custom_fuel or ("Natural Gas" if "coal" in base_row.get("primary_fuel_type", "").lower() else "Coal")
    scenario_defs = [
        ("Baseline", dict(base_row), "Current baseline operating profile"),
        ("Gross Load +10%", {**base_row, "gross_load_mwh": base_row.get("gross_load_mwh", 0.0) * 1.10},
         "Gross load increased by 10%"),
        ("Heat Input -5%", {**base_row, "heat_input_mmbtu": base_row.get("heat_input_mmbtu", 0.0) * 0.95},
         "Heat input reduced by 5%"),
        (f"Fuel Switch ({alt_fuel})", {**base_row, "primary_fuel_type": alt_fuel},
         f"Primary fuel switched to {alt_fuel}"),
        ("High-Efficiency Combined", {
            **base_row,
            "gross_load_mwh": base_row.get("gross_load_mwh", 0.0) * 1.05,
            "heat_input_mmbtu": base_row.get("heat_input_mmbtu", 0.0) * 0.90,
        }, "Combined +5% gross load with -10% heat input"),
    ]

    scenarios_out = []
    for name, s_row, desc in scenario_defs:
        s_pred = float(max(0.0, pipeline.predict(pd.DataFrame([s_row])[all_features])[0]))
        abs_diff = s_pred - baseline_pred
        pct_diff = ((abs_diff / baseline_pred) * 100.0) if baseline_pred > 0 else 0.0

        warnings = []
        for feat in numeric_features:
            val = float(s_row.get(feat, 0.0))
            f_min = training_ranges[feat]["min"]
            f_max = training_ranges[feat]["max"]
            if val < f_min or val > f_max:
                warnings.append(f"{feat}={round(val, 1)} outside training range [{round(f_min, 1)}, {round(f_max, 1)}]")

        for cat in categorical_features:
            seen = {str(v).lower() for v in clean_df[cat].dropna().unique()}
            if str(s_row.get(cat, "")).lower() not in seen and s_row.get(cat) != base_row.get(cat):
                warnings.append(
                    f"{cat}='{s_row.get(cat)}' never appears in the training data; "
                    "any change shown only reflects removing the original category, not a learned effect of the new one"
                )

        scenarios_out.append({
            "scenario": name,
            "description": desc,
            "predicted_value": round(s_pred, 2),
            "absolute_change": round(abs_diff, 2),
            "percentage_change": round(pct_diff, 2),
            "out_of_range_warnings": warnings,
        })

    return {
        "pipeline_version": PIPELINE_VERSION,
        "model_used": model_label,
        "model_parameters": params_used,
        "model_selection_basis": selection_basis,
        "features_used": all_features,
        "target": target_col,
        "baseline_inputs": base_row,
        "baseline_prediction": round(baseline_pred, 2),
        "sweep_variable": sweep_variable,
        "sweep_config": {
            "min_multiplier": min_m,
            "max_multiplier": max_m,
            "steps": max(3, int(steps)),
        },
        "baseline_variable_value": round(float(base_var_val), 2),
        "training_range": {
            "min": round(float(var_range["min"]), 2),
            "max": round(float(var_range["max"]), 2),
        },
        "oat_curve": oat_curve,
        "scenarios": scenarios_out,
        "model_scope": "explanatory",
        "model_scope_note": (
            "The sensitivity model deliberately uses same-year gross load, heat input and operating "
            "time so users can see how the fitted model responds to them. It describes model "
            "behaviour; it is NOT the leak-free predictive model evaluated in the prediction module."
        ),
        "interpretation_note": (
            "Sensitivity and scenario outputs illustrate how the fitted statistical model responds to "
            "perturbed inputs; they do not by themselves prove a real-world causal effect."
        ),
    }


def _driver_slope(history, column):
    """Damped (half) linear trend per year for one unit's driver column; 0 when undefined."""
    valid = history[["reporting_year", column]].dropna()
    if len(valid) >= 2 and valid["reporting_year"].nunique() >= 2:
        slope = np.polyfit(valid["reporting_year"].astype(float), valid[column].astype(float), 1)[0]
        return float(slope) * 0.5
    return 0.0


def generate_future_forecast(
    clean_df,
    numeric_features,
    categorical_features,
    target_col,
    best_regressor,
    best_model_label,
    forecast_year=None,
):
    """Recursive, leak-free multi-year forecast.

    The model only sees previous-year values. Year L+1 is predicted from the last actual
    year L; year L+2 then uses the L+1 *prediction* for the target and trend-projected
    drivers for load, heat input and operating time, and so on. Only units that reported in
    the latest known year are forecast. Uncertainty grows with every step.
    """
    if "reporting_year" not in clean_df.columns or clean_df["reporting_year"].dropna().empty:
        return None
    group_cols = [c for c in ["facility_id", "unit_id"] if c in clean_df.columns]
    if not group_cols or not numeric_features:
        return None

    all_features = numeric_features + categorical_features
    full_pipeline = Pipeline(
        steps=[
            ("preprocessor", build_preprocessor(numeric_features, categorical_features, add_indicator=True)),
            ("regressor", best_regressor),
        ]
    )
    full_pipeline.fit(clean_df[all_features], clean_df[target_col])

    max_known_year = int(clean_df["reporting_year"].max())
    target_end_year = (
        int(forecast_year)
        if (forecast_year and int(forecast_year) > max_known_year)
        else max_known_year + 3
    )
    future_years = list(range(max_known_year + 1, target_end_year + 1))

    hist_yearly = (
        clean_df.groupby("reporting_year")[target_col]
        .agg(["sum", "mean", "count"])
        .reset_index()
        .sort_values("reporting_year")
    )
    historical_series = [
        {
            "year": int(row["reporting_year"]),
            "total_value": round(float(row["sum"]), 2),
            "mean_value": round(float(row["mean"]), 2),
            "unit_count": int(row["count"]),
        }
        for _, row in hist_yearly.iterrows()
    ]

    # Names of the underlying columns behind each lag feature (target + drivers).
    sources = [f[len(LAG_PREFIX):] for f in numeric_features if f.startswith(LAG_PREFIX)]
    drivers = [c for c in sources if c != target_col]

    units = []
    for _, grp in clean_df.groupby(group_cols):
        grp_sorted = grp.sort_values("reporting_year")
        latest = grp_sorted.iloc[-1]
        if int(latest["reporting_year"]) != max_known_year:
            continue  # not active in the latest year -> not forecast
        rec = {
            "facility_id": latest.get("facility_id"),
            "facility_name": latest.get("facility_name", "Unknown"),
            "unit_id": latest.get("unit_id", "—"),
            "state": latest.get("state", "Unknown"),
            "primary_fuel_type": latest.get("primary_fuel_type", "Unknown"),
            "last_actual_target": float(latest[target_col]),
            "_target_state": float(latest[target_col]),
        }
        if "unit_type" in categorical_features:
            rec["unit_type"] = latest.get("unit_type", "Unknown")
        for col in drivers:
            base_val = latest.get(col)
            rec[f"_base_{col}"] = float(base_val) if pd.notna(base_val) else np.nan
            rec[f"_slope_{col}"] = _driver_slope(grp_sorted, col)
        units.append(rec)

    if not units:
        return None
    state_df = pd.DataFrame(units)

    # carried "previous year" values for the first forecast year = last actual values
    prev_values = {target_col: state_df["_target_state"].to_numpy(dtype=float)}
    for col in drivers:
        prev_values[col] = state_df[f"_base_{col}"].to_numpy(dtype=float)

    yearly_frames = []
    for step, f_year in enumerate(future_years, start=1):
        X = pd.DataFrame(index=state_df.index)
        for cat in categorical_features:
            X[cat] = state_df[cat] if cat in state_df.columns else "Unknown"
        for col in sources:
            X[LAG_PREFIX + col] = prev_values[col]
        preds = np.maximum(0.0, full_pipeline.predict(X[all_features]))

        frame = state_df[["facility_id", "facility_name", "unit_id", "state",
                          "primary_fuel_type", "last_actual_target"]].copy()
        frame["reporting_year"] = f_year
        frame["predicted_value"] = preds
        yearly_frames.append(frame)

        # roll forward: this year's prediction / projected drivers become next year's "previous year"
        prev_values[target_col] = preds
        for col in drivers:
            projected = state_df[f"_base_{col}"] + state_df[f"_slope_{col}"] * step
            prev_values[col] = np.maximum(0.0, projected.to_numpy(dtype=float))

    future_df = pd.concat(yearly_frames, ignore_index=True)

    proj_yearly = (
        future_df.groupby("reporting_year")["predicted_value"]
        .agg(["sum", "mean", "count"])
        .reset_index()
        .sort_values("reporting_year")
    )
    projected_series = [
        {
            "year": int(row["reporting_year"]),
            "total_value": round(float(row["sum"]), 2),
            "mean_value": round(float(row["mean"]), 2),
            "unit_count": int(row["count"]),
        }
        for _, row in proj_yearly.iterrows()
    ]

    final_year_df = (
        future_df[future_df["reporting_year"] == target_end_year]
        .sort_values("predicted_value", ascending=False)
        .head(25)
    )
    facility_forecasts = []
    for _, r in final_year_df.iterrows():
        last_val = float(r["last_actual_target"])
        pred_val = float(r["predicted_value"])
        pct_change = ((pred_val - last_val) / last_val * 100.0) if last_val > 0 else 0.0
        facility_forecasts.append({
            "facility_id": int(r["facility_id"]) if pd.notna(r["facility_id"]) else None,
            "facility_name": r["facility_name"],
            "unit_id": r["unit_id"],
            "state": r["state"],
            "primary_fuel_type": r["primary_fuel_type"],
            "forecast_year": int(r["reporting_year"]),
            "last_actual_value": round(last_val, 2),
            "predicted_value": round(pred_val, 2),
            "projected_change_pct": round(pct_change, 2),
        })

    return {
        "model_used": best_model_label,
        "base_year": max_known_year,
        "target_forecast_year": target_end_year,
        "forecast_years": future_years,
        "historical_series": historical_series,
        "projected_series": projected_series,
        "facility_forecasts": facility_forecasts,
        "units_forecast": int(len(state_df)),
        "method_note": (
            "Recursive forecast: each year is predicted from the previous year's values. After the "
            "first forecast year the target input is the model's own earlier prediction and load, "
            "heat input and operating time follow a damped per-unit linear trend, so uncertainty "
            "grows with the horizon. Only units that reported in the latest known year are forecast."
        ),
    }


def build_preprocessor(numeric_features, categorical_features, add_indicator=False):
    # add_indicator=True appends a 0/1 "was missing" flag per numeric column that had gaps
    # in training, so a unit with no previous-year record is not silently treated as typical.
    numeric_transformer = Pipeline(
        steps=[
            ("imputer", SimpleImputer(strategy="median", add_indicator=add_indicator)),
            ("scaler", StandardScaler()),
        ]
    )
    categorical_transformer = Pipeline(
        steps=[
            ("imputer", SimpleImputer(strategy="constant", fill_value="Unknown")),
            ("onehot", OneHotEncoder(handle_unknown="ignore")),
        ]
    )
    return ColumnTransformer(
        transformers=[
            ("num", numeric_transformer, numeric_features),
            ("cat", categorical_transformer, categorical_features),
        ]
    )


def train_test_split_custom(df, features, target):
    train_df = df.sample(frac=0.8, random_state=42)
    test_df = df.drop(train_df.index)
    if len(test_df) == 0:
        test_df = train_df.sample(frac=0.2, random_state=42)
    return (
        train_df[features],
        test_df[features],
        train_df[target],
        test_df[target],
    )