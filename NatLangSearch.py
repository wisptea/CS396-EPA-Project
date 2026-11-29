import re

STATE_MAP = {
    "alabama": "AL", "al": "AL", "alaska": "AK", "ak": "AK", "arizona": "AZ", "az": "AZ",
    "arkansas": "AR", "ar": "AR", "california": "CA", "ca": "CA", "colorado": "CO", "co": "CO",
    "connecticut": "CT", "ct": "CT", "delaware": "DE", "de": "DE",
    "district of columbia": "DC", "dc": "DC", "florida": "FL", "fl": "FL",
    "georgia": "GA", "ga": "GA", "hawaii": "HI", "hi": "HI", "idaho": "ID", "id": "ID",
    "illinois": "IL", "il": "IL", "indiana": "IN", "in": "IN", "iowa": "IA", "ia": "IA",
    "kansas": "KS", "ks": "KS", "kentucky": "KY", "ky": "KY", "louisiana": "LA", "la": "LA",
    "maine": "ME", "me": "ME", "maryland": "MD", "md": "MD", "massachusetts": "MA", "ma": "MA",
    "michigan": "MI", "mi": "MI", "minnesota": "MN", "mn": "MN", "mississippi": "MS", "ms": "MS",
    "missouri": "MO", "mo": "MO", "montana": "MT", "mt": "MT", "nebraska": "NE", "ne": "NE",
    "nevada": "NV", "nv": "NV", "new hampshire": "NH", "nh": "NH", "new jersey": "NJ", "nj": "NJ",
    "new mexico": "NM", "nm": "NM", "new york": "NY", "ny": "NY",
    "north carolina": "NC", "nc": "NC", "north dakota": "ND", "nd": "ND",
    "ohio": "OH", "oh": "OH", "oklahoma": "OK", "ok": "OK", "oregon": "OR", "or": "OR",
    "pennsylvania": "PA", "pa": "PA", "puerto rico": "PR", "pr": "PR",
    "rhode island": "RI", "ri": "RI", "south carolina": "SC", "sc": "SC",
    "south dakota": "SD", "sd": "SD", "tennessee": "TN", "tn": "TN", "texas": "TX", "tx": "TX",
    "utah": "UT", "ut": "UT", "vermont": "VT", "vt": "VT", "virginia": "VA", "va": "VA",
    "washington": "WA", "wa": "WA", "west virginia": "WV", "wv": "WV",
    "wisconsin": "WI", "wi": "WI", "wyoming": "WY", "wy": "WY"
}


def parse_natural_language_query(text):
    """
    Parses a plain-English query string into structured filter parameters
    for emissions, fuels, states, and numerical thresholds.
    """
    text_lower = text.lower().strip()
    filters = {}

    # Avoid matching state abbreviation "in" when used as a preposition (e.g., "in 2025", "in Kentucky")
    for state_name, abbreviation in STATE_MAP.items():
        if state_name == "in":
            # Only match "in" as Indiana if uppercase IN in original text or explicitly "indiana"
            if re.search(r"\bIN\b", text):
                filters["state"] = "IN"
                break
            continue
        if re.search(r"\b" + re.escape(state_name) + r"\b", text_lower):
            filters["state"] = abbreviation
            break

    fuels = ["pipeline natural gas", "natural gas", "coal", "diesel oil", "oil", "gas", "petroleum"]
    for fuel in fuels:
        if re.search(r"\b" + re.escape(fuel) + r"\b", text_lower):
            filters["fuel"] = "natural gas" if fuel == "gas" else fuel
            break

    year_match = re.search(r"\b(20\d{2})\b", text_lower)
    if year_match:
        filters["year"] = int(year_match.group(1))

    if "high co2" in text_lower or "large co2" in text_lower:
        filters["min_co2"] = 500000.0
    elif "low co2" in text_lower:
        filters["max_co2"] = 100000.0

    pollutant_mapping = {
        "co2": ("min_co2", "max_co2"),
        "so2": ("min_so2", "max_so2"),
        "nox": ("min_nox", "max_nox"),
    }

    for pollutant, (min_key, max_key) in pollutant_mapping.items():
        high_match = re.search(
            rf"\b{pollutant}\b.*?(?:greater than|more than|exceeding|over|above|>)\s*([\d,]+(?:\.\d+)?)",
            text_lower,
        )
        if high_match:
            filters[min_key] = float(high_match.group(1).replace(",", ""))

        low_match = re.search(
            rf"\b{pollutant}\b.*?(?:less than|under|below|<)\s*([\d,]+(?:\.\d+)?)",
            text_lower,
        )
        if low_match:
            filters[max_key] = float(low_match.group(1).replace(",", ""))

    load_match = re.search(
        r"(?:gross load|load).*?(?:greater than|more than|exceeding|over|above|>)\s*([\d,]+(?:\.\d+)?)",
        text_lower,
    )
    if load_match:
        filters["min_gross_load"] = float(load_match.group(1).replace(",", ""))

    op_match = re.search(
        r"(?:operating time|hours).*?(?:greater than|more than|exceeding|over|above|>)\s*([\d,]+(?:\.\d+)?)",
        text_lower,
    )
    if op_match:
        filters["min_op_time"] = float(op_match.group(1).replace(",", ""))

    return filters


