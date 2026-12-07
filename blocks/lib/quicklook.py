"""Quick looks: a small picture and a few lines of text per artifact, for the Dagster UI.

A block calls `save(out, md=..., rgb=...)`; that writes `quicklook.png` and/or
`quicklook.md` into its artifact, and the workflow file attaches them to the step's
materialization. Pure numpy + zlib (no matplotlib, nothing to add to an image), well
under a second, ~100 KB at most. No text in the picture: the legend is markdown, with
colour swatches as tiny inline PNGs.

Not part of any block's identity (src/bench/wstc.py NOT_IN_IDENTITY): changing how
things are drawn never rebuilds data.
"""
from __future__ import annotations

import base64
import json
import math
import struct
import urllib.parse
import zlib
from pathlib import Path

import numpy as np

MAX_PX = 420                                  # longest side of a quick look, in pixels

# ----------------------------------------------------------------------------- PNG
def png_bytes(rgb: np.ndarray) -> bytes:
    """(rows, cols, 3) uint8 -> PNG bytes (8-bit RGB, no filtering, zlib level 9)."""
    rgb = np.ascontiguousarray(rgb, dtype=np.uint8)
    h, w, _ = rgb.shape

    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data))
    rows = np.hstack([np.zeros((h, 1), np.uint8), rgb.reshape(h, w * 3)])   # filter byte 0 per row
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(rows.tobytes(), 9)) + chunk(b"IEND", b""))


def img_md(png: bytes, alt: str = "") -> str:
    return f"![{alt}](data:image/png;base64,{base64.b64encode(png).decode()})"


def swatch(color) -> str:
    """A 12 x 12 colour square, inline in markdown."""
    return img_md(png_bytes(np.full((12, 12, 3), color, np.uint8)), "")


# ----------------------------------------------------------------------------- grids
def step_for(shape) -> int:
    """Take every k-th cell so the longest side is at most MAX_PX."""
    return max(1, math.ceil(max(shape) / MAX_PX))


def thin(a: np.ndarray, k: int) -> np.ndarray:
    """Every k-th cell (right for categories: no invented values)."""
    return a[::k, ::k]


