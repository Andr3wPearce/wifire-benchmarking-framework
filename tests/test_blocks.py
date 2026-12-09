"""The blocks themselves, chained on a synthetic landscape (no network): roads override,
ignition + reproject, moisture, ELMFIRE with hourly station-style wind, the reference,
IoU and area bias, and the conventions check on every artifact.

Needs the blocks' packages (images/wstc/*/requirements.txt); skipped otherwise.
"""
import json
import sys
from pathlib import Path

import pytest

np = pytest.importorskip("numpy")
pytest.importorskip("rasterio")

ROOT = Path(__file__).resolve().parents[1]
# in a step every code file sits in one directory; here, put each folder on the path instead
sys.path[:0] = [str(ROOT / "src" / "bench"), *(str(d) for d in sorted((ROOT / "blocks").iterdir()) if d.is_dir())]
import blockkit as kit                # noqa: E402
import conventions                    # noqa: E402  (shipped next to the blocks in every step)
import run_block as runner            # noqa: E402

IGNITION = (34.553008, -118.56687)
CASE = {"incident": "TEST", "name": "test", "crs": "EPSG:5070", "resolution_m": 30, "t0": "2025-01-22T18:53:00Z",
        "window_h": 6, "domain_wgs84": [-118.66, 34.50, -118.50, 34.62],
        "ignitions": {"reported": {"lat": IGNITION[0], "lon": IGNITION[1], "time_utc": "2025-01-22T19:23:00Z",
                                   "source": "test"}}}


def run_block(block, out, **kw):
    """Run a block the way a step does, then check its artifact like the framework does."""
    summary = runner.execute({"block": block, "case": CASE, "out_dir": str(out), **kw}, lambda *_: None)
    assert conventions.check_dir(out, CASE) == [], block
    return summary


@pytest.fixture
def landscape(tmp_path):
    """A LANDFIRE-shaped landscape on the case grid: shrub/grass-shrub, a road column, a lake."""
    transform, shape = conventions.case_grid(CASE)
    rng = np.random.default_rng(0)
    fuel = np.where(rng.random(shape) < 0.6, 142, 122).astype("int16")
    fuel[:, 100:103] = 91                                  # road (NB1)
    fuel[200:240, 200:260] = 98                            # water (NB8): must stay non-burnable
    d = tmp_path / "landfire"
    d.mkdir()
    zeros = np.zeros(shape, "float32")
    for name, arr in {"fuel_model_fbfm40": fuel, "elevation": np.full(shape, 500, "float32"),
                      "canopy_cover": zeros, "canopy_height": zeros, "canopy_base_height": zeros,
                      "canopy_bulk_density": zeros}.items():
        kit.write_tif(d / f"{name}.tif", arr, transform, CASE["crs"])
    return d


def test_case_grid_is_snapped_north_up_and_covers_the_domain():
    transform, (rows, cols) = conventions.case_grid(CASE)
    assert transform.a == 30 and transform.e == -30
    assert transform.c % 30 == 0 and transform.f % 30 == 0
    assert 400 < rows < 600 and 400 < cols < 700


def test_roads_override_replaces_roads_but_not_water(tmp_path, landscape):
    s = run_block("roads_override", tmp_path / "roads", params={"replacement_fuel": "GR2"},
                  inputs={"in": str(landscape)})
    fuel = kit.read_tif(tmp_path / "roads" / "fuel_model_fbfm40.tif")
    assert s["cells_changed"] > 0 and not np.isin(fuel, [91]).any()
    assert (fuel == 98).sum() == 40 * 60                   # the lake is untouched


def test_wind_directions_rotate_from_true_to_grid_north():
    # west of EPSG:5070's central meridian (96 W), true north points east of grid north
    assert 2 < kit.grid_convergence_deg(-118.57, 34.55, "EPSG:5070") < 15
    assert abs(kit.grid_convergence_deg(-96.0, 34.55, "EPSG:5070")) < 0.01


def test_ignition_comes_from_the_case_is_reprojected_and_timed_from_t0(tmp_path):
    raw = tmp_path / "ign_raw"
    s = run_block("case_ignition", raw, params={"which": "reported"})
    assert s["time_min"] == 30.0
    run_block("reproject", tmp_path / "ign", inputs={"in": str(raw)})
    fc = json.loads((tmp_path / "ign" / "ignition.geojson").read_text())
    assert fc["crs"] == "EPSG:5070" and abs(fc["features"][0]["geometry"]["coordinates"][0]) > 1e5


