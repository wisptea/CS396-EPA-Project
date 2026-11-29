import csv
import io
import json
import math
import os
from datetime import datetime, timezone
from urllib.parse import urlparse

import mysql.connector
from mysql.connector import Error
import pandas as pd
from dotenv import load_dotenv
from flask import Flask, Response, jsonify, render_template, request
from werkzeug.exceptions import HTTPException

from analytics import (
    GROUP_DIMENSIONS,
    RANK_METRICS,
    add_group_labels,
    calculate_derived_indicators,
    compare_groups,
    compute_rankings,
    compute_traci_by_group,
    list_groups,
    compute_all_descriptive_stats,
    compute_all_grouped_stats,
    compute_descriptive_stats,
    compute_grouped_stats,
    compute_traci_impacts,
    get_missing_value_summary,
    summarize_selection,
)

from prediction import (
    PIPELINE_VERSION,
    run_co2_prediction_pipeline,
    run_sensitivity_and_scenarios,
)

from NatLangSearch import build_where_clause, get_sorting_sql, parse_natural_language_query

load_dotenv()

app = Flask(__name__)
# Flask >= 2.3 ignores the JSON_SORT_KEYS config key; use the JSON provider instead.
if hasattr(app, "json"):
    app.json.sort_keys = False
else:  # very old Flask
    app.config["JSON_SORT_KEYS"] = False


def get_db_connection():
    """Connects to MySQL using either MYSQL_URL / DATABASE_URL or individual DB_* vars."""
    db_url = os.getenv("MYSQL_URL") or os.getenv("DATABASE_URL")
    if db_url:
        parsed = urlparse(db_url)
        return mysql.connector.connect(
            host=parsed.hostname or "localhost",
            port=parsed.port or 3306,
            user=parsed.username or "root",
            password=parsed.password or "",
            database=(parsed.path or "/epadata").lstrip("/"),
            autocommit=True,
        )

    return mysql.connector.connect(
        host=os.getenv("DB_HOST", "localhost"),
        port=int(os.getenv("DB_PORT", 3306)),
        user=os.getenv("DB_USER", "root"),
        password=os.getenv("DB_PASSWORD", ""),
        database=os.getenv("DB_NAME", "epadata"),
        autocommit=True,
    )


