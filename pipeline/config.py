"""Shared pipeline settings."""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:          # lets pipeline scripts import the evmap package
    sys.path.insert(0, str(ROOT))
RAW = ROOT / "data" / "raw"
BUILD = ROOT / "data" / "build"

# Region: all 50 states + DC and Canada's provinces and road-connected territories. Two-letter codes
# for AFDC, Geofabrik names for OSM extracts. Nunavut is left out: no road links it to the rest of
# the continent, and its extract is mostly coastline. Hawaii's islands are each computed on their own.
US_STATES = {
    "AL": "alabama", "AK": "alaska", "AZ": "arizona", "AR": "arkansas", "CA": "california", "CO": "colorado",
    "CT": "connecticut", "DE": "delaware", "DC": "district-of-columbia", "FL": "florida", "GA": "georgia",
    "HI": "hawaii", "ID": "idaho", "IL": "illinois", "IN": "indiana", "IA": "iowa", "KS": "kansas", "KY": "kentucky",
    "LA": "louisiana", "ME": "maine", "MD": "maryland", "MA": "massachusetts", "MI": "michigan",
    "MN": "minnesota", "MS": "mississippi", "MO": "missouri", "MT": "montana", "NE": "nebraska",
    "NV": "nevada", "NH": "new-hampshire", "NJ": "new-jersey", "NM": "new-mexico", "NY": "new-york",
    "NC": "north-carolina", "ND": "north-dakota", "OH": "ohio", "OK": "oklahoma", "OR": "oregon",
    "PA": "pennsylvania", "RI": "rhode-island", "SC": "south-carolina", "SD": "south-dakota",
    "TN": "tennessee", "TX": "texas", "UT": "utah", "VT": "vermont", "VA": "virginia",
    "WA": "washington", "WV": "west-virginia", "WI": "wisconsin", "WY": "wyoming",
}
CA_PROVINCES = {
    "AB": "alberta", "BC": "british-columbia", "MB": "manitoba", "NB": "new-brunswick",
    "NL": "newfoundland-and-labrador", "NT": "northwest-territories", "NS": "nova-scotia",
    "ON": "ontario", "PE": "prince-edward-island", "QC": "quebec", "SK": "saskatchewan", "YT": "yukon",
}
STATES = list(US_STATES)              # AFDC state filter for the US request
PROVINCES = list(CA_PROVINCES)        # AFDC state filter for the Canada request

# OSM extract name -> its path under https://download.geofabrik.de/north-america/
OSM_PATHS = {**{n: f"us/{n}" for n in US_STATES.values()},
             **{n: f"canada/{n}/{n}" for n in CA_PROVINCES.values()}}
OSM_FILES = list(OSM_PATHS)
# Extracts where a speed limit without units means km/h (OSM's default). US mappers often leave
# "mph" off, so there a bare number is read as mph unless it's implausibly high.
METRIC_OSM = set(CA_PROVINCES.values())

# Longest edge kept in the routing graph (m). Long rural edges are split so risk can be colored
# along a highway instead of only at intersections.
MAX_EDGE_M = 1500.0

# Chargers / RV parks farther than this from any road node are dropped (m).
SNAP_MAX_M = 1500.0

# Elevation tiles (AWS terrain tiles, terrarium encoding). z10 ~ 110 m pixels at 45N.
DEM_ZOOM = 10

# Temperature normals: PRISM covers the lower 48; CHELSA fills everything else inside this lon/lat
# box: Canada, Alaska (to the antimeridian) and Hawaii (cropped and averaged to PRISM's 1/24 degree
# cells when downloaded). Changing the box makes  download.py chelsa  fetch the files again.
CHELSA_BOX = (-180.0, 18.0, -50.0, 84.0)

# Roads east of the antimeridian (Alaska's far western Aleutians, at positive longitudes) are left
# out: the map and the lon/lat grids don't wrap around 180 degrees.
MAX_LON = 0.0
