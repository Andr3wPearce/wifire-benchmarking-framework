"""fems_moisture: fuel moisture at t0 from the nearest RAWS in FEMS (moisture slot).

FEMS (the USDA Fire Environment Mapping System) runs the National Fire Danger Rating
System (NFDRS 2016) on every RAWS, hourly. This block takes, from the nearest station
with data, the last hourly NFDRS output at or before the case's t0 (nothing after t0):
dead 1, 10 and 100 h fuel moisture and live herbaceous and woody moisture. All five
are model outputs at the station, not measured samples; the live values come from the
station's growing season index and bottom out at 30 % (herbaceous) and 60 % (woody)
when fully cured. Uniform over the domain, constant over the run. FEMS reports
percent; the artifact is fractions (kg water / kg dry fuel). Foliar moisture is not
in NFDRS, so the model adapter's default applies (and is reported).
"""
from __future__ import annotations

import json
import math
from datetime import datetime, timedelta, timezone
from pathlib import Path

from blockkit import Unavailable, t0
from http_session import session
from quicklook import bar, guarded, osm_link, save

# TEMP(fems-public): FEMS's documented read-only API (/api/ext-climatology/graphql) needs an
# account with the FEMS API role and a key; the same queries answer without one on the
# endpoint the FEMS web map uses. Not documented, so it could start asking for a key.
FEMS = "https://fems.fs2c.usda.gov/api/climatology/graphql"
# FEMS field -> our class (fuel_moisture.json)
CLASSES = {"one_hr_tl_fuel_moisture": "dead_1h", "ten_hr_tl_fuel_moisture": "dead_10h",
           "hun_hr_tl_fuel_moisture": "dead_100h", "herbaceous_lfi_fuel_moisture": "live_herbaceous",
           "woody_lfi_fuel_moisture": "live_woody"}
LOOKBACK_H = 48                        # how far before t0 an output may be
STALE_H = 6                            # a station whose last output before t0 is older than this is skipped


def _km(lat1, lon1, lat2, lon2):
    """Great-circle distance in km."""
    p = math.pi / 180
    a = (math.sin((lat2 - lat1) * p / 2) ** 2
         + math.cos(lat1 * p) * math.cos(lat2 * p) * math.sin((lon2 - lon1) * p / 2) ** 2)
    return 12742 * math.asin(math.sqrt(a))


def _query(http, query: str, **variables) -> dict:
    r = http.post(FEMS, json={"query": query, "variables": variables}, timeout=120)
    r.raise_for_status()
    body = r.json()
    if body.get("errors"):
        raise RuntimeError(f"FEMS: {json.dumps(body['errors'])[:500]}")
    return body["data"]


STATIONS = """query { stationMetaData(returnAll: true, hasHistoricData: ALL, page: 0, per_page: 20000) {
  data { station_id station_name latitude longitude elevation fuel_models { fuel_model } } } }"""
NFDRS = """query($fm: String!, $sid: String, $d0: Date, $d1: Date) {
  nfdrsObs(fuelModels: $fm, stationIds: $sid, startDateRange: $d0, endDateRange: $d1, hasHistoricData: ALL,
           dateTimeFormat: UTC, page: 0, per_page: 1000) {
    data { observation_time nfdr_type quality_code fuel_model one_hr_tl_fuel_moisture ten_hr_tl_fuel_moisture
           hun_hr_tl_fuel_moisture herbaceous_lfi_fuel_moisture woody_lfi_fuel_moisture } } }"""