def ensure_tables_exist():
    """Ensures Uploaded_Datasets exists even on older DB instances."""
    conn = None
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS Uploaded_Datasets (
                upload_id INT AUTO_INCREMENT PRIMARY KEY,
                file_name VARCHAR(255) NOT NULL,
                file_type VARCHAR(50),
                total_records INT,
                status VARCHAR(50) DEFAULT 'Imported',
                file_data LONGTEXT,
                uploaded_at DATETIME DEFAULT CURRENT_TIMESTAMP
            )
        """)
        cursor.close()
    except Exception as exc:  # DB may be offline at import time; surface it instead of hiding it
        app.logger.warning("ensure_tables_exist could not run: %s", exc)
    finally:
        if conn and conn.is_connected():
            conn.close()


ensure_tables_exist()


# ==========================================
# SHARED JSON RESPONSE HELPERS
# ==========================================
# Every JSON endpoint returns the same envelope so the templates can rely on a
# single contract:  {"status": "success" | "error", "data": ..., ...metadata}
def json_ok(payload=None, **meta):
    body = {"status": "success"}
    if payload is not None:
        body["data"] = payload
    body.update(meta)
    return jsonify(body)


def json_err(message, code=400, **meta):
    body = {"status": "error", "message": message, "error": message}
    body.update(meta)
    return jsonify(body), code


@app.errorhandler(Exception)
def handle_unexpected_error(exc):
    """API routes always answer with the JSON envelope, never an HTML error page.

    Without this, any non-MySQL exception (e.g. a scikit-learn/pandas error inside the
    prediction pipeline) returns Flask's HTML 500 page and the front end fails with
    "Unexpected token '<'" instead of showing the real message.
    """
    if not request.path.startswith("/api/"):
        if isinstance(exc, HTTPException):
            return exc
        raise exc
    if isinstance(exc, HTTPException):
        return json_err(exc.description or exc.name, exc.code or 500)
    app.logger.exception("Unhandled error on %s", request.path)
    return json_err(f"Server error: {exc}", 500)


def records_from_df(df):
    """DataFrame -> JSON-safe list of dicts (NaN becomes null, not invalid JSON)."""
    if df is None or df.empty:
        return []
    clean = df.astype(object).where(pd.notnull(df), None)
    return clean.to_dict(orient="records")


def parse_pagination(args, default_limit=25, max_limit=500):
    """Reads page/limit query params and returns (page, limit, offset)."""
    try:
        page = max(1, int(args.get("page", 1)))
    except (TypeError, ValueError):
        page = 1
    try:
        limit = int(args.get("limit", default_limit))
    except (TypeError, ValueError):
        limit = default_limit
    limit = max(1, min(limit, max_limit))
    return page, limit, (page - 1) * limit


# ==========================================
# HTML PAGE ROUTES
# ==========================================
# Endpoint names must match the url_for() calls used in templates/.
@app.route("/")
def home():
    return render_template("Homepage.html")


@app.route("/explore")
def explorer():
    return render_template("Explorepage.html")


@app.route("/retrieve")
def retrieval():
    return render_template("retrievelpage.html")


@app.route("/analysis")
def analysis():
    return render_template("Analysis.html")


@app.route("/visualization")
def visualization():
    return render_template("Visualization.html")


@app.route("/prediction")
def prediction():
    return render_template("Prediction.html")


@app.route("/upload")
def upload():
    return render_template("Uploadpage.html")


@app.route("/download")
def download():
    return render_template("Download.html")


@app.route("/facility-detail")
def facility():
    return render_template("Facility-detail.html")


# ==========================================
# SHARED FILTER & DATA QUERY HELPER
# ==========================================
def collect_filter_params(args):
    """Normalizes filter arguments across search, analytics, TRACI, prediction, and export."""
    filters = {}

    if args.get("state"):
        filters["state"] = args.get("state").strip().upper()
    if args.get("facility_id"):
        try:
            filters["facility_id"] = int(args.get("facility_id"))
        except ValueError:
            pass
    if args.get("facility_name"):
        filters["facility_name"] = args.get("facility_name").strip()
    if args.get("unit_id"):
        filters["unit_id"] = args.get("unit_id").strip()
    if args.get("unit_type"):
        filters["unit_type"] = args.get("unit_type").strip()
    if args.get("fuel"):
        filters["fuel"] = args.get("fuel").strip()
    if args.get("program_code"):
        filters["program_code"] = args.get("program_code").strip()
    if args.get("controls"):
        filters["controls"] = args.get("controls").strip()

    # Single year or year range
    if args.get("year"):
        try:
            filters["year"] = int(args.get("year"))
        except ValueError:
            pass
    if args.get("year_from"):
        try:
            filters["year_from"] = int(args.get("year_from"))
        except ValueError:
            pass
    if args.get("year_to"):
        try:
            filters["year_to"] = int(args.get("year_to"))
        except ValueError:
            pass

    float_fields = [
        "min_co2", "max_co2", "min_so2", "max_so2",
        "min_nox", "max_nox", "min_op_time", "min_gross_load"
    ]
    for ff in float_fields:
        if args.get(ff) not in (None, ""):
            try:
                filters[ff] = float(args.get(ff))
            except ValueError:
                pass

    return filters


def build_extended_where(filters):
    """Builds parameterized WHERE clause supporting year ranges, controls, unit_type, and thresholds."""
    clauses = []
    params = []

    if filters.get("state"):
        clauses.append("f.state = %s")
        params.append(filters["state"])
    if filters.get("facility_id") is not None:
        clauses.append("f.facility_id = %s")
        params.append(filters["facility_id"])
    if filters.get("facility_name"):
        clauses.append("f.facility_name LIKE %s")
        params.append(f"%{filters['facility_name']}%")
    if filters.get("unit_id"):
        clauses.append("e.unit_id LIKE %s")
        params.append(f"%{filters['unit_id']}%")
    if filters.get("unit_type"):
        clauses.append("u.unit_type LIKE %s")
        params.append(f"%{filters['unit_type']}%")
    if filters.get("fuel"):
        clauses.append("e.primary_fuel_type LIKE %s")
        params.append(f"%{filters['fuel']}%")
    if filters.get("program_code"):
        clauses.append("e.program_code LIKE %s")
        params.append(f"%{filters['program_code']}%")
    if filters.get("controls"):
        c_like = f"%{filters['controls']}%"
        clauses.append("(u.so2_controls LIKE %s OR u.nox_controls LIKE %s OR u.pm_controls LIKE %s OR e.hg_controls LIKE %s)")
        params.extend([c_like, c_like, c_like, c_like])

    if filters.get("year") is not None:
        clauses.append("e.reporting_year = %s")
        params.append(filters["year"])
    if filters.get("year_from") is not None:
        clauses.append("e.reporting_year >= %s")
        params.append(filters["year_from"])
    if filters.get("year_to") is not None:
        clauses.append("e.reporting_year <= %s")
        params.append(filters["year_to"])

    if filters.get("min_co2") is not None:
        clauses.append("e.co2_mass_short_tons >= %s")
        params.append(filters["min_co2"])
    if filters.get("max_co2") is not None:
        clauses.append("e.co2_mass_short_tons <= %s")
        params.append(filters["max_co2"])
    if filters.get("min_so2") is not None:
        clauses.append("e.so2_mass_short_tons >= %s")
        params.append(filters["min_so2"])
    if filters.get("max_so2") is not None:
        clauses.append("e.so2_mass_short_tons <= %s")
        params.append(filters["max_so2"])
    if filters.get("min_nox") is not None:
        clauses.append("e.nox_mass_short_tons >= %s")
        params.append(filters["min_nox"])
    if filters.get("max_nox") is not None:
        clauses.append("e.nox_mass_short_tons <= %s")
        params.append(filters["max_nox"])
    if filters.get("min_op_time") is not None:
        clauses.append("e.sum_of_the_operating_time >= %s")
        params.append(filters["min_op_time"])
    if filters.get("min_gross_load") is not None:
        clauses.append("e.gross_load_mwh >= %s")
        params.append(filters["min_gross_load"])

    where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    return where_sql, params


def fetch_emissions_dataframe(filters, limit=100000):
    """Fetches joined Facilities + Units + Annual_Emissions records into a DataFrame."""
    where_sql, params = build_extended_where(filters)
    limit_sql = f"LIMIT {int(limit)}" if limit else ""

    query = f"""
        SELECT
            e.emission_id,
            f.facility_id,
            f.facility_name,
            f.state,
            f.county,
            f.latitude,
            f.longitude,
            f.source_category,
            e.unit_id,
            u.unit_type,
            u.so2_controls,
            u.nox_controls,
            u.pm_controls,
            e.hg_controls,
            e.program_code,
            e.reporting_year,
            e.operating_time_count,
            e.sum_of_the_operating_time,
            e.gross_load_mwh,
            e.steam_load_1000_lb,
            e.heat_input_mmbtu,
            e.primary_fuel_type,
            e.secondary_fuel_type,
            e.co2_mass_short_tons,
            e.co2_rate_short_tons_mmbtu,
            e.so2_mass_short_tons,
            e.so2_rate_lbs_mmbtu,
            e.nox_mass_short_tons,
            e.nox_rate_lbs_mmbtu,
            m.dataset_name,
            m.data_source
        FROM Annual_Emissions e
        JOIN Facilities f ON e.facility_id = f.facility_id
        LEFT JOIN Units u ON e.facility_id = u.facility_id AND e.unit_id = u.unit_id
        LEFT JOIN Dataset_Metadata m ON e.metadata_id = m.metadata_id
        {where_sql}
        ORDER BY e.reporting_year DESC, e.co2_mass_short_tons DESC
        {limit_sql}
    """
    conn = get_db_connection()
    try:
        cursor = conn.cursor(dictionary=True)
        cursor.execute(query, params)
        rows = cursor.fetchall()
        cursor.close()
        return pd.DataFrame(rows)
    finally:
        if conn and conn.is_connected():
            conn.close()


# ==========================================
# METADATA / OPTIONS ENDPOINT
# ==========================================
@app.route("/api/meta/options", methods=["GET"])
def meta_options():
    """Returns distinct states, years, fuel types, unit types, and dataset sources in the DB."""
    conn = None
    try:
        conn = get_db_connection()
        cursor = conn.cursor(dictionary=True)

        cursor.execute("SELECT DISTINCT state FROM Facilities WHERE state IS NOT NULL AND state != '' ORDER BY state")
        states = [r["state"] for r in cursor.fetchall()]

        cursor.execute("SELECT DISTINCT reporting_year FROM Annual_Emissions WHERE reporting_year IS NOT NULL ORDER BY reporting_year DESC")
        years = [int(r["reporting_year"]) for r in cursor.fetchall()]

        cursor.execute("SELECT DISTINCT primary_fuel_type FROM Annual_Emissions WHERE primary_fuel_type IS NOT NULL AND primary_fuel_type != '' ORDER BY primary_fuel_type")
        fuels = [r["primary_fuel_type"] for r in cursor.fetchall()]

        cursor.execute("SELECT DISTINCT unit_type FROM Units WHERE unit_type IS NOT NULL AND unit_type != '' ORDER BY unit_type")
        unit_types = [r["unit_type"] for r in cursor.fetchall()]

        cursor.execute("SELECT COUNT(*) AS cnt FROM Annual_Emissions")
        total_records = int(cursor.fetchone()["cnt"])

        cursor.close()
        return json_ok({
            "states": states,
            "years": years,
            "fuels": fuels,
            "unit_types": unit_types,
            "total_records": total_records
        })
    except Error as e:
        return json_err(f"Database error: {str(e)}", 500)
    finally:
        if conn and conn.is_connected():
            conn.close()


# ==========================================
# 1. NATURAL LANGUAGE & STRUCTURED SEARCH
# ==========================================
@app.route("/api/search/natural", methods=["GET"])
def natural_search():
    # Templates send "text"; the documented parameter is "q". Accept both.
    query_text = (request.args.get("q") or request.args.get("text") or "").strip()
    if not query_text:
        return json_err("Please provide a search query parameter 'q' (or 'text').", 400)

    parsed_filters = parse_natural_language_query(query_text)
    where_sql, params = build_where_clause(parsed_filters)
    order_sql, sort_meta = get_sorting_sql(request)
    page, limit, offset = parse_pagination(request.args, default_limit=20)

    conn = None
    try:
        conn = get_db_connection()
        cursor = conn.cursor(dictionary=True)

        count_sql = f"""
            SELECT COUNT(*) AS total
            FROM Annual_Emissions e
            JOIN Facilities f ON e.facility_id = f.facility_id
            {where_sql}
        """
        cursor.execute(count_sql, params)
        total_records = int(cursor.fetchone()["total"] or 0)

        sql = f"""
            SELECT
                f.facility_id, f.facility_name, f.state, f.county,
                e.unit_id, e.reporting_year, e.primary_fuel_type,
                e.co2_mass_short_tons, e.so2_mass_short_tons,
                e.nox_mass_short_tons, e.gross_load_mwh, e.heat_input_mmbtu,
                e.sum_of_the_operating_time
            FROM Annual_Emissions e
            JOIN Facilities f ON e.facility_id = f.facility_id
            {where_sql}
            {order_sql}
            LIMIT {limit} OFFSET {offset}
        """
        cursor.execute(sql, params)
        results = cursor.fetchall()
        cursor.close()

        return json_ok(
            results,
            query=query_text,
            interpreted_filters=parsed_filters,
            sorting=sort_meta,
            total_records=total_records,
            total=total_records,
            page=page,
            limit=limit,
            total_pages=max(1, math.ceil(total_records / limit)),
        )
    except Error as e:
        return json_err(f"Database error: {str(e)}", 500)
    finally:
        if conn and conn.is_connected():
            conn.close()


@app.route("/api/search/advanced", methods=["GET"])
def advanced_search():
    filters = collect_filter_params(request.args)

    # Templates send "search" (free text) and "facility"; map both to facility_name.
    if not filters.get("facility_name"):
        alias = (request.args.get("search") or request.args.get("facility") or "").strip()
        if alias:
            filters["facility_name"] = alias

    pollutant_filter = (request.args.get("pollutant") or "").strip().lower()
    method_filter = (request.args.get("method") or "").strip()
    page, limit, offset = parse_pagination(request.args, default_limit=20)

    where_sql, params = build_extended_where(filters)
    extra_clauses = []
    if where_sql:
        extra_clauses.append(where_sql[len("WHERE "):])

    if pollutant_filter == "co2":
        extra_clauses.append("e.co2_mass_short_tons IS NOT NULL AND e.co2_mass_short_tons > 0")
    elif pollutant_filter == "so2":
        extra_clauses.append("e.so2_mass_short_tons IS NOT NULL AND e.so2_mass_short_tons > 0")
    elif pollutant_filter == "nox":
        extra_clauses.append("e.nox_mass_short_tons IS NOT NULL AND e.nox_mass_short_tons > 0")

    if method_filter:
        extra_clauses.append("(m.data_source LIKE %s OR m.dataset_name LIKE %s)")
        params.extend([f"%{method_filter}%", f"%{method_filter}%"])

    final_where = ("WHERE " + " AND ".join(extra_clauses)) if extra_clauses else ""
    order_sql, sort_meta = get_sorting_sql(request)

    joins = """
        FROM Annual_Emissions e
        JOIN Facilities f ON e.facility_id = f.facility_id
        LEFT JOIN Units u ON e.facility_id = u.facility_id AND e.unit_id = u.unit_id
        LEFT JOIN Dataset_Metadata m ON e.metadata_id = m.metadata_id
    """

    conn = None
    try:
        conn = get_db_connection()
        cursor = conn.cursor(dictionary=True)

        cursor.execute(f"SELECT COUNT(*) AS total {joins} {final_where}", params)
        total_records = int(cursor.fetchone()["total"] or 0)

        sql = f"""
            SELECT
                f.facility_id, f.facility_name, f.state, f.county,
                e.unit_id, u.unit_type, e.reporting_year, e.primary_fuel_type,
                e.co2_mass_short_tons, e.so2_mass_short_tons,
                e.nox_mass_short_tons, e.gross_load_mwh, e.heat_input_mmbtu,
                e.sum_of_the_operating_time, m.data_source
            {joins}
            {final_where}
            {order_sql}
            LIMIT {limit} OFFSET {offset}
        """
        cursor.execute(sql, params)
        results = cursor.fetchall()
        cursor.close()

        return json_ok(
            results,
            filters_applied=filters,
            sorting=sort_meta,
            total_records=total_records,
            total=total_records,
            page=page,
            limit=limit,
            total_pages=max(1, math.ceil(total_records / limit)),
        )
    except Error as e:
        return json_err(f"Database error: {str(e)}", 500)
    finally:
        if conn and conn.is_connected():
            conn.close()


# ==========================================
# 2. FACILITY & UNIT DETAIL VIEW
# ==========================================
@app.route("/api/facility-detail", methods=["GET"])
def facility_detail():
    facility_id = request.args.get("facility_id")
    unit_id = request.args.get("unit_id")
    year = (request.args.get("year") or "").strip()

    if not facility_id:
        return json_err("facility_id is required.", 400)

    conn = None
    try:
        conn = get_db_connection()
        cursor = conn.cursor(dictionary=True)

        cursor.execute("SELECT * FROM Facilities WHERE facility_id = %s", (facility_id,))
        facility = cursor.fetchone()
        if not facility:
            return json_err("Facility not found.", 404)

        if unit_id:
            cursor.execute(
                "SELECT * FROM Units WHERE facility_id = %s AND unit_id = %s",
                (facility_id, unit_id),
            )
        else:
            cursor.execute("SELECT * FROM Units WHERE facility_id = %s", (facility_id,))
        units = cursor.fetchall()

        # The detail page renders a single flat record (facility + unit + annual row).
        where = ["e.facility_id = %s"]
        params = [facility_id]
        if unit_id:
            where.append("e.unit_id = %s")
            params.append(unit_id)
        if year:
            where.append("e.reporting_year = %s")
            params.append(year)

        cursor.execute(
            f"""
            SELECT
                f.facility_id, f.facility_name, f.state, f.county,
                f.latitude, f.longitude, f.source_category,
                e.emission_id, e.unit_id, e.reporting_year,
                e.operating_time_count, e.sum_of_the_operating_time,
                e.gross_load_mwh, e.steam_load_1000_lb, e.heat_input_mmbtu,
                e.co2_mass_short_tons, e.so2_mass_short_tons, e.nox_mass_short_tons,
                e.co2_rate_short_tons_mmbtu, e.so2_rate_lbs_mmbtu, e.nox_rate_lbs_mmbtu,
                e.primary_fuel_type, e.secondary_fuel_type, e.hg_controls, e.program_code,
                u.unit_type, u.so2_controls, u.nox_controls, u.pm_controls,
                m.dataset_name, m.data_source
            FROM Annual_Emissions e
            JOIN Facilities f ON e.facility_id = f.facility_id
            LEFT JOIN Units u ON e.facility_id = u.facility_id AND e.unit_id = u.unit_id
            LEFT JOIN Dataset_Metadata m ON e.metadata_id = m.metadata_id
            WHERE {' AND '.join(where)}
            ORDER BY e.reporting_year DESC, e.unit_id ASC
            LIMIT 1
            """,
            params,
        )
        record = cursor.fetchone()

        # Historical rows for this facility/unit, enriched with derived indicators.
        cursor.execute(
            """
            SELECT e.*, m.dataset_name, m.data_source, m.processed_date
            FROM Annual_Emissions e
            LEFT JOIN Dataset_Metadata m ON e.metadata_id = m.metadata_id
            WHERE e.facility_id = %s
            ORDER BY e.reporting_year DESC, e.unit_id ASC
            """,
            (facility_id,),
        )
        emissions = cursor.fetchall()
        cursor.close()

        if not record:
            return json_err("No emissions record found for that facility/unit/year.", 404)

        if emissions:
            df = pd.DataFrame(emissions)
            df = calculate_derived_indicators(df)
            emissions = records_from_df(df)

        return json_ok(record, facility=facility, units=units, historical_emissions=emissions)
    except Error as e:
        return json_err(f"Database error: {str(e)}", 500)
    finally:
        if conn and conn.is_connected():
            conn.close()


# ==========================================
# 3. ANALYTICAL DATASET BUILDER & STATS
# ==========================================
@app.route("/api/analytics/dataset", methods=["GET"])
def build_analytical_dataset():
    filters = collect_filter_params(request.args)
    variable = (request.args.get("variable") or "co2_mass_short_tons").strip()
    group_by = (request.args.get("group_by") or "state").strip()

    try:
        df = fetch_emissions_dataframe(filters, limit=100000)
        if df.empty:
            return json_ok([], message="No records match filters.", records=0)

        df = calculate_derived_indicators(df)
        missing_summary = get_missing_value_summary(df)
        desc_stats = compute_descriptive_stats(df, variable)
        grouped_stats = compute_grouped_stats(df, group_by, variable)

        clean_records = records_from_df(df)
        return json_ok(
            clean_records[:int(request.args.get('record_limit', 10000))],
            records=len(clean_records),
            filters_applied=filters,
            selected_variable=variable,
            descriptive_stats=desc_stats,
            grouped_stats=grouped_stats,
            missing_value_summary=missing_summary,
        )
    except Error as e:
        return json_err(f"Database error: {str(e)}", 500)


# ==========================================
# 4. TRACI ENVIRONMENTAL IMPACT ASSESSMENT
# ==========================================
@app.route("/api/traci/calculate", methods=["GET"])
def calculate_traci_api():
    filters = collect_filter_params(request.args)
    group_by = (request.args.get("group_by") or "").strip()

    conn = None
    try:
        df = fetch_emissions_dataframe(filters, limit=100000)
        if df.empty:
            return json_ok({
                "records_aggregated": 0,
                "categories": [],
                "factors_used": [],
                "grouped_impacts": [],
                "disclaimer": (
                    "TRACI results represent potential environmental or health impacts for comparative evaluation; "
                    "they do not measure actual illness, local exposure, or proven environmental damage."
                )
            })

        conn = get_db_connection()
        cursor = conn.cursor(dictionary=True)
        cursor.execute("SELECT * FROM TRACI_Factors")
        db_factors = cursor.fetchall()
        cursor.close()

        summary = compute_traci_impacts(df, db_factors=db_factors)

        # Optional multi-level comparative breakdown (state, fuel, unit_type, reporting_year, facility_name)
        grouped_impacts = []
        allowed_groups = {"state", "primary_fuel_type", "unit_type", "reporting_year", "facility_name"}
        if group_by in allowed_groups and group_by in df.columns:
            for grp_val, grp_df in df.groupby(group_by):
                if pd.isna(grp_val) or str(grp_val).strip() == "":
                    continue
                grp_res = compute_traci_impacts(grp_df, db_factors=db_factors)
                cat_map = {c["category"]: c["total_impact"] for c in grp_res["categories"]}
                grouped_impacts.append({
                    "group": str(grp_val),
                    "records": int(len(grp_df)),
                    "gross_load_mwh": grp_res["total_gross_load_mwh"],
                    "global_warming_kg_co2_eq": cat_map.get("Global Warming", 0.0),
                    "acidification_kg_so2_eq": cat_map.get("Acidification", 0.0),
                    "smog_kg_o3_eq": cat_map.get("Smog Formation", 0.0),
                    "particulate_kg_pm25_eq": cat_map.get("Human Health Particulate", 0.0),
                })
            grouped_impacts.sort(key=lambda x: x["global_warming_kg_co2_eq"], reverse=True)

        summary["grouped_impacts"] = grouped_impacts[:50]
        return json_ok(summary)
    except Error as e:
        return json_err(f"Database error: {str(e)}", 500)
    finally:
        if conn and conn.is_connected():
            conn.close()


ANALYSIS_ROW_LIMIT = 100000
ANALYSIS_GROUP_OPTIONS = {
    "state": "state",
    "fuel": "primary_fuel_type",
    "primary_fuel_type": "primary_fuel_type",
    "unit_type": "unit_type",
    "year": "reporting_year",
    "reporting_year": "reporting_year",
    "facility": "facility_label",
    "facility_name": "facility_label",
}


def load_traci_factors():
    """TRACI factors stored in the database, or None so the verified built-in set is used (and reported)."""
    conn = None
    try:
        conn = get_db_connection()
        cursor = conn.cursor(dictionary=True)
        cursor.execute("SELECT * FROM TRACI_Factors")
        rows = cursor.fetchall()
        cursor.close()
        # An empty TRACI_Factors table must fall back to the built-in factors; returning []
        # would leave every impact category empty and the page would show nothing.
        return rows or None
    except Error:
        return None
    finally:
        if conn and conn.is_connected():
            conn.close()


@app.route("/api/analysis", methods=["GET"])
def analysis_summary():
    """Analytical dataset + TRACI impacts + descriptive/grouped statistics for templates/Analysis.html.

    Every filter is optional: with no filters the whole database is analysed. All filters are plain
    URL parameters, so any analysis can be reproduced from its URL.
    """
    filters = collect_filter_params(request.args)
    group_key = ANALYSIS_GROUP_OPTIONS.get((request.args.get("group_by") or "state").strip().lower(), "state")

    try:
        df = fetch_emissions_dataframe(filters, limit=ANALYSIS_ROW_LIMIT)
        if df.empty:
            return json_err("No emissions records match the selected filters.", 404)

        row_limit_reached = len(df) >= ANALYSIS_ROW_LIMIT
        df = add_group_labels(calculate_derived_indicators(df))

        db_factors = load_traci_factors()
        summary = compute_traci_impacts(df, db_factors=db_factors)
        impacts_by_group = compute_traci_by_group(df, group_key, db_factors=db_factors)
        by_category = {c["category"]: c for c in summary["categories"]}
        gwp = by_category.get("Global Warming", {})
        acid = by_category.get("Acidification", {})
        smog = by_category.get("Smog Formation", {})

        selection = summarize_selection(df)
        dataset_names = (
            sorted({str(x) for x in df["dataset_name"].dropna().unique()})
            if "dataset_name" in df.columns else []
        )

        return json_ok({
            # TRACI results (legacy flat fields kept for older templates)
            "gwp_total": gwp.get("total_impact"),
            "ap_total": acid.get("total_impact"),
            "sp_total": smog.get("total_impact"),
            "gwp_per_mwh": gwp.get("impact_intensity_per_mwh"),
            "ap_per_mwh": acid.get("impact_intensity_per_mwh"),
            "sp_per_mwh": smog.get("impact_intensity_per_mwh"),
            "traci_version": summary["traci_version"],
            "factor_source": summary["factor_source"],
            "conversion_factor_kg_per_short_ton": summary["conversion_factor_kg_per_short_ton"],
            "total_gross_load_mwh": summary["total_gross_load_mwh"],
            "pollutant_masses_short_tons": summary["pollutant_masses_short_tons"],
            "pollutant_masses_kg": summary["pollutant_masses_kg"],
            "factors_used": summary["factors_used"],
            "categories": summary["categories"],
            "disclaimer": summary["disclaimer"],
            "records_aggregated": summary["records_aggregated"],
            # Analytical dataset (Section 4.1)
            "selection": selection,
            "unique_facilities": selection["facilities"],
            "unique_units": selection["units"],
            "missing_value_summary": get_missing_value_summary(df),
            # Statistics (Section 4.2)
            "descriptive_stats": compute_all_descriptive_stats(df),
            "group_by": group_key,
            "grouped_stats": compute_all_grouped_stats(df, group_key),
            "grouped_impacts": impacts_by_group,
            # Reproducibility (Section 7)
            "filters_applied": filters,
            "dataset_identifier": dataset_names,
            "analysis_date_utc": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            "pipeline_version": PIPELINE_VERSION,
            "row_limit_reached": row_limit_reached,
        })
    except Error as e:
        return json_err(f"Database error: {str(e)}", 500)


def _analysis_dataframe():
    """Filtered dataframe with derived indicators and group labels, or (None, error_response)."""
    filters = collect_filter_params(request.args)
    df = fetch_emissions_dataframe(filters, limit=ANALYSIS_ROW_LIMIT)
    if df.empty:
        return None, filters, json_err("No emissions records match the selected filters.", 404)
    return add_group_labels(calculate_derived_indicators(df)), filters, None


def _analysis_meta(filters, df):
    dataset_names = (
        sorted({str(x) for x in df["dataset_name"].dropna().unique()})
        if "dataset_name" in df.columns else []
    )
    return {
        "filters_applied": filters,
        "dataset_identifier": dataset_names,
        "analysis_date_utc": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "pipeline_version": PIPELINE_VERSION,
        "row_limit_reached": len(df) >= ANALYSIS_ROW_LIMIT,
    }


@app.route("/api/analysis/groups", methods=["GET"])
def analysis_groups():
    """Groups (with record counts) available for a comparison dimension under the current filters."""
    dimension = (request.args.get("dimension") or "state").strip().lower()
    if dimension not in GROUP_DIMENSIONS:
        return json_err(f"Unknown dimension '{dimension}'.", 400)
    try:
        df, filters, err = _analysis_dataframe()
        if err:
            return err
        return json_ok(list_groups(df, dimension), dimension=dimension)
    except Error as e:
        return json_err(f"Database error: {str(e)}", 500)


@app.route("/api/analysis/compare", methods=["GET"])
def analysis_compare():
    """Compares two groups (facilities, units, states, fuels, unit types, years, or with/without a control)."""
    dimension = (request.args.get("dimension") or "").strip().lower()
    group_a = (request.args.get("group_a") or "").strip()
    group_b = (request.args.get("group_b") or "").strip()
    if dimension not in GROUP_DIMENSIONS:
        return json_err("Choose what to compare (dimension).", 400)
    if not group_a or not group_b:
        return json_err("Choose two groups to compare.", 400)
    if group_a == group_b:
        return json_err("Group A and Group B must be different.", 400)

    try:
        df, filters, err = _analysis_dataframe()
        if err:
            return err
        result = compare_groups(df, dimension, group_a, group_b, db_factors=load_traci_factors())
        if result is None:
            return json_err("That comparison is not available for the selected data.", 400)
        if "empty_groups" in result:
            return json_err("No records for: " + ", ".join(result["empty_groups"]) + " under the current filters.", 404)
        result.update(_analysis_meta(filters, df))
        return json_ok(result)
    except Error as e:
        return json_err(f"Database error: {str(e)}", 500)


@app.route("/api/analysis/rank", methods=["GET"])
def analysis_rank():
    """Highest- and lowest-ranked groups for a metric (facilities, units, states, fuels, ...)."""
    dimension = (request.args.get("dimension") or "facility").strip().lower()
    metric = (request.args.get("metric") or "co2_mass_short_tons").strip()
    if dimension not in GROUP_DIMENSIONS:
        return json_err(f"Unknown dimension '{dimension}'.", 400)
    if metric not in RANK_METRICS:
        return json_err(f"Unknown metric '{metric}'.", 400)
    try:
        top_n = int(request.args.get("top_n", 10))
    except ValueError:
        top_n = 10

    try:
        df, filters, err = _analysis_dataframe()
        if err:
            return err
        result = compute_rankings(df, dimension, metric, top_n=top_n)
        if result is None:
            return json_err("That ranking is not available for the selected data.", 400)
        result.update(_analysis_meta(filters, df))
        return json_ok(result)
    except Error as e:
        return json_err(f"Database error: {str(e)}", 500)


# ==========================================
# 5. VISUALIZATION DATA AGGREGATIONS
# ==========================================
# ------------------------------------------------------------------
# Dashboard filters (shared by the dashboard, impact charts and exports)
# Same names the Visualization page puts in its URL, so a view is reproducible.
#   states=KY,OH  years=2022,2023  fuel=Coal  unit_type=...  so2_control=...
#   nox_control=...  min_gross_load=...  min_op_time=...
# ------------------------------------------------------------------
def _csv_list(raw):
    return [x.strip() for x in str(raw or "").split(",") if x.strip()]


def parse_dashboard_filters(args):
    f = {}
    states = [s.upper() for s in _csv_list(args.get("states"))]
    if states:
        f["states"] = states
    years = []
    for y in _csv_list(args.get("years")):
        try:
            years.append(int(y))
        except ValueError:
            pass
    if years:
        f["years"] = years
    for key in ("fuel", "unit_type", "so2_control", "nox_control"):
        val = (args.get(key) or "").strip()
        if val:
            f[key] = val
    for key in ("min_gross_load", "min_op_time"):
        raw = args.get(key)
        if raw not in (None, ""):
            try:
                f[key] = float(raw)
            except ValueError:
                pass
    return f


def apply_dashboard_filters(df, f):
    """Pandas twin of the page's client-side filter. Missing values never satisfy a threshold."""
    if df is None or df.empty or not f:
        return df
    mask = pd.Series(True, index=df.index)
    if f.get("states") and "state" in df.columns:
        mask &= df["state"].astype(str).str.upper().isin(f["states"])
    if f.get("years") and "reporting_year" in df.columns:
        mask &= pd.to_numeric(df["reporting_year"], errors="coerce").isin(f["years"])
    exact = {
        "fuel": "primary_fuel_type", "unit_type": "unit_type",
        "so2_control": "so2_controls", "nox_control": "nox_controls",
    }
    for key, col in exact.items():
        if f.get(key) and col in df.columns:
            mask &= df[col].astype(str).str.strip().str.lower() == f[key].strip().lower()
    for key, col in (("min_gross_load", "gross_load_mwh"), ("min_op_time", "sum_of_the_operating_time")):
        if f.get(key) is not None and col in df.columns:
            mask &= pd.to_numeric(df[col], errors="coerce") >= f[key]
    return df[mask]


