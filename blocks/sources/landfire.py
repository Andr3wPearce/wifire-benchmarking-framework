"""landfire: LANDFIRE fuels, canopy and elevation for the case domain (landscape slot).

Asks the LANDFIRE Product Service (LFPS) to clip and project the layers on its side,
then puts every layer on the case grid and converts LANDFIRE's scaled integers to SI.

Fuels: FBFM40 (`fbfm40`) and/or FBFM13 (`fbfm13`) from the workflow's LANDFIRE release
(`version`). `params.season` swaps FBFM40 for LANDFIRE's seasonal FBFM40 (an LFPS code
such as SU26, listed at https://lfps.usgs.gov/api/products, theme "Seasonal Fuels");
it is still FBFM40 codes, so it lands in fuel_model_fbfm40.tif and every model reads it
unchanged. LANDFIRE publishes canopy layers only for the regular release, so a seasonal
run pairs seasonal fuel models with that release's canopy.

LFPS needs an email address: the run passes it as BENCH_LFPS_EMAIL (a run tag, never
stored in code).
"""
from __future__ import annotations

import io
import json
import os
import re
import shutil
import time
import zipfile
from pathlib import Path

import numpy as np

from blockkit import case_grid, read_tif, write_tif
from http_session import session
from quicklook import FBFM13_GROUPS, FUEL_GROUPS, domain_features, fuel_legend, fuel_map, guarded, map_link, save

FUEL_GROUPS_BY_LAYER = {"fbfm40": FUEL_GROUPS, "fbfm13": FBFM13_GROUPS}

LFPS = "https://lfps.usgs.gov/api/job"
# our layer name -> (LFPS product suffix, canonical file, scale to SI, dtype)
LANDFIRE_LAYERS = {
    "fbfm40":    ("FBFM40", "fuel_model_fbfm40", None, "int16"),
    "fbfm13":    ("FBFM13", "fuel_model_fbfm13", None, "int16"),
    "cc":        ("CC", "canopy_cover", 0.01, "float32"),           # %        -> fraction
    "ch":        ("CH", "canopy_height", 0.1, "float32"),           # m x 10   -> m
    "cbh":       ("CBH", "canopy_base_height", 0.1, "float32"),     # m x 10   -> m
    "cbd":       ("CBD", "canopy_bulk_density", 0.01, "float32"),   # kg/m3 x 100 -> kg/m3
    "elevation": ("Elev", "elevation", 1.0, "float32"),             # m
}
# topography isn't remapped every year; LANDFIRE's current elevation product is LF 2020
LANDFIRE_TOPO_VERSION = "2020"
NONBURNABLE_FILL = 99   # NB9 (bare ground) where LANDFIRE has no fuel value (FBFM40 and FBFM13 alike)
FUEL_LAYERS = {"fbfm40", "fbfm13"}           # categorical: nearest neighbour, never scaled
SEASONAL_LAYERS = {"fbfm40"}                 # what LANDFIRE publishes seasonally
SEASON_CODE = re.compile(r"^[A-Z]{2}\d{2}$")   # e.g. SU26: season letters + two-digit year


def lfps_product(layer: str, version: str, season: str = "") -> str:
    """'fbfm40', '2024' -> 'LF2024_FBFM40'; with season 'SU26' -> 'LF2025_FBFM40_SU26'
    (elevation always from LF 2020)."""
    suffix = LANDFIRE_LAYERS[layer][0]
    if season and layer in SEASONAL_LAYERS:
        suffix += f"_{season}"
    return f"LF{LANDFIRE_TOPO_VERSION if layer == 'elevation' else version}_{suffix}"


def check_season(season: str, layers: list[str]) -> str:
    """The season code, normalised; a mistake here is an error before LFPS is asked."""
    season = (season or "").strip().upper()
    if not season:
        return ""
    if not SEASON_CODE.match(season):
        raise ValueError(f"landfire: season {season!r} is not an LFPS seasonal code like SU26 "
                         "(see https://lfps.usgs.gov/api/products, theme 'Seasonal Fuels')")
    if not SEASONAL_LAYERS & set(layers):
        raise ValueError(f"landfire: season {season} applies to {sorted(SEASONAL_LAYERS)}, "
                         f"which this workflow's layers {layers} don't include")
    return season


def _quicklook_md(out: Path, case: dict, fuels: dict[str, np.ndarray], shape, products: list[str]) -> str:
    """Fuel groups and models (each fuel layer), the other layers' ranges, the domain on a map."""
    rows = ["| layer | min | median | max |", "|---|---|---|---|"]
    for tif in sorted(out.glob("*.tif")):
        if tif.stem.startswith("fuel_model_"):
            continue
        a = np.asarray(read_tif(tif), dtype="float64")
        a = a[np.isfinite(a)]
        if a.size:
            rows.append(f"| {tif.stem} | {a.min():.4g} | {np.median(a):.4g} | {a.max():.4g} |")
    legends = "\n\n".join(f"**{layer.upper()}**\n\n{fuel_legend(a, groups=FUEL_GROUPS_BY_LAYER[layer])}"
                            for layer, a in fuels.items())
    shown = next(iter(fuels)).upper()
    return (f"**Fuels** ({shown} on the map) on the case grid ({shape[0]} x {shape[1]} cells, "
            f"{case['resolution_m']} m). + marks the ignition points. LANDFIRE products: "
            f"{', '.join(products)}.\n\n{legends}\n\n" + "\n".join(rows)
            + "\n\n" + map_link(domain_features(case), "domain and ignition points on a map"))