def test_chain_elmfire_spreads_downwind_and_is_scored(tmp_path, landscape):
    eb = pytest.importorskip("elmfire")
    roads = tmp_path / "roads"
    run_block("roads_override", roads, params={"replacement_fuel": "GR2"}, inputs={"in": str(landscape)})
    run_block("case_ignition", tmp_path / "ign_raw", params={"which": "reported"})
    run_block("reproject", tmp_path / "ign", inputs={"in": str(tmp_path / "ign_raw")})
    run_block("fixed_moisture", tmp_path / "moist", params={"dead_1h": 0.04})
    # station-style wind: uniform, hourly, a Santa Ana from the NE (40 deg, grid north)
    wx = tmp_path / "wx"
    wx.mkdir()
    hours = [{"time_utc": f"2025-01-22T{18 + h:02d}:00:00Z", "wind_speed_10m": 9.0,
              "wind_from_direction": 40.0} for h in range(6)]
    (wx / "wind_series.json").write_text(json.dumps({"station": "TEST", "hours": hours}))

    run_dir = tmp_path / "run"
    run_dir.mkdir()
    (run_dir / "run.json").write_text(json.dumps({
        "model": "elmfire", "case": CASE,
        "params": {"spread_adjustment": 1.5, "duration_min": 180, "band_duration_min": 60},
        "inputs": {"landscape": str(roads), "weather": str(wx), "moisture": str(tmp_path / "moist"),
                   "ignition": str(tmp_path / "ign")}}))
    summary = eb.execute(run_dir, lambda *_: None, root=Path("/"))
    pred = run_dir / "prediction"
    assert conventions.check_dir(pred, CASE) == []
    assert summary["burned_area_ha"] > 10

    assert summary["stop_time_min"] > 180    # started at the ignition's time (t0 + 30 min)

    # a NE wind pushes the fire SW of the ignition
    with __import__("rasterio").open(pred / "time_of_arrival.tif") as src:
        toa, t = src.read(1), src.transform
    rows, cols = np.nonzero(np.isfinite(toa))
    x, y = t * (cols.mean(), rows.mean())
    ix, iy = json.loads((tmp_path / "ign" / "ignition.geojson").read_text())["features"][0]["geometry"]["coordinates"]
    assert x < ix and y < iy

    # scored against a reference that covers the burned area: perfect recall, IoU in (0, 1]
    ref = tmp_path / "ref.geojson"
    lat, lon = IGNITION
    ref.write_text(json.dumps({"type": "FeatureCollection", "features": [{"type": "Feature", "properties": {},
        "geometry": {"type": "Polygon", "coordinates": [[[lon - 0.05, lat - 0.05], [lon + 0.01, lat - 0.05],
                     [lon + 0.01, lat + 0.01], [lon - 0.05, lat + 0.01], [lon - 0.05, lat - 0.05]]]}}]}))
    run_block("final_perimeter", tmp_path / "reference", inputs={"file": str(ref)})
    score_in = {"prediction": str(pred), "reference": str(tmp_path / "reference")}
    iou = run_block("iou", tmp_path / "iou", inputs=score_in)
    bias = run_block("area_bias", tmp_path / "bias", inputs=score_in)
    assert 0 < iou["iou"] <= 1
    assert iou["intersection_cells"] == summary["burned_cells"]
    assert bias["predicted_ha"] == summary["burned_area_ha"] and bias["area_bias"] < 0


def test_a_fire_without_what_a_block_needs_is_unavailable_not_an_error(tmp_path):
    with pytest.raises(kit.Unavailable, match="no 'ngfs' ignition"):
        runner.execute({"block": "case_ignition", "case": CASE, "params": {"which": "ngfs"},
                    "out_dir": str(tmp_path / "ngfs")}, lambda *_: None)
    assert "unavailable" in json.loads((tmp_path / "ngfs" / "provenance.json").read_text())
    with pytest.raises(kit.Unavailable, match="no reference"):
        runner.execute({"block": "final_perimeter", "case": CASE, "params": {}, "inputs": {},
                    "out_dir": str(tmp_path / "ref")}, lambda *_: None)