IMPACT_GROUPS = {
    "state": "state",
    "fuel": "primary_fuel_type",
    "unit_type": "unit_type",
    "year": "reporting_year",
    "facility": "facility_name",
}


@app.route("/api/visualization/impact", methods=["GET"])
def visualization_impact():
    """TRACI potential-impact results for the dashboard's current slice, grouped by one dimension."""
    group_key = (request.args.get("group_by") or "state").strip()
    if group_key not in IMPACT_GROUPS:
        return json_err(f"group_by must be one of: {', '.join(IMPACT_GROUPS)}", 400)
    filters = collect_filter_params(request.args)
    dash = parse_dashboard_filters(request.args)
    try:
        df = fetch_emissions_dataframe(filters, limit=100000)
        df = apply_dashboard_filters(df, dash)
        if df.empty:
            return json_err("No records match the current filters.", 404)

        db_factors = load_traci_factors()
        summary = compute_traci_impacts(df, db_factors=db_factors)
        grouped = compute_traci_by_group(df, IMPACT_GROUPS[group_key], db_factors=db_factors, limit=1000)
        if group_key == "year":
            grouped["rows"].sort(key=lambda r: float(r["group"]) if str(r["group"]).replace(".", "", 1).isdigit() else 0)
        return json_ok({
            "group_by": group_key,
            "records": int(len(df)),
            "filters_applied": {**filters, **dash},
            "traci_version": summary["traci_version"],
            "factor_source": summary["factor_source"],
            "conversion_factor_kg_per_short_ton": summary["conversion_factor_kg_per_short_ton"],
            "categories": summary["categories"],
            "factors_used": summary["factors_used"],
            "grouped": grouped,
            "disclaimer": summary["disclaimer"],
            "software_version": PIPELINE_VERSION,
        })
    except Error as e:
        return json_err(f"Database error: {str(e)}", 500)


