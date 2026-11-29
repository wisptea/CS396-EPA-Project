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

PIPELINE_VERSION = "2.1.0"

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


def run_co2_prediction_pipeline(
    df, target_col="co2_mass_short_tons", test_year=None, forecast_year=None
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
        raise ValueError("Not enough valid records (minimum 10 required) to train and evaluate models.")

    if not all_features:
        raise ValueError("No valid feature columns available for training.")

    unique_years = (
        sorted([int(y) for y in clean_df["reporting_year"].dropna().unique()])
        if "reporting_year" in clean_df.columns
        else []
    )

    if len(unique_years) > 1:
        split_year = (
            int(test_year)
            if (test_year and int(test_year) in unique_years)
            else unique_years[-1]
        )
        train_df = clean_df[clean_df["reporting_year"] < split_year]
        test_df = clean_df[clean_df["reporting_year"] == split_year]

        if len(train_df) > 0 and len(test_df) > 0:
            split_method = f"Chronological Split (Train: < {split_year}, Test: {split_year})"
            X_train, y_train = train_df[all_features], train_df[target_col]
            X_test, y_test = test_df[all_features], test_df[target_col]
        else:
            split_method = "Random 80/20 Split"
            X_train, X_test, y_train, y_test = train_test_split_custom(clean_df, all_features, target_col)
    else:
        split_method = "Random 80/20 Split (Single Year Dataset)"
        X_train, X_test, y_train, y_test = train_test_split_custom(clean_df, all_features, target_col)

    preprocessor = build_preprocessor(numeric_features, categorical_features)

    models = [
        ("Baseline (Mean Predictor)", "baseline", DummyRegressor(strategy="mean")),
        ("Candidate 1 (Ridge Regression)", "ridge", _build_regressor("ridge")),
        ("Candidate 2 (Random Forest)", "rf", _build_regressor("rf")),
    ]

    evaluation_results = []
    predictions_sample = pd.DataFrame({"actual_target": y_test.values})

    test_indices = y_test.index
    for id_col in ["facility_id", "facility_name", "unit_id", "reporting_year"]:
        if id_col in clean_df.columns:
            predictions_sample[id_col] = clean_df.loc[test_indices, id_col].values

    best_r2 = -np.inf
    best_kind = "rf"
    best_model_label = "Candidate 2 (Random Forest)"
    candidate_idx = 0

    for model_name, kind, regressor in models:
        clf = Pipeline(steps=[("preprocessor", preprocessor), ("regressor", regressor)])
        clf.fit(X_train, y_train)
        y_pred = clf.predict(X_test)

        mae = mean_absolute_error(y_test, y_pred)
        rmse = np.sqrt(mean_squared_error(y_test, y_pred))
        r2 = r2_score(y_test, y_pred)

        evaluation_results.append({
            "model": model_name,
            "parameters": MODEL_HYPERPARAMETERS.get(model_name, {}),
            "mae": round(float(mae), 2),
            "rmse": round(float(rmse), 2),
            "mae_short_tons": round(float(mae), 2),
            "rmse_short_tons": round(float(rmse), 2),
            "r2_score": round(float(r2), 4),
        })

        if kind == "baseline":
            predictions_sample["baseline_pred"] = np.round(y_pred, 2)
        else:
            candidate_idx += 1
            predictions_sample[f"candidate_{candidate_idx}_pred"] = np.round(y_pred, 2)
            if r2 > best_r2:
                best_r2 = r2
                best_kind = kind
                best_model_label = model_name

    training_ranges = {}
    for feat in numeric_features:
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
            for feat in numeric_features:
                unit_dict[feat] = round(float(r[feat]), 2) if pd.notna(r[feat]) else 0.0
            baseline_units.append(unit_dict)

    return {
        "pipeline_version": PIPELINE_VERSION,
        "target": target_col,
        "features_used": all_features,
        "numeric_features": numeric_features,
        "categorical_features": categorical_features,
        "model_hyperparameters": MODEL_HYPERPARAMETERS,
        "split_method": split_method,
        "train_records": int(len(X_train)),
        "test_records": int(len(X_test)),
        "known_years": unique_years,
        "training_ranges": training_ranges,
        "baseline_units": baseline_units,
        "model_metrics": evaluation_results,
        "sample_predictions": predictions_sample.head(25).replace({np.nan: None}).to_dict(orient="records"),
        "future_forecast": future_forecast,
    }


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

    if model_choice == "ridge":
        regressor = _build_regressor("ridge")
        model_label = "Candidate 1 (Ridge Regression)"
        params_used = MODEL_HYPERPARAMETERS["Candidate 1 (Ridge Regression)"]
    elif model_choice == "rf":
        regressor = _build_regressor("rf")
        model_label = "Candidate 2 (Random Forest)"
        params_used = MODEL_HYPERPARAMETERS["Candidate 2 (Random Forest)"]
    else:
        split_idx = max(1, int(len(clean_df) * 0.8))
        tr_df, te_df = clean_df.iloc[:split_idx], clean_df.iloc[split_idx:]
        best_choice = "rf"
        model_label = "Candidate 2 (Random Forest)"
        params_used = MODEL_HYPERPARAMETERS["Candidate 2 (Random Forest)"]
        if len(te_df) >= 3:
            best_score = -np.inf
            for cand_key, cand_lbl in [("ridge", "Candidate 1 (Ridge Regression)"), ("rf", "Candidate 2 (Random Forest)")]:
                p = Pipeline([("preprocessor", build_preprocessor(numeric_features, categorical_features)), ("regressor", _build_regressor(cand_key))])
                p.fit(tr_df[all_features], tr_df[target_col])
                sc = r2_score(te_df[target_col], p.predict(te_df[all_features]))
                if sc > best_score:
                    best_score = sc
                    best_choice = cand_key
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
        "interpretation_note": (
            "Sensitivity and scenario outputs illustrate how the fitted statistical model responds to "
            "perturbed inputs; they do not by themselves prove a real-world causal effect."
        ),
    }