def _when(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def _usable(rows: list[dict], start: datetime) -> list[dict]:
    """Observed (not forecast) outputs with every class, at or before t0, oldest first."""
    keep = [r for r in rows if r.get("nfdr_type") in (None, "O")
            and all(r.get(k) is not None for k in CLASSES)
            and start - timedelta(hours=LOOKBACK_H) <= _when(r["observation_time"]) <= start]
    return sorted(keep, key=lambda r: r["observation_time"])


def _quicklook_md(rows, moist, case, sid, sname, slat, slon, dist, fm) -> str:
    """The values used, then the hours before t0 (dead 1 h with a bar) to show the trend."""
    start = t0(case)
    top = max(r["one_hr_tl_fuel_moisture"] for r in rows)
    lines = ["| class | % | fraction |", "|---|---|---|"]
    for k, name in CLASSES.items():
        lines.append(f"| {name} | {moist[name] * 100:.1f} | {moist[name]:.3f} |")
    trend = ["| UTC | h before t0 | 1 h % | | 10 h % | 100 h % | herb % | woody % |",
             "|---|---|---|---|---|---|---|---|"]
    for r in rows[-12:]:
        w = _when(r["observation_time"])
        trend.append(f"| {w:%m-%d %H:%M} | {(w - start).total_seconds() / 3600:+.0f} "
                     f"| {r['one_hr_tl_fuel_moisture']:.1f} | {bar(r['one_hr_tl_fuel_moisture'], top)} "
                     f"| {r['ten_hr_tl_fuel_moisture']:.1f} | {r['hun_hr_tl_fuel_moisture']:.1f} "
                     f"| {r['herbaceous_lfi_fuel_moisture']:.0f} | {r['woody_lfi_fuel_moisture']:.0f} |")
    return (f"**RAWS {sid}** {sname}, {dist:.0f} km from the domain centre ({osm_link(slat, slon, 11)}). "
            f"NFDRS fuel model {fm}, the last hourly output at or before t0, uniform over the domain. "
            f"Live values bottom out at 30 % (herbaceous) and 60 % (woody) when cured.\n\n"
            + "\n".join(lines) + "\n\n" + "\n".join(trend))


def run(step: dict, log) -> dict:
    """fuel_moisture.json (fractions) from the nearest FEMS RAWS's NFDRS output at t0."""
    case, out, p = step["case"], Path(step["out_dir"]), step["params"]
    fm = (p.get("fuel_model") or "Y").upper()
    http = session()
    w, s, e, n = case["domain_wgs84"]
    lat0, lon0 = (s + n) / 2, (w + e) / 2
    stations = _query(http, STATIONS)["stationMetaData"]["data"]
    cands = sorted((_km(lat0, lon0, st["latitude"], st["longitude"]), str(st["station_id"]), st["station_name"],
                    st["latitude"], st["longitude"]) for st in stations
                   if st["latitude"] is not None and any(f["fuel_model"] == fm for f in st["fuel_models"] or []))
    if p.get("station"):
        cands = [c for c in cands if c[1] == str(p["station"])] or cands
    start = t0(case)
    d0 = (start - timedelta(hours=LOOKBACK_H + 24)).date().isoformat()   # FEMS days are local: pad both ends
    d1 = (start + timedelta(hours=24)).date().isoformat()
    for dist, sid, sname, slat, slon in cands[:5]:
        if dist > float(p.get("max_km", 60)):
            break
        rows = _usable(_query(http, NFDRS, fm=fm, sid=sid, d0=d0, d1=d1)["nfdrsObs"]["data"], start)
        if rows and start - _when(rows[-1]["observation_time"]) <= timedelta(hours=STALE_H):
            break
        log(f"RAWS {sid} {sname}: no NFDRS output within {STALE_H} h before t0, trying the next station")
    else:
        raise Unavailable(f"no FEMS RAWS within {p.get('max_km', 60)} km has NFDRS fuel model {fm} "
                          f"output within {STALE_H} h before t0")

    last = rows[-1]
    moist = {name: round(float(last[k]) / 100.0, 4) for k, name in CLASSES.items()}
    out.mkdir(parents=True, exist_ok=True)
    (out / "fuel_moisture.json").write_text(json.dumps(moist))
    (out / "fems_station.json").write_text(json.dumps({
        "station_id": sid, "station_name": sname, "station_lat": slat, "station_lon": slon,
        "distance_km": round(dist, 1), "nfdrs_fuel_model": fm, "observation_time_utc": last["observation_time"],
        "quality_code": last.get("quality_code"), "t0_utc": case["t0"],
        "hours_before_t0": [{"time_utc": r["observation_time"], **{CLASSES[k]: r[k] for k in CLASSES}}
                            for r in rows]}, indent=1))
    guarded(log, lambda: save(out, _quicklook_md(rows, moist, case, sid, sname, slat, slon, dist, fm)))
    age_min = (start - _when(last["observation_time"])).total_seconds() / 60
    return {"station": f"{sid} {sname} ({dist:.0f} km)", "nfdrs_fuel_model": fm,
            "output_utc": last["observation_time"], "minutes_before_t0": round(age_min),
            **{k: v for k, v in moist.items()}}