def test_scores_are_taken_at_the_reference_observation_time(tmp_path):
    """A perimeter observed 60 min after t0 is compared with what the model burned by minute 60."""
    transform, shape = conventions.case_grid(CASE)
    pred, ref = tmp_path / "pred", tmp_path / "ref"
    pred.mkdir(), ref.mkdir()
    toa = np.full(shape, np.nan, "float32")
    toa[0:10, 0:10] = 30                                   # burned by minute 30
    toa[10:20, 0:10] = 90                                  # burned at minute 90, after the observation
    kit.write_tif(pred / "time_of_arrival.tif", toa, transform, CASE["crs"])
    (pred / "summary.json").write_text(json.dumps({"stop_time_min": 180}))
    burned = np.zeros(shape, "uint8")
    burned[0:10, 0:10] = 1
    kit.write_tif(ref / "burned.tif", burned, transform, CASE["crs"])
    inputs = {"prediction": str(pred), "reference": str(ref)}

    def score(observed, stop=180):
        (pred / "summary.json").write_text(json.dumps({"stop_time_min": stop}))
        case = {**CASE, "reference": {"observed_utc": observed}} if observed else CASE
        return __import__("iou").run({"case": case, "inputs": inputs, "out_dir": str(tmp_path / "s")}, None)

    assert score("2025-01-22T19:53:00Z") == {"iou": 1.0, "intersection_cells": 100, "union_cells": 100,
                                             "scored_at_min": 60.0}
    assert score(None)["iou"] == 0.5                       # no observation time: everything burned
    with pytest.raises(kit.Unavailable, match="longer duration_min"):
        score("2025-01-22T23:53:00Z")                      # observed at 300 min, the run stopped at 180


def _read_png(path):
    """Decode the quick look's PNG (8-bit RGB, filter 0: what quicklook.png_bytes writes)."""
    import struct
    import zlib
    b = Path(path).read_bytes()
    assert b[:8] == b"\x89PNG\r\n\x1a\n"
    w, h = struct.unpack(">II", b[16:24])
    i, idat = 8, b""
    while i < len(b):
        n = struct.unpack(">I", b[i:i + 4])[0]
        tag, data = b[i + 4:i + 8], b[i + 8:i + 8 + n]
        assert zlib.crc32(tag + data) == struct.unpack(">I", b[i + 8 + n:i + 12 + n])[0], tag
        idat += data if tag == b"IDAT" else b""
        i += 12 + n
    rows = np.frombuffer(zlib.decompress(idat), np.uint8).reshape(h, 1 + w * 3)
    return rows[:, 1:].reshape(h, w, 3)


def test_quick_looks_show_each_step_and_change_no_data(tmp_path, landscape):
    import quicklook
    roads = tmp_path / "roads"
    run_block("roads_override", roads, params={"replacement_fuel": "GR2"}, inputs={"in": str(landscape)})
    img = _read_png(roads / "quicklook.png")
    assert max(img.shape[:2]) <= quicklook.MAX_PX
    assert ((img == (230, 0, 230)).all(axis=2)).any()                  # the changed road cells
    assert ((img == (0, 0, 0)).all(axis=2)).any()                      # the ignition mark
    md = (roads / "quicklook.md").read_text()
    assert "grass (GR)" in md and "water (NB8)" in md and "GR2 (102)" in md

    run_block("case_ignition", tmp_path / "ign_raw", params={"which": "reported"})
    run_block("reproject", tmp_path / "ign", inputs={"in": str(tmp_path / "ign_raw")})
    md = (tmp_path / "ign" / "quicklook.md").read_text()                # carried through the reproject
    assert "openstreetmap.org" in md and "geojson.io" in md and "+30.0 min" in md

    import station_wind
    hours = [{"time_utc": f"2025-01-22T{18 + h:02d}:00:00Z", "wind_speed_10m": 2.0 * h,
              "wind_from_direction": 40.0, "gust_10m": None if h else 3.0, "reports": 1} for h in range(6)]
    md = station_wind._quicklook_md(hours, CASE, "KXYZ", "Test Field", 34.6, -118.5, 12.0, 3.1)
    assert md.count("| ↙ |") == 6 and "▁" in md and "█" in md          # NE wind blows toward the SW

    lat, lon = IGNITION
    ref = tmp_path / "ref.geojson"
    ref.write_text(json.dumps({"type": "FeatureCollection", "features": [{"type": "Feature", "properties": {},
        "geometry": {"type": "Polygon", "coordinates": [[[lon - 0.01, lat - 0.01], [lon + 0.01, lat - 0.01],
                     [lon + 0.01, lat + 0.01], [lon - 0.01, lat + 0.01], [lon - 0.01, lat - 0.01]]]}}]}))
    case = {**CASE, "reference": {"observed_utc": "2025-01-22T20:00:00Z", "source": "test"}}
    runner.execute({"block": "final_perimeter", "case": case, "out_dir": str(tmp_path / "reference"),
                    "inputs": {"file": str(ref)}}, lambda *_: None)
    img = _read_png(tmp_path / "reference" / "quicklook.png")
    assert ((img == (220, 70, 40)).all(axis=2)).any() and (img[0] == 120).all()   # burned, domain edge

    # a broken quick look is logged, never fatal
    said = []
    quicklook.guarded(said.append, lambda: 1 / 0)
    assert said and "ZeroDivisionError" in said[0]