def any_pool(mask: np.ndarray, k: int) -> np.ndarray:
    """A k x k block is on if any cell in it is (small fires don't vanish when thinned)."""
    if k == 1:
        return mask.astype(bool)
    h, w = math.ceil(mask.shape[0] / k) * k, math.ceil(mask.shape[1] / k) * k
    pad = np.zeros((h, w), bool)
    pad[:mask.shape[0], :mask.shape[1]] = mask
    return pad.reshape(h // k, k, w // k, k).any(axis=(1, 3))[:math.ceil(mask.shape[0] / k), :math.ceil(mask.shape[1] / k)]


def outline(mask: np.ndarray) -> np.ndarray:
    """Cells of `mask` that touch a cell outside it."""
    m = mask.astype(bool)
    p = np.pad(m, 1)
    inner = p[:-2, 1:-1] & p[2:, 1:-1] & p[1:-1, :-2] & p[1:-1, 2:]
    return m & ~inner


def mark(rgb: np.ndarray, rc, color=(0, 0, 0), halo=(255, 255, 255), r: int = 4) -> None:
    """A plus sign at (row, col), with a light halo so it shows on any colour."""
    row, col = rc
    h, w, _ = rgb.shape
    for dr, dc, c in [(d, o, halo) for d in range(-r - 1, r + 2) for o in (-1, 1)] + \
                     [(o, d, halo) for d in range(-r - 1, r + 2) for o in (-1, 1)] + \
                     [(d, 0, color) for d in range(-r, r + 1)] + [(0, d, color) for d in range(-r, r + 1)]:
        y, x = row + dr, col + dc
        if 0 <= y < h and 0 <= x < w:
            rgb[y, x] = c


def ignition_cells(case: dict, transform, k: int = 1) -> dict[str, tuple[int, int]]:
    """{name: (row, col)} of the case's ignition points on the (thinned) case grid."""
    from rasterio.warp import transform as warp
    pts = case.get("ignitions") or {}
    if not pts:
        return {}
    names = list(pts)
    xs, ys = warp("EPSG:4326", case["crs"], [float(pts[n]["lon"]) for n in names],
                  [float(pts[n]["lat"]) for n in names])
    inv = ~transform
    out = {}
    for n, x, y in zip(names, xs, ys):
        c, r = inv * (x, y)
        out[n] = (int(r) // k, int(c) // k)
    return out


# ----------------------------------------------------------------------------- fuels
# non-burnable codes, the same in LANDFIRE's FBFM40 and FBFM13
NONBURNABLE_GROUPS = [
    ("urban / roads (NB1)", [91], (130, 130, 130)),
    ("agriculture (NB3)", [93], (225, 200, 220)),
    ("water (NB8)", [98], (70, 130, 200)),
    ("snow / ice (NB2)", [92], (250, 250, 255)),
    ("barren (NB9)", [99], (195, 190, 180)),
]
# Scott & Burgan (2005) FBFM40 families, coloured roughly like the LANDFIRE map
FUEL_GROUPS = [   # (name, code range, colour)
    ("grass (GR)", range(101, 110), (240, 220, 120)),
    ("grass-shrub (GS)", range(121, 125), (205, 200, 110)),
    ("shrub (SH)", range(141, 150), (200, 140, 70)),
    ("timber understory (TU)", range(161, 166), (110, 170, 90)),
    ("timber litter (TL)", range(181, 190), (40, 110, 60)),
    ("slash-blowdown (SB)", range(201, 205), (150, 60, 50)),
] + NONBURNABLE_GROUPS
# Anderson (1982) FBFM13 groups, in the same colours as their FBFM40 counterparts
FBFM13_GROUPS = [
    ("grass (FM1-3)", range(1, 4), (240, 220, 120)),
    ("shrub (FM4-7)", range(4, 8), (200, 140, 70)),
    ("timber litter (FM8-10)", range(8, 11), (40, 110, 60)),
    ("slash (FM11-13)", range(11, 14), (150, 60, 50)),
] + NONBURNABLE_GROUPS
OTHER = (255, 0, 255)
FAMILY = {90: "NB", 100: "GR", 120: "GS", 140: "SH", 160: "TU", 180: "TL", 200: "SB"}


def fuel_name(code: int) -> str:
    """FBFM40 short name (GR2, NB1) or, below 91, the FBFM13 model (FM4)."""
    if code < 90:
        return f"FM{code}"
    base = max(b for b in FAMILY if b < code) if code > 90 else 90
    return f"{FAMILY[base]}{code - base}"


def fuel_rgb(fuel: np.ndarray, groups=FUEL_GROUPS) -> np.ndarray:
    lut = np.zeros((256, 3), np.uint8)
    lut[:] = OTHER
    for _, codes, color in groups:
        lut[list(codes)] = color
    return lut[np.clip(fuel.astype(int), 0, 255)]


def fuel_legend(fuel: np.ndarray, top: int = 6, groups=FUEL_GROUPS) -> str:
    """Markdown: each fuel group's share of the domain, then the most common fuel models."""
    codes, counts = np.unique(fuel.astype(int), return_counts=True)
    total = counts.sum()
    share = dict(zip(codes.tolist(), (counts / total * 100).tolist()))
    rows = ["| | fuel group | % of domain |", "|---|---|---|"]
    for name, cs, color in groups:
        pct = sum(share.get(c, 0) for c in cs)
        if pct >= 0.05:
            rows.append(f"| {swatch(color)} | {name} | {pct:.1f} |")
    known = {c for _, cs, _ in groups for c in cs}
    other = sum(p for c, p in share.items() if c not in known)
    if other >= 0.05:
        rows.append(f"| {swatch(OTHER)} | other codes | {other:.1f} |")
    order = sorted(share.items(), key=lambda kv: -kv[1])[:top]
    models = ", ".join(f"{fuel_name(c)} ({c}) {p:.0f}%" for c, p in order)
    return "\n".join(rows) + f"\n\nMost common fuel models: {models}"


# ----------------------------------------------------------------------------- maps
def map_link(features: list[dict], label: str = "open on a map") -> str:
    """A geojson.io link showing these WGS84 GeoJSON features (nothing uploaded anywhere:
    the data is in the link)."""
    fc = {"type": "FeatureCollection", "features": features}
    data = urllib.parse.quote(json.dumps(fc, separators=(",", ":")))
    return f"[{label}](https://geojson.io/#data=data:application/json,{data})"


def osm_link(lat: float, lon: float, zoom: int = 13) -> str:
    return (f"[OpenStreetMap](https://www.openstreetmap.org/?mlat={lat:.5f}&mlon={lon:.5f}"
            f"#map={zoom}/{lat:.5f}/{lon:.5f})")


def domain_features(case: dict) -> list[dict]:
    """The case domain (a rectangle) and its ignition points, as WGS84 GeoJSON features."""
    w, s, e, n = case["domain_wgs84"]
    feats = [{"type": "Feature", "properties": {"name": "domain", "fill-opacity": 0.05},
              "geometry": {"type": "Polygon", "coordinates": [[[w, s], [e, s], [e, n], [w, n], [w, s]]]}}]
    for name, p in (case.get("ignitions") or {}).items():
        feats.append({"type": "Feature", "properties": {"name": f"ignition: {name}", "time_utc": p.get("time_utc")},
                      "geometry": {"type": "Point", "coordinates": [p["lon"], p["lat"]]}})
    return feats


# ----------------------------------------------------------------------------- wind
ARROWS = "↑↗→↘↓↙←↖"
BARS = "▁▂▃▄▅▆▇█"


def toward_arrow(from_deg: float) -> str:
    """The arrow pointing where the wind blows to (it is reported as where it comes from)."""
    return ARROWS[round(((from_deg + 180) % 360) / 45) % 8]


def bar(v: float, vmax: float) -> str:
    return BARS[min(7, int(v / vmax * 8))] if vmax > 0 else BARS[0]


# ----------------------------------------------------------------------------- whole quick looks
def fuel_map(fuel: np.ndarray, case: dict, transform, highlight: np.ndarray | None = None,
             highlight_color=(230, 0, 230), groups=FUEL_GROUPS) -> np.ndarray:
    """The fuel grid coloured by group, thinned to MAX_PX, ignition points marked;
    `highlight` cells (e.g. what a method changed) drawn on top, never thinned away."""
    k = step_for(fuel.shape)
    rgb = fuel_rgb(thin(fuel, k), groups)
    if highlight is not None:
        hl = any_pool(highlight, k)[:rgb.shape[0], :rgb.shape[1]]
        rgb[hl] = highlight_color
    for rc in ignition_cells(case, transform, k).values():
        mark(rgb, rc)
    return rgb


# ----------------------------------------------------------------------------- output
def save(out: Path, md: str | None = None, rgb: np.ndarray | None = None) -> None:
    """Write the artifact's quick look (quicklook.png, quicklook.md)."""
    out = Path(out)
    if rgb is not None:
        (out / "quicklook.png").write_bytes(png_bytes(rgb))
    if md:
        (out / "quicklook.md").write_text(md)


def guarded(log, make) -> None:
    """Run `make()` (which calls save); a quick look that fails is logged, never fatal."""
    try:
        make()
    except Exception as e:                    # noqa: BLE001  (a picture must never fail a step)
        log(f"quick look skipped: {type(e).__name__}: {e}")