@app.route("/api/visualizations", methods=["GET"])
@app.route("/api/visualization/data", methods=["GET"])
def get_visualization_data():
    filters = collect_filter_params(request.args)

    try:
        df = fetch_emissions_dataframe(filters, limit=100000)
        if df.empty:
            return json_ok([], message="No records found for visualization.", records=0)

        df = calculate_derived_indicators(df)
        df = apply_dashboard_filters(df, parse_dashboard_filters(request.args))
        if df.empty:
            return json_ok([], message="No records found for visualization.", records=0)

        # 1. Yearly Trend
        trend_df = (
            df.groupby("reporting_year", as_index=False)
            .agg(
                total_co2=("co2_mass_short_tons", "sum"),
                total_so2=("so2_mass_short_tons", "sum"),
                total_nox=("nox_mass_short_tons", "sum"),
                total_load=("gross_load_mwh", "sum"),
                unit_count=("unit_id", "count"),
            )
            .sort_values("reporting_year")
        )

        # 2. State Summary
        state_df = (
            df.groupby("state", as_index=False)
            .agg(
                total_co2=("co2_mass_short_tons", "sum"),
                total_so2=("so2_mass_short_tons", "sum"),
                total_nox=("nox_mass_short_tons", "sum"),
                total_load=("gross_load_mwh", "sum"),
                facility_count=("facility_id", "nunique"),
            )
            .sort_values("total_co2", ascending=False)
        )

        # 3. Fuel Type Summary
        fuel_df = (
            df.fillna({"primary_fuel_type": "Unknown"})
            .groupby("primary_fuel_type", as_index=False)
            .agg(
                total_co2=("co2_mass_short_tons", "sum"),
                total_so2=("so2_mass_short_tons", "sum"),
                total_nox=("nox_mass_short_tons", "sum"),
                total_load=("gross_load_mwh", "sum"),
                unit_count=("unit_id", "count"),
            )
            .sort_values("total_co2", ascending=False)
        )

        # 4. Top 15 Facilities
        top_fac_df = (
            df.groupby(["facility_id", "facility_name", "state"], as_index=False)
            .agg(
                total_co2=("co2_mass_short_tons", "sum"),
                total_so2=("so2_mass_short_tons", "sum"),
                total_nox=("nox_mass_short_tons", "sum"),
                total_load=("gross_load_mwh", "sum"),
            )
            .sort_values("total_co2", ascending=False)
            .head(15)
        )

        # 5. Raw rows for scatter, box plots, correlation matrix, geo map, and group hypothesis testing
        raw_cols = [
            "facility_id", "facility_name", "state", "latitude", "longitude",
            "unit_id", "unit_type", "so2_controls", "nox_controls",
            "reporting_year", "primary_fuel_type",
            "gross_load_mwh", "heat_input_mmbtu", "sum_of_the_operating_time",
            "co2_mass_short_tons", "so2_mass_short_tons", "nox_mass_short_tons",
            "co2_intensity", "so2_intensity", "nox_intensity", "heat_rate",
            "operating_utilization_pct",
        ]
        avail_cols = [c for c in raw_cols if c in df.columns]
        # The dashboard filters/aggregates client-side, so it needs the flat rows.
        raw_records = records_from_df(df[avail_cols])

        return json_ok(
            raw_records,
            records=int(len(df)),
            yearly_trend=records_from_df(trend_df),
            by_state=records_from_df(state_df),
            by_fuel=records_from_df(fuel_df),
            top_facilities=records_from_df(top_fac_df),
            raw_sample=raw_records[:5000],
            dataset_identifier=(
                sorted({str(x) for x in df["dataset_name"].dropna().unique()})
                if "dataset_name" in df.columns else []
            ) or ["unknown"],
            software_version=PIPELINE_VERSION,
            derived_formulas=DERIVED_FORMULAS,
        )
    except Error as e:
        return json_err(f"Database error: {str(e)}", 500)


