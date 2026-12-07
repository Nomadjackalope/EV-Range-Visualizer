"""Validation of the scenario the browser sends to POST /api/compute.

This is the only way user input reaches the model. The search kernels are compiled with numba, which
does not bounds-check array indexes, so nothing unchecked may flow into them: every number must be
finite and inside a sane range, every choice must come from a fixed list, and unknown keys are dropped.
The result is a new, plain dict built only from checked values (also used as the result-cache key).

Ranges are wider than the page's own controls (so hand-edited values still work) but narrow enough that
the energy per road stays small and finite.
"""
import math


class ScenarioError(ValueError):
    """The scenario is invalid. The message is safe to show to the user."""


MAX_BODY_BYTES = 256 * 1024        # largest accepted request body (an exclusion list of ~20k chargers)
MAX_EXCLUDED = 20_000              # chargers the user can switch off at once
MAX_DEPTH = 4                      # deepest nesting expected in the scenario JSON

DC_PLUGS = ("CCS", "NACS", "CHAdeMO", "none")
WEATHER_MODES = ("avg", "cold", "manual")
CHARGER_FILTERS = ("level", "power")
MAP_BOUNDS = (-180.0, 15.0, -45.0, 73.0)   # lon/lat box the map can show (US, Canada + margin)


def _section(raw, name):
    v = raw.get(name)
    if not isinstance(v, dict):
        raise ScenarioError(f"'{name}' settings are missing")
    return v


def _num(sec, where, key, lo, hi, default=None, integer=False):
    """A finite number in [lo, hi]. Booleans and numeric strings are rejected."""
    v = sec.get(key, default)
    label = f"{where}.{key}"
    if v is None:
        raise ScenarioError(f"{label} is required")
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        raise ScenarioError(f"{label} must be a number")
    try:
        v = float(v)
    except OverflowError:            # a JSON integer with hundreds of digits
        raise ScenarioError(f"{label} must be between {lo:g} and {hi:g}") from None
    if not math.isfinite(v):
        raise ScenarioError(f"{label} must be a finite number")
    if not lo <= v <= hi:
        raise ScenarioError(f"{label} must be between {lo:g} and {hi:g}")
    if integer:
        if not v.is_integer():
            raise ScenarioError(f"{label} must be a whole number")
        return int(v)
    return v


def _bool(sec, where, key, default):
    v = sec.get(key, default)
    if not isinstance(v, bool):
        raise ScenarioError(f"{where}.{key} must be true or false")
    return v


def _choice(sec, where, key, options, default):
    v = sec.get(key, default)
    if v not in options:
        raise ScenarioError(f"{where}.{key} must be one of: {', '.join(options)}")
    return v


def _depth(x, d=0):
    """Nesting depth of a JSON value (guards against pathological documents)."""
    if d > MAX_DEPTH:
        return d
    if isinstance(x, dict):
        return max([_depth(v, d + 1) for v in x.values()] or [d + 1])
    if isinstance(x, list):
        return max([_depth(v, d + 1) for v in x[:16]] or [d + 1])
    return d


def validate(raw, n_stations):
    """Check a decoded scenario and return a clean copy. Raises ScenarioError for anything invalid.

    n_stations: number of chargers loaded, the upper bound for excluded charger indexes.
    """
    if not isinstance(raw, dict):
        raise ScenarioError("the scenario must be a JSON object")
    if _depth(raw) > MAX_DEPTH:
        raise ScenarioError("the scenario is nested too deeply")

    v = _section(raw, "vehicle")
    vehicle = dict(
        usable_kwh=_num(v, "vehicle", "usable_kwh", 5, 300),
        whpm_hwy=_num(v, "vehicle", "whpm_hwy", 100, 1500),
        mass_kg=_num(v, "vehicle", "mass_kg", 300, 10_000),
        heat_pump=_bool(v, "vehicle", "heat_pump", False),
        dc=_choice(v, "vehicle", "dc", DC_PLUGS, "CCS"),
        supercharger=_bool(v, "vehicle", "supercharger", False),
        ac_kw=_num(v, "vehicle", "ac_kw", 1, 50, default=7.2),
    )

    t = _section(raw, "trip")
    trip = dict(
        charge_to_pct=_num(t, "trip", "charge_to_pct", 10, 100),
        reserve_pct=_num(t, "trip", "reserve_pct", 0, 90),
        speed_pct=_num(t, "trip", "speed_pct", 30, 200, default=100),
        payload_kg=_num(t, "trip", "payload_kg", 0, 5_000, default=0),
    )
    if trip["reserve_pct"] >= trip["charge_to_pct"]:
        raise ScenarioError("the reserve must be lower than the charge you leave a DC charger with")

    w = _section(raw, "weather")
    mode = _choice(w, "weather", "mode", WEATHER_MODES, "avg")
    weather = dict(mode=mode)
    if mode == "manual":
        weather["manual_f"] = _num(w, "weather", "manual_f", -80, 140)
    else:
        weather["month"] = _num(w, "weather", "month", 1, 12, integer=True)

    c = _section(raw, "chargers")
    chargers = dict(
        # "level": the dc / l2 / l1 switches pick chargers; "power": every charger rated min_kw or more
        by=_choice(c, "chargers", "by", CHARGER_FILTERS, "level"),
        min_kw=_num(c, "chargers", "min_kw", 0, 1000, default=50),
        dc=_bool(c, "chargers", "dc", True),
        l2=_bool(c, "chargers", "l2", True),
        l1=_bool(c, "chargers", "l1", False),
        rv=_bool(c, "chargers", "rv", False),
        restricted=_bool(c, "chargers", "restricted", False),
        temp_closed=_bool(c, "chargers", "temp_closed", False),
        l2_hours=_num(c, "chargers", "l2_hours", 0.25, 99, default=2),
        l1_hours=_num(c, "chargers", "l1_hours", 1, 99, default=12),
        min_ports_dc=_num(c, "chargers", "min_ports_dc", 1, 10, default=1, integer=True),
        min_ports_l2=_num(c, "chargers", "min_ports_l2", 1, 10, default=1, integer=True),
    )
    ex = c.get("exclude", [])
    if not isinstance(ex, list):
        raise ScenarioError("chargers.exclude must be a list")
    if len(ex) > MAX_EXCLUDED:
        raise ScenarioError(f"at most {MAX_EXCLUDED:,} chargers can be excluded")
    clean = set()
    for i in ex:
        if isinstance(i, bool) or not isinstance(i, int) or not 0 <= i < n_stations:
            raise ScenarioError("chargers.exclude holds an unknown charger")
        clean.add(i)
    chargers["exclude"] = sorted(clean)

    start = raw.get("start")
    if start is not None:
        if not isinstance(start, dict):
            raise ScenarioError("'start' must be an object or null")
        lon0, lat0, lon1, lat1 = MAP_BOUNDS
        start = dict(
            lon=_num(start, "start", "lon", lon0, lon1),
            lat=_num(start, "start", "lat", lat0, lat1),
            soc_pct=_num(start, "start", "soc_pct", 5, 100, default=90),
        )

    return dict(vehicle=vehicle, trip=trip, weather=weather, chargers=chargers, start=start)
