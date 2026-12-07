"""Download the raw inputs (except OSM extracts, which are large and fetched separately).

  - AFDC (NREL / National Laboratory of the Rockies) EV charging stations for the US states and
    Canadian provinces in the region (Canadian data comes to AFDC from Natural Resources Canada)
  - PRISM 1991-2020 monthly climate normals (tmean, tmin) at 4 km, for the lower 48
  - CHELSA v2.1 1981-2010 monthly climate normals (tas, tasmin), for Canada, Alaska and Hawaii; each 30-arc-second
    global file (~115 MB) is cropped to config.CHELSA_BOX, averaged to 1/24 degree cells and deleted
  - fueleconomy.gov vehicle database (for the EV dropdown)
  - Open Charge Map charging stations in the US and Canada that AFDC didn't supply, from the data providers
    whose license allows reuse (CC0 or CC BY; OCM's own contributors are CC BY 4.0). Needs OCM_API_KEY
    (a free key from https://openchargemap.org/site/profile/applications); skipped without one.

Set NLR_API_KEY to your own key from https://developer.nlr.gov/signup/ ; DEMO_KEY works for a
handful of requests per day. Both keys are sent in a request header, not the URL, so they never show up in
error messages or logs. Keep them in your environment, not in a file in the repository.

    python pipeline/download.py                 all of them
    python pipeline/download.py afdc chelsa     only some
"""
import io
import json
import os
import sys
import zipfile
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
from config import CHELSA_BOX, PROVINCES, RAW, STATES  # noqa: E402
from net import get_bytes, get_file, save  # noqa: E402

# Largest download accepted from each source (about 5-10x today's sizes), counted after decompression.
MAX_AFDC = 2_000_000_000          # all stations as JSON (~400 MB)
MAX_ZIP = 100_000_000             # PRISM (~2.5 MB) and EPA (~2.2 MB) zips
MAX_ZIP_MEMBER = 500_000_000      # a file inside them (zip bombs): the PRISM tif ~6 MB, vehicles.csv ~22 MB
MAX_CHELSA = 1_000_000_000        # one global CHELSA GeoTIFF (~115 MB)
MAX_OCM = 500_000_000             # Open Charge Map: US stations ~15 MB as compact JSON, reference data ~0.5 MB

API_KEY = os.environ.get("NLR_API_KEY", "DEMO_KEY")
OCM_KEY = os.environ.get("OCM_API_KEY", "")
OCM_API = "https://api.openchargemap.io/v3/"
OCM_AFDC = 2                      # OCM's copy of AFDC: the pipeline reads AFDC itself


def _zip_member(content, pick):
    """Bytes of the first archive member whose name satisfies pick(name), with a size limit."""
    with zipfile.ZipFile(io.BytesIO(content)) as z:
        info = next((i for i in z.infolist() if pick(i.filename)), None)
        if info is None:
            raise RuntimeError("the archive doesn't contain the expected file")
        if info.file_size > MAX_ZIP_MEMBER:
            raise RuntimeError(f"{info.filename} is unexpectedly large ({info.file_size:,} bytes)")
        return z.read(info)          # zipfile stops at the declared size and checks the CRC


def afdc():
    """EV charging stations (AFDC) for the region's states and provinces -> data/raw/afdc_stations.json."""
    out = RAW / "afdc_stations.json"
    url = "https://developer.nlr.gov/api/alt-fuel-stations/v1.json"
    stations, seen = [], set()
    for country, states in (("US", STATES), ("CA", PROVINCES)):
        params = {
            "fuel_type": "ELEC",
            "country": country,
            "state": ",".join(states),
            "status": "all",
            "access": "all",
            "limit": "all",
        }
        # the key travels in a header, so no redirects: requests would forward X-Api-Key to any host
        body = get_bytes(url, MAX_AFDC, headers={"X-Api-Key": API_KEY}, params=params, redirects=False)
        got = json.loads(body).get("fuel_stations")
        if not isinstance(got, list) or not all(isinstance(st, dict) for st in got):
            raise RuntimeError("unexpected AFDC response")
        new = [st for st in got if st.get("id") not in seen]
        seen.update(st.get("id") for st in new)
        stations += new
        print(f"AFDC {country}: {len(new)} stations")
    save(out, json.dumps(stations).encode())
    print(f"AFDC: {len(stations)} stations -> {out}")