def generate_future_forecast(
    clean_df,
    numeric_features,
    categorical_features,
    target_col,
    best_regressor,
    best_model_label,
    forecast_year=None,
):
    if "reporting_year" not in clean_df.columns or clean_df["reporting_year"].dropna().empty:
        return None

    all_features = numeric_features + categorical_features
    full_pipeline = Pipeline(
        steps=[
            ("preprocessor", build_preprocessor(numeric_features, categorical_features)),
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

    group_cols = [c for c in ["facility_id", "unit_id"] if c in clean_df.columns]
    if not group_cols:
        return None

    future_rows = []
    for _, grp in clean_df.groupby(group_cols):
        grp_sorted = grp.sort_values("reporting_year")
        latest_row = grp_sorted.iloc[-1].to_dict()

        slopes = {}
        for feat in numeric_features:
            valid = grp_sorted[["reporting_year", feat]].dropna()
            if len(valid) >= 2 and valid["reporting_year"].nunique() >= 2:
                lr = LinearRegression()
                lr.fit(valid[["reporting_year"]], valid[feat])
                slopes[feat] = float(lr.coef_[0]) * 0.5
            else:
                slopes[feat] = 0.0

        last_yr = int(latest_row["reporting_year"])
        for f_year in future_years:
            dt = f_year - last_yr
            proj_row = {
                "facility_id": latest_row.get("facility_id"),
                "facility_name": latest_row.get("facility_name", "Unknown"),
                "unit_id": latest_row.get("unit_id", "—"),
                "state": latest_row.get("state", "Unknown"),
                "primary_fuel_type": latest_row.get("primary_fuel_type", "Unknown"),
                "reporting_year": f_year,
                "last_actual_target": float(latest_row.get(target_col, 0.0)),
            }
            if "unit_type" in categorical_features:
                proj_row["unit_type"] = latest_row.get("unit_type", "Unknown")

            for feat in numeric_features:
                base_val = latest_row.get(feat)
                if pd.notna(base_val):
                    proj_row[feat] = max(0.0, float(base_val) + slopes[feat] * dt)
                else:
                    proj_row[feat] = np.nan

            future_rows.append(proj_row)

    if not future_rows:
        return None

    future_df = pd.DataFrame(future_rows)
    future_df["predicted_value"] = np.maximum(
        0.0, full_pipeline.predict(future_df[all_features])
    )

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
        last_val = r["last_actual_target"]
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
    }


def build_preprocessor(numeric_features, categorical_features):
    numeric_transformer = Pipeline(
        steps=[
            ("imputer", SimpleImputer(strategy="median")),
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