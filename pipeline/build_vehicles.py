"""Turn the fueleconomy.gov database into a compact EV list for the vehicle dropdown.

Derived values (all editable in the UI):
  usable_kwh  ~ EPA combined range x EPA combined kWh/100mi x 0.90 (EPA figures are wall energy)
  whpm_hwy    battery Wh/mi at ~60 mph = usable_kwh / EPA highway range
  mass_kg     rough estimate from EPA size class + battery size
  heat_pump   guessed from make/model/year
"""
import csv
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from config import BUILD, RAW  # noqa: E402

CHARGE_EFF = 0.90

HP_MAKES = {"Tesla": 2021, "Hyundai": 2022, "Kia": 2022, "Genesis": 2022, "Rivian": 2022, "BMW": 2022,
            "Mercedes-Benz": 2022, "Toyota": 2023, "Lexus": 2023, "Subaru": 2023, "Lucid": 2022,
            "Polestar": 2024, "Volvo": 2023, "Cadillac": 2023, "Audi": 2019, "Porsche": 2020,
            "Jaguar": 2019, "Nissan": 2023, "Honda": 2024, "Acura": 2024, "Volkswagen": 2023}
NO_HP_MODELS = ("Bolt", "Leaf", "F150", "F-150", "Lightning", "Mach-E", "E-Transit", "Spark", "500e", "i3")


def mass_estimate(vclass, kwh):
    c = vclass.lower()
    if "pickup" in c:
        return 1900 + 8 * kwh
    if "van" in c:
        return 2000 + 6 * kwh
    if "standard sport utility" in c:
        return 1700 + 8 * kwh
    if "small sport utility" in c:
        return 1500 + 6 * kwh
    if "large" in c or "midsize" in c:
        return 1450 + 5.5 * kwh
    return 1250 + 5.5 * kwh


def main():
    rows = list(csv.DictReader(open(RAW / "vehicles.csv", encoding="latin-1")))
    out, seen = [], set()
    for r in rows:
        if r["atvType"] != "EV" or int(r["year"]) < 2015:
            continue
        try:
            rng = float(r["range"]); comb = float(r["combE"]); rh = float(r["rangeHwy"] or 0)
        except ValueError:
            continue
        if not (0 < rng < 2000 and 0 < comb < 500):      # also drops NaN and infinity ("nan" parses)
            continue
        if not 0 < rh < 2000:
            rh = rng * 0.9
        year, make, model = int(r["year"]), r["make"], r["model"]
        k = (year, make, model, round(rng), round(comb, 1))
        if k in seen:
            continue
        seen.add(k)
        kwh = rng * comb / 100 * CHARGE_EFF
        hp = year >= HP_MAKES.get(make, 9999) and not any(m in model for m in NO_HP_MODELS)
        if make == "Chevrolet" and any(m in model for m in ("Equinox", "Blazer", "Silverado")):
            hp = True
        if make == "Tesla" and "Model S" in model or "Model X" in model:
            hp = year >= 2021
        if (make == "Nissan" and "Leaf" in model) or (make == "Kia" and "Soul" in model and year < 2020) \
                or make == "Mitsubishi":
            conn = "CHAdeMO"
        elif make == "Tesla":
            conn = "NACS"
        elif (make in ("smart", "Fiat", "Honda", "Mercedes-Benz") and year < 2019) or "RAV4" in model:
            conn = "none"
        else:
            conn = "CCS"
        sc = conn == "NACS" or (conn == "CCS" and (year >= 2019 or make == "Chevrolet"))
        try:
            ac = kwh / float(r["charge240"]) * 1.05 if float(r["charge240"] or 0) > 0 else 7.2
        except ValueError:
            ac = 7.2
        out.append(dict(
            year=year, make=make, model=model, drive=r["drive"], vclass=r["VClass"],
            range=round(rng), usable_kwh=round(kwh, 1), whpm_hwy=round(kwh * 1000 / rh),
            mass_kg=round(mass_estimate(r["VClass"], kwh) / 10) * 10,
            heat_pump=bool(hp), dc=conn, supercharger=sc, ac_kw=round(min(19.2, max(3.3, ac)), 1),
        ))
    # disambiguate identical labels
    out.sort(key=lambda v: (v["make"], v["model"], -v["year"], -v["range"]))
    labels = {}
    for v in out:
        labels.setdefault((v["year"], v["make"], v["model"]), []).append(v)
    for (y, mk, md), vs in labels.items():
        for v in vs:
            extra = f" ({v['drive'].replace(' Drive', '')})" if len(vs) > 1 else ""
            v["label"] = f"{y} {mk} {md}{extra} - {v['range']} mi EPA"
    for i, v in enumerate(out):
        v["id"] = i
    (BUILD / "web").mkdir(parents=True, exist_ok=True)
    # allow_nan=False: a NaN or Infinity would make the whole file invalid JSON for the browser
    (BUILD / "web" / "vehicles.json").write_text(json.dumps(out, separators=(",", ":"), allow_nan=False))
    print(len(out), "EV variants")
    for v in out:
        if v["make"] == "Chevrolet" and "Bolt" in v["model"] and v["year"] == 2023:
            print(v)


if __name__ == "__main__":
    main()