def prism():
    """PRISM 1991-2020 monthly normals for the US (mean and daily low) -> data/raw/prism/*.tif."""
    d = RAW / "prism"
    d.mkdir(parents=True, exist_ok=True)
    for var in ("tmean", "tmin"):
        for m in range(1, 13):
            tif = d / f"{var}_{m:02d}.tif"
            if tif.exists():
                continue
            name = f"prism_{var}_us_25m_2020{m:02d}_avg_30y.zip"
            url = f"https://data.prism.oregonstate.edu/normals/us/4km/{var}/monthly/{name}"
            save(tif, _zip_member(get_bytes(url, MAX_ZIP), lambda n: n.endswith(".tif")))
            print("PRISM", tif.name)


def chelsa():
    """CHELSA 1981-2010 monthly normals (mean and daily low), cropped -> data/raw/chelsa/*.tif.

    The files are 30-arc-second global GeoTIFFs stored as kelvin * 10 in uint16. Only the part inside
    CHELSA_BOX is kept, averaged over 5 x 5 pixels to 1/24 degree (PRISM's cell size) and saved as deg C.
    """
    import rasterio
    from rasterio.transform import from_origin
    from rasterio.windows import Window

    d = RAW / "chelsa"
    d.mkdir(parents=True, exist_ok=True)
    lon0, lat0, lon1, lat1 = CHELSA_BOX

    def covers(tif):
        """True if a saved crop covers CHELSA_BOX (it was made with an older, smaller box otherwise)."""
        try:
            with rasterio.open(tif, driver="GTiff") as src:
                b = src.bounds
            return b.left <= lon0 + 0.01 and b.bottom <= lat0 + 0.01 and b.right >= lon1 - 0.01 and b.top >= lat1 - 0.01
        except rasterio.errors.RasterioIOError:
            return False

    for var, name in (("tas", "tmean"), ("tasmin", "tmin")):
        for m in range(1, 13):
            tif = d / f"{name}_{m:02d}.tif"
            if tif.exists() and covers(tif):
                continue
            url = ("https://os.zhdk.cloud.switch.ch/chelsav2/GLOBAL/climatologies/1981-2010/"
                   f"{var}/CHELSA_{var}_{m:02d}_1981-2010_V.2.1.tif")
            part = d / f"download_{var}_{m:02d}.tif"
            if get_file(url, part, MAX_CHELSA, timeout=120) < 10_000_000:
                part.unlink()
                raise RuntimeError(f"CHELSA {var} {m}: download is unexpectedly small")
            tmp = d / f"{name}_{m:02d}.tmp.tif"
            try:
                # GeoTIFF only: GDAL would otherwise open any format by content, including a VRT that
                # reads other files or URLs
                with rasterio.open(part, driver="GTiff") as src:
                    t = src.transform          # origin is about half an arc-second off -180 / 84
                    if ((src.width, src.height, src.dtypes[0]) != (43200, 20880, "uint16")
                            or abs(t.a - 1 / 120) > 1e-8 or abs(t.e + 1 / 120) > 1e-8
                            or abs(t.c + 180) > 1e-3 or abs(t.f - 84) > 1e-3):
                        raise RuntimeError(f"CHELSA {var} {m}: unexpected grid")
                    col, row = round((lon0 - t.c) * 120), round((t.f - lat1) * 120)
                    w, h = round((lon1 - lon0) * 120), round((lat1 - lat0) * 120)
                    raw = src.read(1, window=Window(col, row, w, h)).astype(np.float32)
                    west, north = t.c + col * t.a, t.f + row * t.e
                c = raw.reshape(h // 5, 5, w // 5, 5).mean(axis=(1, 3)) * 0.1 - 273.15
                if not (np.isfinite(c).all() and -80 < c.min() and c.max() < 60):
                    raise RuntimeError(f"CHELSA {var} {m}: values out of range")
                with rasterio.open(tmp, "w", driver="GTiff", width=c.shape[1], height=c.shape[0], count=1,
                                   dtype="float32", crs="EPSG:4326", compress="deflate",
                                   transform=from_origin(west, north, 5 * t.a, -5 * t.e)) as dst:
                    dst.write(c.astype(np.float32), 1)
                os.replace(tmp, tif)
            finally:
                part.unlink(missing_ok=True)
                tmp.unlink(missing_ok=True)
            print("CHELSA", tif.name, flush=True)


def fueleconomy():
    """EPA fueleconomy.gov vehicle database -> data/raw/vehicles.csv."""
    out = RAW / "vehicles.csv"
    if out.exists():
        return
    data = get_bytes("https://www.fueleconomy.gov/feg/epadata/vehicles.csv.zip", MAX_ZIP)
    save(out, _zip_member(data, lambda n: n == "vehicles.csv"))
    print("fueleconomy.gov ->", out)


def ocm_reusable(provider):
    """Whether an Open Charge Map data provider's license allows reuse in this map's published database:
    CC0 or a Creative Commons Attribution license, not a non-commercial one. Providers without a license
    (CarStations.com, for example) are left out, and so is OCM's copy of AFDC."""
    t = str(provider.get("License") or "").lower()
    if provider.get("ID") == OCM_AFDC or "noncommercial" in t.replace("-", "").replace(" ", ""):
        return False
    return any(k in t for k in ("cc0", "cc-0", "cc by", "cc-by", "creativecommons.org/licenses/by/",
                                "creative commons attribution"))


def ocm():
    """Open Charge Map stations in the US and Canada from reusable providers -> data/raw/ocm_stations.json
    ({"providers": {id: {title, license}}, "operators": {id: title}, "stations": [...]})."""
    if not OCM_KEY:
        print("Open Charge Map: skipped (set OCM_API_KEY to include it)")
        return
    # the key travels in a header, so no redirects (see afdc)
    hdr = {"X-API-Key": OCM_KEY, "User-Agent": "ev-range-risk-map pipeline"}
    ref = json.loads(get_bytes(OCM_API + "referencedata/", MAX_OCM, headers=hdr, redirects=False))
    if not isinstance(ref, dict) or not all(isinstance(ref.get(k), list) for k in ("DataProviders", "Operators")):
        raise RuntimeError("unexpected Open Charge Map reference data")
    providers = {p["ID"]: dict(title=str(p.get("Title") or ""), license=str(p.get("License") or ""))
                 for p in ref["DataProviders"] if isinstance(p, dict) and isinstance(p.get("ID"), int)
                 and ocm_reusable(p)}
    operators = {o["ID"]: str(o.get("Title") or "") for o in ref["Operators"]
                 if isinstance(o, dict) and isinstance(o.get("ID"), int)}
    stations = []
    for country in ("US", "CA"):
        params = dict(output="json", countrycode=country, dataproviderid=",".join(map(str, providers)),
                      maxresults="1000000", compact="true", verbose="false")
        got = json.loads(get_bytes(OCM_API + "poi/", MAX_OCM, headers=hdr, params=params, redirects=False))
        if not isinstance(got, list) or not all(isinstance(p, dict) for p in got):
            raise RuntimeError("unexpected Open Charge Map response")
        got = [p for p in got if p.get("DataProviderID") in providers]
        stations += got
        print(f"Open Charge Map {country}: {len(got)} stations")
    out = RAW / "ocm_stations.json"
    save(out, json.dumps(dict(providers=providers, operators=operators, stations=stations)).encode())
    print(f"Open Charge Map: {len(stations)} stations -> {out}")


STEPS = {"afdc": afdc, "ocm": ocm, "prism": prism, "chelsa": chelsa, "fueleconomy": fueleconomy}

if __name__ == "__main__":
    RAW.mkdir(parents=True, exist_ok=True)
    which = sys.argv[1:] or list(STEPS)
    unknown = [w for w in which if w not in STEPS]
    if unknown:
        sys.exit(f"unknown step(s) {', '.join(unknown)}; choose from {', '.join(STEPS)}")
    for w in which:
        STEPS[w]()