# ==========================================
# 6. MACHINE LEARNING PREDICTION & SENSITIVITY
# ==========================================
ALLOWED_PREDICTION_TARGETS = {
    "co2_mass_short_tons",
    "so2_mass_short_tons",
    "nox_mass_short_tons",
    "gross_load_mwh",
    "heat_input_mmbtu",
    "sum_of_the_operating_time",
}


def _resolve_prediction_target(raw_target):
    val = (raw_target or "co2_mass_short_tons").strip()
    return val if val in ALLOWED_PREDICTION_TARGETS else "co2_mass_short_tons"


@app.route("/api/predict", methods=["GET", "POST"])
def predict_emissions():
    payload = request.get_json(silent=True) or {}
    merged = {**request.args.to_dict(), **{k: v for k, v in payload.items() if v is not None}}
    filters = collect_filter_params(merged)

    target = _resolve_prediction_target(merged.get("target"))
    test_year = merged.get("test_year")
    forecast_year = merged.get("forecast_year")

    try:
        df = fetch_emissions_dataframe(filters, limit=100000)
        if df.empty:
            return json_err("No records found matching the selected filters.", 404)

        results = run_co2_prediction_pipeline(
            df,
            target_col=target,
            test_year=test_year,
            forecast_year=forecast_year,
        )
        return json_ok(results)
    except ValueError as ve:
        return json_err(str(ve), 400)
    except Error as e:
        return json_err(f"Database error: {str(e)}", 500)


@app.route("/api/predict/sensitivity", methods=["POST"])
def predict_sensitivity():
    payload = request.get_json(silent=True) or {}
    filters = collect_filter_params(payload.get("filters", {}))
    target = _resolve_prediction_target(payload.get("target"))

    try:
        df = fetch_emissions_dataframe(filters, limit=100000)
        if df.empty:
            return json_err("No records found to build sensitivity model.", 404)

        result = run_sensitivity_and_scenarios(
            df=df,
            target_col=target,
            model_choice=payload.get("model_choice", "best"),
            baseline_inputs=payload.get("baseline_inputs"),
            sweep_variable=payload.get("sweep_variable", "gross_load_mwh"),
            min_multiplier=float(payload.get("min_multiplier", 0.6)),
            max_multiplier=float(payload.get("max_multiplier", 1.4)),
            steps=int(payload.get("steps", 17)),
            custom_fuel=payload.get("custom_fuel"),
        )
        return json_ok(result)
    except ValueError as ve:
        return json_err(str(ve), 400)
    except Error as e:
        return json_err(f"Database error: {str(e)}", 500)


# ==========================================
# 7. USER UPLOAD VALIDATION & IMPORT
# ==========================================
REQUIRED_UPLOAD_COLS = {"facility_id", "unit_id", "reporting_year"}
NUMERIC_UPLOAD_COLS = {
    "facility_id", "reporting_year", "operating_time_count",
    "sum_of_the_operating_time", "gross_load_mwh", "steam_load_1000_lb",
    "so2_mass_short_tons", "so2_rate_lbs_mmbtu", "co2_mass_short_tons",
    "co2_rate_short_tons_mmbtu", "nox_mass_short_tons", "nox_rate_lbs_mmbtu",
    "heat_input_mmbtu", "latitude", "longitude"
}

COLUMN_ALIASES = {
    "facility id": "facility_id",
    "unit id": "unit_id",
    "year": "reporting_year",
    "reporting year": "reporting_year",
    "facility name": "facility_name",
    "state": "state",
    "county": "county",
    "primary fuel type": "primary_fuel_type",
    "secondary fuel type": "secondary_fuel_type",
    "gross load (mwh)": "gross_load_mwh",
    "gross load": "gross_load_mwh",
    "steam load (1000 lb)": "steam_load_1000_lb",
    "so2 mass (short tons)": "so2_mass_short_tons",
    "so2 mass": "so2_mass_short_tons",
    "so2 emissions": "so2_mass_short_tons",
    "co2 mass (short tons)": "co2_mass_short_tons",
    "co2 mass": "co2_mass_short_tons",
    "co2 emissions": "co2_mass_short_tons",
    "nox mass (short tons)": "nox_mass_short_tons",
    "nox mass": "nox_mass_short_tons",
    "nox emissions": "nox_mass_short_tons",
    "heat input (mmbtu)": "heat_input_mmbtu",
    "heat input": "heat_input_mmbtu",
    "operating time": "sum_of_the_operating_time",
    "sum of the operating time": "sum_of_the_operating_time",
    "unit type": "unit_type",
    "so2 controls": "so2_controls",
    "nox controls": "nox_controls",
    "pm controls": "pm_controls",
    "hg controls": "hg_controls",
    "program code": "program_code",
}


def parse_uploaded_file(file_storage):
    filename = file_storage.filename or "upload.csv"
    ext = os.path.splitext(filename)[1].lower()
    raw_bytes = file_storage.read()

    if ext == ".csv":
        df = pd.read_csv(io.BytesIO(raw_bytes))
    elif ext in (".xlsx", ".xls"):
        df = pd.read_excel(io.BytesIO(raw_bytes))
    elif ext == ".json":
        df = pd.read_json(io.BytesIO(raw_bytes))
    else:
        raise ValueError(f"Unsupported file format '{ext}'. Allowed formats: CSV, XLSX, JSON.")

    # Normalize column headers
    renamed = {}
    for col in df.columns:
        clean_c = str(col).strip().lower()
        renamed[col] = COLUMN_ALIASES.get(clean_c, clean_c.replace(" ", "_"))
    df = df.rename(columns=renamed)
    return df, filename, ext