class _FakeLFPS:
    """Stands in for the LANDFIRE Product Service: remembers what was asked for and
    returns one multiband GeoTIFF (named bands) covering the case domain."""
    def __init__(self, tif: bytes):
        self.tif, self.asked = tif, None

    def get(self, url, params=None, timeout=None):
        import io
        import zipfile
        from types import SimpleNamespace
        if url.endswith("/submit"):
            self.asked = params
            return SimpleNamespace(status_code=200, headers={"content-type": "application/json"},
                                   json=lambda: {"jobId": "job1"}, text="")
        if url.endswith("/status"):
            return SimpleNamespace(json=lambda: {"status": "Succeeded", "outputFile": "https://lfps/out.zip"})
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            z.writestr("job1.tif", self.tif)
        return SimpleNamespace(content=buf.getvalue())


def _lfps_tif(tmp_path, products):
    """A multiband tif in EPSG:5070 a little larger than the case grid, one band per product."""
    import rasterio
    from rasterio.transform import from_origin
    grid, shape = conventions.case_grid(CASE)
    h, w = shape[0] + 40, shape[1] + 40
    values = {"FBFM40": 142, "FBFM13": 4, "CC": 40, "CH": 100, "CBH": 20, "CBD": 10, "Elev": 500}
    path = tmp_path / "lfps.tif"
    with rasterio.open(path, "w", driver="GTiff", height=h, width=w, count=len(products), dtype="int16",
                       crs="EPSG:5070", transform=from_origin(grid.c - 600, grid.f + 600, 30, 30),
                       nodata=-9999) as dst:
        for i, p in enumerate(products, 1):
            code = p.split("_")[1]
            band = np.full((h, w), values[code], "int16")
            if code.startswith("FBFM"):
                band[:, w // 2:w // 2 + 3] = 91                # a road down the middle
            dst.write(band, i)
            dst.set_band_description(i, p)
    return path.read_bytes()


def test_landfire_seasonal_fbfm40_and_fbfm13(tmp_path, monkeypatch):
    import landfire
    layers = ["fbfm40", "fbfm13", "cc", "ch", "cbh", "cbd", "elevation"]
    products = [landfire.lfps_product(l, "2025", "SU26") for l in layers]
    assert products[:2] == ["LF2025_FBFM40_SU26", "LF2025_FBFM13"]      # only FBFM40 is seasonal
    assert products[-1] == "LF2020_Elev"
    fake = _FakeLFPS(_lfps_tif(tmp_path, products))
    monkeypatch.setattr(landfire, "session", lambda: fake)
    monkeypatch.setenv("BENCH_LFPS_EMAIL", "test@example.org")

    out = tmp_path / "landfire"
    summary = run_block("landfire", out, version="2025", params={"season": "su26"},   # case-insensitive
                        selection={"layers": layers})
    assert fake.asked["Layer_List"] == ";".join(products)
    assert summary["season"] == "SU26"
    assert set(np.unique(kit.read_tif(out / "fuel_model_fbfm40.tif"))) == {91, 142}
    assert set(np.unique(kit.read_tif(out / "fuel_model_fbfm13.tif"))) == {91, 4}
    assert float(kit.read_tif(out / "canopy_cover.tif").max()) == pytest.approx(0.4)
    md = (out / "quicklook.md").read_text()
    assert "LF2025_FBFM40_SU26" in md and "shrub (SH)" in md and "shrub (FM4-7)" in md and "FM4 (4)" in md
    assert (out / "quicklook.png").exists()

    # the default is unchanged: the regular release, no FBFM13
    assert landfire.lfps_product("fbfm40", "2024") == "LF2024_FBFM40"
    with pytest.raises(ValueError, match="seasonal code"):
        landfire.check_season("summer", layers)
    with pytest.raises(ValueError, match="don't include"):
        landfire.check_season("SU26", ["fbfm13", "elevation"])


class _FakeFEMS:
    """Stands in for FEMS's GraphQL API: two RAWS near the case, the nearest with no recent
    output (it should be skipped), the other with hourly NFDRS output around t0."""
    def __init__(self):
        lat, lon = IGNITION
        self.stations = [
            {"station_id": 1, "station_name": "NEAR BUT SILENT", "latitude": 34.56, "longitude": -118.58,
             "elevation": 500, "fuel_models": [{"fuel_model": "Y"}]},
            {"station_id": 2, "station_name": "FARTHER", "latitude": 34.60, "longitude": -118.60,
             "elevation": 600, "fuel_models": [{"fuel_model": "Y"}, {"fuel_model": "V"}]},
            {"station_id": 3, "station_name": "NO FUEL MODEL Y", "latitude": lat, "longitude": lon,
             "elevation": 600, "fuel_models": [{"fuel_model": "V"}]}]

    def post(self, url, json=None, timeout=None):
        from types import SimpleNamespace
        q, v = json["query"], json.get("variables") or {}
        if "stationMetaData" in q:
            data = {"stationMetaData": {"data": self.stations}}
        else:
            rows = []
            if v["sid"] == "1":       # last output a day before t0: stale
                rows = [self._row("2025-01-21T18:00:00Z", 9.0)]
            elif v["sid"] == "2":     # hourly 15:00 .. 21:00 UTC; t0 is 18:53
                rows = [self._row(f"2025-01-22T{h:02d}:00:00Z", 10.0 - h / 4) for h in range(15, 22)]
                rows.append({**self._row("2025-01-22T18:00:00Z", 1.0), "nfdr_type": "F"})   # a forecast: ignored
            data = {"nfdrsObs": {"data": rows}}
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"data": data})

    @staticmethod
    def _row(when, one_hr):
        return {"observation_time": when, "nfdr_type": "O", "quality_code": 0, "fuel_model": "Y",
                "one_hr_tl_fuel_moisture": one_hr, "ten_hr_tl_fuel_moisture": 8.0, "hun_hr_tl_fuel_moisture": 10.0,
                "herbaceous_lfi_fuel_moisture": 30.0, "woody_lfi_fuel_moisture": 60.0}