def run(step: dict, log) -> dict:
    """Download the case domain from LFPS, put every layer on the case grid in SI units."""
    import rasterio
    from rasterio.warp import Resampling, reproject

    case, out = step["case"], Path(step["out_dir"])
    version = str(step.get("version") or "2024")
    layers = step.get("selection", {}).get("layers") or [l for l in LANDFIRE_LAYERS if l != "fbfm13"]
    unknown = sorted(set(layers) - set(LANDFIRE_LAYERS))
    if unknown:
        raise ValueError(f"landfire: unknown layers {unknown} (known: {sorted(LANDFIRE_LAYERS)})")
    season = check_season((step.get("params") or {}).get("season", ""), layers)
    email = os.environ.get("BENCH_LFPS_EMAIL")
    if not email:
        raise RuntimeError("LANDFIRE's API needs an email address: set BENCH_LFPS_EMAIL "
                           "(the notebook passes it as launch config)")
    products = [lfps_product(l, version, season) for l in layers]
    w, s, e, n = case["domain_wgs84"]
    pad = 0.01                                   # ~1 km so reprojection never runs off the edge
    aoi = f"{w - pad} {s - pad} {e + pad} {n + pad}"
    http = session()
    t_start = time.time()
    r = http.get(f"{LFPS}/submit", params={
        "Email": email, "Layer_List": ";".join(products), "Area_of_Interest": aoi,
        "Output_Projection": case["crs"].split(":")[-1], "Resample_Resolution": case["resolution_m"]},
        timeout=60)
    body = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
    if r.status_code != 200 or "jobId" not in body:
        raise RuntimeError(f"LFPS submit failed ({r.status_code}): {r.text[:500]}")
    job = body["jobId"]
    log(f"LFPS job {job}: {';'.join(products)} over {aoi}")
    status, last = "", ""
    while time.time() - t_start < 45 * 60:
        st = http.get(f"{LFPS}/status", params={"JobId": job}, timeout=60).json()
        status = st.get("status", "")
        if status != last:
            log(f"LFPS job {job}: {status}")
            last = status
        if "Succeeded" in status:
            break
        if "Failed" in status or "Cancel" in status:
            raise RuntimeError(f"LFPS job {job} {status}: {json.dumps(st)[:800]}")
        time.sleep(10)
    else:
        raise TimeoutError(f"LFPS job {job} still '{status}' after 45 min")
    url = st["outputFile"]
    z = zipfile.ZipFile(io.BytesIO(http.get(url, timeout=600).content))
    tif = next(n for n in z.namelist() if n.lower().endswith(".tif"))
    raw = out / "_lfps"
    raw.mkdir(parents=True, exist_ok=True)
    (raw / "lfps.tif").write_bytes(z.read(tif))

    transform, shape = case_grid(case)
    notes = {}
    with rasterio.open(raw / "lfps.tif") as src:
        if src.count != len(layers):
            raise RuntimeError(f"LFPS returned {src.count} bands for {len(layers)} layers")
        desc = [d or "" for d in src.descriptions]
        for i, layer in enumerate(layers):
            product = products[i]
            # trust band names over band order when LFPS labels them
            band = next((j + 1 for j, d in enumerate(desc) if d.upper() == product.upper()), i + 1)
            _, name, scale, dtype = LANDFIRE_LAYERS[layer]
            data = src.read(band).astype("float64")
            nod = src.nodatavals[band - 1]
            bad = ~np.isfinite(data) | (data < -1000) | ((data == nod) if nod is not None else False)
            data[bad] = np.nan
            dst = np.full(shape, np.nan)
            reproject(data, dst, src_transform=src.transform, src_crs=src.crs, src_nodata=np.nan,
                      dst_transform=transform, dst_crs=case["crs"], dst_nodata=np.nan,
                      resampling=Resampling.nearest if layer in FUEL_LAYERS else Resampling.bilinear)
            missing = int(np.isnan(dst).sum())
            if layer in FUEL_LAYERS:
                arr = np.where(np.isnan(dst), NONBURNABLE_FILL, dst).astype(dtype)
                if missing:
                    notes[f"{layer}_cells_filled_nonburnable"] = missing
            else:
                arr = (dst * scale).astype(dtype)
                if layer != "elevation":
                    arr = np.where(np.isnan(arr) | (arr < 0), 0.0, arr).astype(dtype)   # no canopy
                elif missing:
                    notes["elevation_cells_missing"] = missing
            write_tif(out / f"{name}.tif", arr, transform, case["crs"],
                      nodata=None if layer in FUEL_LAYERS else np.nan)
            notes[f"band_{product}"] = desc[band - 1] or f"band {band} (by order)"
    shutil.rmtree(raw)
    fuels = {l: np.asarray(read_tif(out / f"{LANDFIRE_LAYERS[l][1]}.tif"))
             for l in ("fbfm40", "fbfm13") if l in layers}          # FBFM40 first: it's what's mapped
    if fuels:
        first = next(iter(fuels))
        codes, counts = np.unique(fuels[first], return_counts=True)
        notes[f"top_{first}"] = str(sorted(zip(counts.tolist(), codes.tolist()), reverse=True)[:5])
        guarded(log, lambda: save(out, _quicklook_md(out, case, fuels, shape, products),
                                  fuel_map(fuels[first], case, transform, groups=FUEL_GROUPS_BY_LAYER[first])))
    return {"lfps_job": job, "products": products, "season": season or "none (regular release)",
            "grid": f"{shape[0]} x {shape[1]} cells", "download_s": round(time.time() - t_start), **notes}