def validate_upload_df(df):
    missing_cols = sorted(list(REQUIRED_UPLOAD_COLS - set(df.columns)))
    if missing_cols:
        return [], [{"row": 0, "reason": f"Missing required columns: {', '.join(missing_cols)}"}]

    valid_rows = []
    rejected_rows = []

    for idx, row in df.iterrows():
        row_num = int(idx) + 2  # 1-indexed + header row
        reasons = []

        fac_id = pd.to_numeric(row.get("facility_id"), errors="coerce")
        rep_yr = pd.to_numeric(row.get("reporting_year"), errors="coerce")
        unit_id = str(row.get("unit_id", "")).strip()

        if pd.isna(fac_id) or int(fac_id) <= 0:
            reasons.append("Invalid or missing facility_id")
        if not unit_id or unit_id.lower() == "nan":
            reasons.append("Missing unit_id")
        if pd.isna(rep_yr) or int(rep_yr) < 1990 or int(rep_yr) > 2100:
            reasons.append("Invalid reporting_year (must be 1990-2100)")

        clean_rec = {}
        for col in df.columns:
            val = row.get(col)
            if pd.isna(val):
                clean_rec[col] = None
            elif col in NUMERIC_UPLOAD_COLS:
                num_v = pd.to_numeric(val, errors="coerce")
                if pd.isna(num_v):
                    reasons.append(f"Non-numeric value in '{col}': {val}")
                elif col in ("co2_mass_short_tons", "so2_mass_short_tons", "nox_mass_short_tons", "gross_load_mwh", "heat_input_mmbtu") and float(num_v) < 0:
                    reasons.append(f"Negative value not allowed in '{col}': {val}")
                else:
                    clean_rec[col] = int(num_v) if col in ("facility_id", "reporting_year", "operating_time_count") else float(num_v)
            else:
                clean_rec[col] = str(val).strip()

        if reasons:
            rejected_rows.append({
                "row": row_num,
                "facility_id": None if pd.isna(fac_id) else int(fac_id),
                "unit_id": unit_id,
                "reason": "; ".join(reasons)
            })
        else:
            valid_rows.append(clean_rec)

    return valid_rows, rejected_rows


@app.route("/api/upload/validate", methods=["POST"])
def upload_validate():
    if "file" not in request.files:
        return json_err("No file attached under field 'file'.", 400)

    try:
        df, filename, ext = parse_uploaded_file(request.files["file"])
        missing_cols = sorted(list(REQUIRED_UPLOAD_COLS - set(df.columns)))
        missing_values = int(df.isnull().sum().sum())
        duplicate_rows = int(df.duplicated().sum())

        validation_results = {
            "missing_values": missing_values,
            "duplicate_rows": duplicate_rows,
            "missing_columns": missing_cols,
        }

        if missing_cols:
            return json_err(
                f"Missing required columns: {', '.join(missing_cols)}",
                400,
                validation_results=validation_results,
            )

        valid_rows, rejected_rows = validate_upload_df(df)
        validation_results["rejected_count"] = len(rejected_rows)

        return json_ok(
            {
                "file_name": filename,
                "file_type": ext,
                "total_rows": int(len(df)),
                "valid_count": len(valid_rows),
                "rejected_count": len(rejected_rows),
                "preview_valid": valid_rows[:10],
                "rejected_details": rejected_rows[:50],
                "validation_results": validation_results,
            },
            total_records=int(len(df)),
            columns=[str(c) for c in df.columns],
            valid_count=len(valid_rows),
            rejected_count=len(rejected_rows),
            validation_results=validation_results,
        )
    except ValueError as ve:
        return json_err(str(ve), 400)
    except Exception as e:
        return json_err(f"Failed to parse uploaded file: {str(e)}", 400)


@app.route("/api/upload/import", methods=["POST"])
def upload_import():
    if "file" not in request.files:
        return json_err("No file attached under field 'file'.", 400)

    dataset_name = (request.form.get("dataset_name") or "").strip()
    data_source = (request.form.get("data_source") or "User Upload").strip()
    notes = (request.form.get("notes") or "").strip()

    conn = None
    try:
        df, filename, ext = parse_uploaded_file(request.files["file"])
        valid_rows, rejected_rows = validate_upload_df(df)

        if not valid_rows:
            return json_err(
                "No valid rows to import.",
                400,
                rejected_count=len(rejected_rows),
                rejected_details=rejected_rows[:50],
            )

        conn = get_db_connection()
        cursor = conn.cursor()

        # 1. Insert Dataset_Metadata provenance row
        rep_years = [r["reporting_year"] for r in valid_rows if r.get("reporting_year")]
        primary_yr = max(set(rep_years), key=rep_years.count) if rep_years else None
        cursor.execute(
            """
            INSERT INTO Dataset_Metadata
            (dataset_name, data_source, reporting_year, granularity, original_filename,
             raw_records_count, accepted_records_count, rejected_records_count, notes)
            VALUES (%s, %s, %s, 'Annual', %s, %s, %s, %s, %s)
            """,
            (
                dataset_name or filename,
                data_source,
                primary_yr,
                filename,
                int(len(df)),
                len(valid_rows),
                len(rejected_rows),
                notes,
            ),
        )
        metadata_id = cursor.lastrowid

        # 2. Upsert Facilities, Units, and Annual_Emissions
        imported_count = 0
        for rec in valid_rows:
            fac_id = rec["facility_id"]
            fac_name = rec.get("facility_name") or f"Facility {fac_id}"
            state = (rec.get("state") or "")[:50] or None
            county = rec.get("county")
            lat = rec.get("latitude")
            lon = rec.get("longitude")
            src_cat = rec.get("source_category")

            cursor.execute(
                """
                INSERT INTO Facilities (facility_id, facility_name, state, county, latitude, longitude, source_category)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                ON DUPLICATE KEY UPDATE
                    facility_name = COALESCE(VALUES(facility_name), facility_name),
                    state = COALESCE(VALUES(state), state),
                    county = COALESCE(VALUES(county), county),
                    latitude = COALESCE(VALUES(latitude), latitude),
                    longitude = COALESCE(VALUES(longitude), longitude)
                """,
                (fac_id, fac_name, state, county, lat, lon, src_cat),
            )

            unit_id = rec["unit_id"]
            cursor.execute(
                """
                INSERT INTO Units (facility_id, unit_id, unit_type, so2_controls, nox_controls, pm_controls)
                VALUES (%s, %s, %s, %s, %s, %s)
                ON DUPLICATE KEY UPDATE
                    unit_type = COALESCE(VALUES(unit_type), unit_type),
                    so2_controls = COALESCE(VALUES(so2_controls), so2_controls),
                    nox_controls = COALESCE(VALUES(nox_controls), nox_controls),
                    pm_controls = COALESCE(VALUES(pm_controls), pm_controls)
                """,
                (
                    fac_id,
                    unit_id,
                    rec.get("unit_type"),
                    rec.get("so2_controls"),
                    rec.get("nox_controls"),
                    rec.get("pm_controls"),
                ),
            )

            cursor.execute(
                """
                INSERT INTO Annual_Emissions (
                    facility_id, unit_id, metadata_id, reporting_year,
                    operating_time_count, sum_of_the_operating_time,
                    gross_load_mwh, steam_load_1000_lb,
                    so2_mass_short_tons, so2_rate_lbs_mmbtu,
                    co2_mass_short_tons, co2_rate_short_tons_mmbtu,
                    nox_mass_short_tons, nox_rate_lbs_mmbtu,
                    heat_input_mmbtu, primary_fuel_type, secondary_fuel_type,
                    hg_controls, program_code
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON DUPLICATE KEY UPDATE
                    metadata_id = VALUES(metadata_id),
                    operating_time_count = COALESCE(VALUES(operating_time_count), operating_time_count),
                    sum_of_the_operating_time = COALESCE(VALUES(sum_of_the_operating_time), sum_of_the_operating_time),
                    gross_load_mwh = COALESCE(VALUES(gross_load_mwh), gross_load_mwh),
                    steam_load_1000_lb = COALESCE(VALUES(steam_load_1000_lb), steam_load_1000_lb),
                    so2_mass_short_tons = COALESCE(VALUES(so2_mass_short_tons), so2_mass_short_tons),
                    so2_rate_lbs_mmbtu = COALESCE(VALUES(so2_rate_lbs_mmbtu), so2_rate_lbs_mmbtu),
                    co2_mass_short_tons = COALESCE(VALUES(co2_mass_short_tons), co2_mass_short_tons),
                    co2_rate_short_tons_mmbtu = COALESCE(VALUES(co2_rate_short_tons_mmbtu), co2_rate_short_tons_mmbtu),
                    nox_mass_short_tons = COALESCE(VALUES(nox_mass_short_tons), nox_mass_short_tons),
                    nox_rate_lbs_mmbtu = COALESCE(VALUES(nox_rate_lbs_mmbtu), nox_rate_lbs_mmbtu),
                    heat_input_mmbtu = COALESCE(VALUES(heat_input_mmbtu), heat_input_mmbtu),
                    primary_fuel_type = COALESCE(VALUES(primary_fuel_type), primary_fuel_type),
                    secondary_fuel_type = COALESCE(VALUES(secondary_fuel_type), secondary_fuel_type),
                    hg_controls = COALESCE(VALUES(hg_controls), hg_controls),
                    program_code = COALESCE(VALUES(program_code), program_code)
                """,
                (
                    fac_id,
                    unit_id,
                    metadata_id,
                    rec["reporting_year"],
                    rec.get("operating_time_count"),
                    rec.get("sum_of_the_operating_time"),
                    rec.get("gross_load_mwh"),
                    rec.get("steam_load_1000_lb"),
                    rec.get("so2_mass_short_tons"),
                    rec.get("so2_rate_lbs_mmbtu"),
                    rec.get("co2_mass_short_tons"),
                    rec.get("co2_rate_short_tons_mmbtu"),
                    rec.get("nox_mass_short_tons"),
                    rec.get("nox_rate_lbs_mmbtu"),
                    rec.get("heat_input_mmbtu"),
                    rec.get("primary_fuel_type"),
                    rec.get("secondary_fuel_type"),
                    rec.get("hg_controls"),
                    rec.get("program_code"),
                ),
            )
            imported_count += 1

        # 3. Audit entry in Uploaded_Datasets
        cursor.execute(
            """
            INSERT INTO Uploaded_Datasets (file_name, file_type, total_records, status, file_data)
            VALUES (%s, %s, %s, 'Imported', %s)
            """,
            (filename, ext, imported_count, json.dumps(valid_rows[:100])),
        )
        upload_id = cursor.lastrowid
        cursor.close()

        return json_ok(
            {
                "message": f"Successfully imported {imported_count} records.",
                "metadata_id": metadata_id,
                "upload_id": upload_id,
                "imported_count": imported_count,
                "rejected_count": len(rejected_rows),
                "rejected_details": rejected_rows[:50],
            },
            total_records=imported_count,
            upload_id=upload_id,
            metadata_id=metadata_id,
            imported_count=imported_count,
            rejected_count=len(rejected_rows),
        ), 201
    except ValueError as ve:
        return json_err(str(ve), 400)
    except Error as e:
        return json_err(f"Database error during import: {str(e)}", 500)
    finally:
        if conn and conn.is_connected():
            conn.close()