def test_fems_moisture_takes_the_last_output_before_t0_from_the_nearest_station_with_one(tmp_path, monkeypatch):
    import fems_moisture
    fake = _FakeFEMS()
    monkeypatch.setattr(fems_moisture, "session", lambda: fake)
    out = tmp_path / "moisture"
    summary = run_block("fems_moisture", out, params={"fuel_model": "Y", "station": "", "max_km": 60.0})
    moist = json.loads((out / "fuel_moisture.json").read_text())
    # station 1 is skipped (stale), station 3 has no fuel model Y; 18:00 is the last hour <= t0 (18:53)
    assert summary["station"].startswith("2 FARTHER") and summary["output_utc"] == "2025-01-22T18:00:00Z"
    assert moist == {"dead_1h": 0.055, "dead_10h": 0.08, "dead_100h": 0.1, "live_herbaceous": 0.3, "live_woody": 0.6}
    meta = json.loads((out / "fems_station.json").read_text())
    assert all(h["time_utc"] <= "2025-01-22T18:53" for h in meta["hours_before_t0"])   # nothing after t0
    assert "FARTHER" in (out / "quicklook.md").read_text()

    fake.stations = fake.stations[:1]            # only the silent station: unavailable, not an error
    with pytest.raises(kit.Unavailable, match="no FEMS RAWS"):
        runner.execute({"block": "fems_moisture", "case": CASE, "out_dir": str(tmp_path / "none"),
                        "params": {"fuel_model": "Y", "station": "", "max_km": 60.0}}, lambda *_: None)