def build_where_clause(filters):
    where_clauses = []
    params = []

    if filters.get("state"):
        where_clauses.append("f.state = %s")
        params.append(filters["state"])
    if filters.get("year"):
        where_clauses.append("e.reporting_year = %s")
        params.append(int(filters["year"]))
    if filters.get("fuel"):
        where_clauses.append("e.primary_fuel_type LIKE %s")
        params.append(f"%{filters['fuel']}%")
    if filters.get("min_co2") is not None:
        where_clauses.append("e.co2_mass_short_tons >= %s")
        params.append(float(filters["min_co2"]))
    if filters.get("max_co2") is not None:
        where_clauses.append("e.co2_mass_short_tons <= %s")
        params.append(float(filters["max_co2"]))
    if filters.get("min_so2") is not None:
        where_clauses.append("e.so2_mass_short_tons >= %s")
        params.append(float(filters["min_so2"]))
    if filters.get("max_so2") is not None:
        where_clauses.append("e.so2_mass_short_tons <= %s")
        params.append(float(filters["max_so2"]))
    if filters.get("min_nox") is not None:
        where_clauses.append("e.nox_mass_short_tons >= %s")
        params.append(float(filters["min_nox"]))
    if filters.get("max_nox") is not None:
        where_clauses.append("e.nox_mass_short_tons <= %s")
        params.append(float(filters["max_nox"]))
    if filters.get("min_op_time") is not None:
        where_clauses.append("e.sum_of_the_operating_time >= %s")
        params.append(float(filters["min_op_time"]))
    if filters.get("min_gross_load") is not None:
        where_clauses.append("e.gross_load_mwh >= %s")
        params.append(float(filters["min_gross_load"]))

    where_sql = "WHERE " + " AND ".join(where_clauses) if where_clauses else ""
    return where_sql, params


def get_sorting_sql(request):
    sort_field = (request.args.get("sort_by") or request.args.get("sort") or "co2_mass_short_tons").lower()
    sort_order = (request.args.get("order") or request.args.get("order_by") or "DESC").upper()

    allowed_sorts = {
        "co2": "e.co2_mass_short_tons",
        "co2_mass_short_tons": "e.co2_mass_short_tons",
        "so2": "e.so2_mass_short_tons",
        "so2_mass_short_tons": "e.so2_mass_short_tons",
        "nox": "e.nox_mass_short_tons",
        "nox_mass_short_tons": "e.nox_mass_short_tons",
        "load": "e.gross_load_mwh",
        "gross_load_mwh": "e.gross_load_mwh",
        "time": "e.sum_of_the_operating_time",
        "sum_of_the_operating_time": "e.sum_of_the_operating_time",
        "year": "e.reporting_year",
        "reporting_year": "e.reporting_year",
        "facility": "f.facility_name",
        "state": "f.state",
    }

    db_column = allowed_sorts.get(sort_field, "e.co2_mass_short_tons")
    safe_order = "ASC" if sort_order == "ASC" else "DESC"

    order_sql = f"ORDER BY {db_column} {safe_order}"
    sorting_metadata = {"sort_by": sort_field, "order": safe_order}
    return order_sql, sorting_metadata