@app.route("/api/uploads/history", methods=["GET"])
def uploads_history():
    conn = None
    try:
        conn = get_db_connection()
        cursor = conn.cursor(dictionary=True)
        cursor.execute(
            """
            SELECT metadata_id, dataset_name, data_source, reporting_year,
                   original_filename, raw_records_count, accepted_records_count,
                   rejected_records_count, processed_date, notes
            FROM Dataset_Metadata
            ORDER BY processed_date DESC
            LIMIT 50
            """
        )
        rows = cursor.fetchall()
        cursor.close()
        return json_ok(rows, history=rows)
    except Error as e:
        return json_err(f"Database error: {str(e)}", 500)
    finally:
        if conn and conn.is_connected():
            conn.close()


# ==========================================
# 8. EXPORT & REPRODUCIBILITY PACKAGE (Section 7)
# ==========================================
def csv_with_metadata(df, meta):
    """CSV text with the reproducibility metadata as '# key: value' comment lines above the header row."""
    lines = []
    for key, val in meta.items():
        text = json.dumps(val, default=str) if isinstance(val, (dict, list)) else str(val)
        lines.append(f"# {key}: {text.replace(chr(10), ' ')}")
    return "\n".join(lines) + "\n" + df.to_csv(index=False)


XLSX_MIMETYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

# Column sets for the Download page's three datasets (all taken from the joined analytic table).
FACILITY_EXPORT_COLS = ["facility_id", "facility_name", "state", "county", "latitude", "longitude", "source_category"]
UNIT_EXPORT_COLS = [
    "facility_id", "facility_name", "state", "unit_id", "unit_type",
    "so2_controls", "nox_controls", "pm_controls",
]
POLLUTANT_COLUMNS = {
    "CO2": ["co2_mass_short_tons", "co2_rate_short_tons_mmbtu", "co2_intensity", "co2_yoy_abs_change", "co2_yoy_pct_change"],
    "SO2": ["so2_mass_short_tons", "so2_rate_lbs_mmbtu", "so2_intensity"],
    "NOX": ["nox_mass_short_tons", "nox_rate_lbs_mmbtu", "nox_intensity"],
}
DATASET_TO_EXPORT_TYPE = {"facilities": "facilities", "units": "units", "annual": "emissions"}


def normalize_export_format(raw):
    fmt = (raw or "csv").strip().lower()
    if fmt in ("excel", "xlsx", "xls"):
        return "xlsx"
    return "json" if fmt == "json" else "csv"


def metadata_dataframe(meta):
    rows = []
    for key, val in meta.items():
        rows.append({
            "key": key,
            "value": json.dumps(val, default=str) if isinstance(val, (dict, list)) else str(val),
        })
    return pd.DataFrame(rows)


def build_export_response(fmt, base_name, sheets, metadata, main_sheet=None):
    """
    One place that turns analysis tables + reproducibility metadata into a download.
      csv  -> main sheet, metadata as '# key: value' comment lines
      xlsx -> one worksheet per table plus a 'Metadata' worksheet
      json -> {"metadata": ..., "<sheet name>": [records], ...}
    """
    main_sheet = main_sheet or next(iter(sheets))
    if fmt == "json":
        payload = {"metadata": metadata}
        for name, frame in sheets.items():
            payload[name] = records_from_df(frame)
        return Response(
            json.dumps(payload, indent=2, default=str),
            mimetype="application/json",
            headers={"Content-Disposition": f"attachment; filename={base_name}.json"},
        )
    if fmt == "xlsx":
        buf = io.BytesIO()
        with pd.ExcelWriter(buf, engine="openpyxl") as writer:
            for name, frame in sheets.items():
                frame.to_excel(writer, sheet_name=name[:31], index=False)
            metadata_dataframe(metadata).to_excel(writer, sheet_name="Metadata", index=False)
        return Response(
            buf.getvalue(),
            mimetype=XLSX_MIMETYPE,
            headers={"Content-Disposition": f"attachment; filename={base_name}.xlsx"},
        )
    other = [n for n in sheets if n != main_sheet]
    meta = dict(metadata)
    if other:
        meta["other_tables_available_in_xlsx_or_json"] = other
    return Response(
        csv_with_metadata(sheets[main_sheet], meta),
        mimetype="text/csv",
        headers={"Content-Disposition": f"attachment; filename={base_name}.csv"},
    )


def _json_arg(raw):
    if not raw:
        return None
    try:
        val = json.loads(raw)
        return val if isinstance(val, dict) else None
    except (TypeError, ValueError):
        return None


DERIVED_FORMULAS = {
    "co2_intensity": "co2_mass_short_tons / gross_load_mwh (undefined when gross_load_mwh <= 0)",
    "so2_intensity": "so2_mass_short_tons / gross_load_mwh (undefined when gross_load_mwh <= 0)",
    "nox_intensity": "nox_mass_short_tons / gross_load_mwh (undefined when gross_load_mwh <= 0)",
    "heat_rate": "heat_input_mmbtu / gross_load_mwh (undefined when gross_load_mwh <= 0)",
    "operating_utilization_pct": "sum_of_the_operating_time / hours in year (8760; 8784 in leap years) * 100",
    "co2_yoy_abs_change": "co2 mass - co2 mass of the same unit in the previous calendar year",
    "co2_yoy_pct_change": "co2_yoy_abs_change / previous-year co2 mass * 100 (undefined when previous <= 0)",
    "short_ton_to_kg": 907.18474,
}


@app.route("/api/export", methods=["GET"])
def export_data():
    args = request.args.to_dict()
    # The Download page sends `facility` (free text) and `dataset`; map them onto the
    # names the rest of the backend uses so those controls actually filter/select.
    if args.get("facility") and not args.get("facility_name"):
        args["facility_name"] = args["facility"]
    filters = collect_filter_params(args)

    dataset = (args.get("dataset") or "").strip().lower()
    export_type = (args.get("export_type") or DATASET_TO_EXPORT_TYPE.get(dataset) or "emissions").strip().lower()
    export_format = normalize_export_format(args.get("format"))
    source_filter = (args.get("source") or "").strip()
    pollutant = (args.get("pollutant") or "").strip().upper()
    variable = (args.get("variable") or "co2_mass_short_tons").strip()
    group_by = (args.get("group_by") or "state").strip()

    try:
        df = fetch_emissions_dataframe(filters, limit=100000)
        row_limit_reached = len(df) >= 100000

        if source_filter and not df.empty and "data_source" in df.columns:
            df = df[df["data_source"].fillna("").str.contains(source_filter, case=False, na=False)]

        if df.empty:
            return json_err("No data matched the export filters.", 404)

        df = calculate_derived_indicators(df)

        dash_filters = parse_dashboard_filters(args)
        if dash_filters:
            df = apply_dashboard_filters(df, dash_filters)
            if df.empty:
                return json_err("No data matched the export filters.", 404)

        dataset_names = (
            sorted({str(x) for x in df["dataset_name"].dropna().unique()})
            if "dataset_name" in df.columns else []
        )
        repro_metadata = {
            "analysis_date_utc": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            "dataset_identifier": dataset_names or ["unknown"],
            "export_type": export_type,
            "filters_applied": filters,
            "dashboard_filters": dash_filters,
            "selected_variable": variable,
            "group_by": group_by,
            "source_filter": source_filter or "All Sources",
            "records_included": int(len(df)),
            "row_limit_reached": row_limit_reached,
            "derived_formulas": DERIVED_FORMULAS,
            "software_version": PIPELINE_VERSION,
        }

        # ---------------- TRACI ----------------
        if export_type == "traci":
            db_factors = load_traci_factors()
            traci_res = compute_traci_impacts(df, db_factors=db_factors)
            repro_metadata["traci_version"] = traci_res["traci_version"]
            repro_metadata["traci_factor_source"] = traci_res["factor_source"]
            repro_metadata["conversion_factor_kg_per_short_ton"] = traci_res["conversion_factor_kg_per_short_ton"]
            repro_metadata["interpretation_note"] = traci_res["disclaimer"]
            repro_metadata["impact_formula"] = (
                "Impact_c = sum_i(mass_i_kg x CF_i,c); mass_kg = short tons x 907.18474; "
                "categories are never added together; intensity = Impact_c / gross load MWh"
            )

            summary_rows = [
                {k: v for k, v in c.items() if k != "contributions"} for c in traci_res["categories"]
            ]
            sheets = {
                "Impact Summary": pd.DataFrame(summary_rows),
                "Factors Used": pd.DataFrame(traci_res["factors_used"]),
            }
            group_key = (args.get("group_by") or "").strip()
            if group_key in IMPACT_GROUPS:
                grouped = compute_traci_by_group(df, IMPACT_GROUPS[group_key], db_factors=db_factors, limit=1000)
                flat = []
                for row in grouped["rows"]:
                    out = {group_key: row["group"], "records": row["records"], "gross_load_mwh": row["gross_load_mwh"]}
                    for cat, vals in row["impacts"].items():
                        unit = vals["output_unit"]
                        out[f"{cat} ({unit})"] = vals["total_impact"]
                        out[f"{cat} ({unit} per MWh)"] = vals["impact_intensity_per_mwh"]
                    flat.append(out)
                sheets[f"Impact by {group_key}"[:31]] = pd.DataFrame(flat)
                repro_metadata["group_by"] = group_key

            if export_format == "json":
                return Response(
                    json.dumps({
                        "metadata": repro_metadata,
                        "traci_assessment": traci_res,
                        "grouped_impacts": records_from_df(sheets.get(f"Impact by {group_key}"[:31], pd.DataFrame())),
                    }, indent=2, default=str),
                    mimetype="application/json",
                    headers={"Content-Disposition": "attachment; filename=epa_traci_assessment.json"},
                )
            main = f"Impact by {group_key}"[:31] if group_key in IMPACT_GROUPS else "Impact Summary"
            return build_export_response(export_format, "epa_traci_assessment", sheets, repro_metadata, main_sheet=main)

        # ---------------- Summary statistics ----------------
        if export_type == "summary":
            desc = compute_descriptive_stats(df, variable)
            grouped = compute_grouped_stats(df, group_by, variable)
            if export_format == "json":
                return Response(
                    json.dumps({
                        "metadata": repro_metadata,
                        "descriptive_stats": desc,
                        "grouped_stats": grouped,
                    }, indent=2, default=str),
                    mimetype="application/json",
                    headers={"Content-Disposition": "attachment; filename=epa_analytical_summary.json"},
                )
            return build_export_response(
                export_format, "epa_analytical_summary",
                {"Grouped Statistics": pd.DataFrame(grouped)},
                {**repro_metadata, "descriptive_stats": desc},
            )

        # ---------------- Predictions (full test set + metrics + forecast) ----------------
        if export_type == "predictions":
            pred_target = _resolve_prediction_target(args.get("target") or variable)
            pred_res = run_co2_prediction_pipeline(
                df,
                target_col=pred_target,
                test_year=args.get("test_year") or None,
                forecast_year=args.get("forecast_year") or None,
                include_full_predictions=True,
            )
            pred_meta = {
                **repro_metadata,
                "pipeline_version": pred_res.get("pipeline_version", PIPELINE_VERSION),
                "target": pred_target,
                "split_method": pred_res.get("split_method"),
                "training_period": pred_res.get("training_period"),
                "validation_period": pred_res.get("validation_period"),
                "testing_period": pred_res.get("testing_period"),
                "train_records": pred_res.get("train_records"),
                "validation_records": pred_res.get("validation_records"),
                "test_records": pred_res.get("test_records"),
                "selected_model": pred_res.get("selected_model"),
                "selection_basis": pred_res.get("selection_basis"),
                "leakage_note": pred_res.get("leakage_note"),
                "features_used": pred_res.get("features_used"),
                "model_hyperparameters": pred_res.get("model_hyperparameters"),
                "model_metrics": pred_res.get("model_metrics"),
                "training_ranges": pred_res.get("training_ranges"),
            }
            metrics_df = pd.DataFrame([
                {**{k: v for k, v in m.items() if k != "parameters"},
                 "parameters": json.dumps(m.get("parameters", {}))}
                for m in pred_res.get("model_metrics", [])
            ])
            sheets = {
                "Test Predictions": pd.DataFrame(pred_res.get("full_predictions", [])),
                "Model Metrics": metrics_df,
            }
            forecast = pred_res.get("future_forecast") or {}
            if forecast.get("facility_forecasts"):
                sheets["Forecast"] = pd.DataFrame(forecast["facility_forecasts"])
            if forecast.get("projected_series"):
                sheets["Forecast Totals"] = pd.DataFrame(forecast["projected_series"])
            if export_format == "json":
                pred_res_out = {k: v for k, v in pred_res.items() if k != "full_predictions"}
                return Response(
                    json.dumps({
                        "metadata": pred_meta,
                        "prediction_results": pred_res_out,
                        "test_predictions": records_from_df(sheets["Test Predictions"]),
                    }, indent=2, default=str),
                    mimetype="application/json",
                    headers={"Content-Disposition": "attachment; filename=epa_predictions_export.json"},
                )
            return build_export_response(export_format, "epa_predictions_export", sheets, pred_meta,
                                         main_sheet="Test Predictions")

        # ---------------- Sensitivity & scenarios ----------------
        if export_type == "sensitivity":
            sens_target = _resolve_prediction_target(args.get("target") or variable)
            baseline_inputs = _json_arg(args.get("baseline_inputs"))
            sens = run_sensitivity_and_scenarios(
                df=df,
                target_col=sens_target,
                model_choice=args.get("model_choice") or "best",
                baseline_inputs=baseline_inputs,
                sweep_variable=args.get("sweep_variable") or "gross_load_mwh",
                min_multiplier=float(args.get("min_multiplier") or 0.6),
                max_multiplier=float(args.get("max_multiplier") or 1.4),
                steps=int(args.get("steps") or 17),
                custom_fuel=args.get("custom_fuel") or None,
            )
            curve_df = pd.DataFrame(sens["oat_curve"])
            scen_df = pd.DataFrame(sens["scenarios"])
            if not scen_df.empty:
                scen_df["out_of_range_warnings"] = scen_df["out_of_range_warnings"].apply(
                    lambda w: "; ".join(w) if w else ""
                )
            base_df = pd.DataFrame(
                [{"input": k, "baseline_value": v} for k, v in sens["baseline_inputs"].items()]
            )
            sens_meta = {
                **repro_metadata,
                "target": sens_target,
                "model_used": sens["model_used"],
                "model_parameters": sens["model_parameters"],
                "model_selection_basis": sens.get("model_selection_basis"),
                "features_used": sens["features_used"],
                "baseline_prediction": sens["baseline_prediction"],
                "baseline_inputs": sens["baseline_inputs"],
                "sweep_variable": sens["sweep_variable"],
                "sweep_config": sens["sweep_config"],
                "baseline_variable_value": sens["baseline_variable_value"],
                "training_range_of_swept_variable": sens["training_range"],
                "percentage_change_formula": "(scenario prediction - baseline prediction) / baseline prediction * 100",
                "interpretation_note": sens["interpretation_note"],
            }
            sheets = {"OAT Curve": curve_df, "Scenarios": scen_df, "Baseline Inputs": base_df}
            part = (args.get("part") or "curve").strip().lower()
            main = "Scenarios" if part == "scenarios" else "OAT Curve"
            if export_format == "json":
                return Response(
                    json.dumps({"metadata": sens_meta, "oat_curve": sens["oat_curve"],
                                "scenarios": sens["scenarios"]}, indent=2, default=str),
                    mimetype="application/json",
                    headers={"Content-Disposition": "attachment; filename=epa_sensitivity_export.json"},
                )
            return build_export_response(
                export_format,
                "epa_sensitivity_scenarios" if main == "Scenarios" else "epa_sensitivity_curve",
                sheets, sens_meta, main_sheet=main,
            )

        # ---------------- Facilities / Units (Download page) ----------------
        if export_type in ("facilities", "units"):
            cols = FACILITY_EXPORT_COLS if export_type == "facilities" else UNIT_EXPORT_COLS
            key = ["facility_id"] if export_type == "facilities" else ["facility_id", "unit_id"]
            sub = df[[c for c in cols if c in df.columns]].drop_duplicates(subset=key).sort_values(key)
            repro_metadata["records_included"] = int(len(sub))
            repro_metadata["note"] = (
                f"Distinct {export_type} that have at least one annual record matching the filters."
            )
            return build_export_response(export_format, f"epa_{export_type}", {export_type.title(): sub}, repro_metadata)

        # ---------------- Default: filtered annual dataset with derived indicators ----------------
        if pollutant in POLLUTANT_COLUMNS:
            drop = [c for p, cols in POLLUTANT_COLUMNS.items() if p != pollutant for c in cols]
            df = df.drop(columns=[c for c in drop if c in df.columns])
            repro_metadata["pollutant_columns_kept"] = pollutant
        return build_export_response(export_format, "epa_emissions_export", {"Emissions": df}, repro_metadata)
    except ValueError as ve:
        return json_err(str(ve), 400)
    except Error as e:
        return json_err(f"Database error during export: {str(e)}", 500)


if __name__ == "__main__":
    app.run(debug=True, host="0.0.0.0", port=int(os.getenv("PORT", 5000)))