#!/usr/bin/env python3
# /// script
# requires-python = ">=3.9"
# dependencies = ["requests", "brotli", "requests-oauthlib", "fitdecode", "matplotlib"]
# ///
"""
Garmin Share-Image Generator — render a 9:16 social-media card for an activity.

Produces a 1080x1920 PNG: the activity's GPS route as a glowing, gradient-
colored line on a stylized dark background, a big headline distance, and a
grid of key stats (pace, time, avg HR, cadence, calories, elevation gain).

Designed after the share cards used by Strava / Coros / Garmin / Apple Fitness:
route is the hero, one large headline stat, then small-label/bold-value stats.

--------------------------------------------------------------------------------
USAGE
--------------------------------------------------------------------------------

    # Render from a Garmin activity ID (fetches stats + downloads the FIT track)
    python generate_share_image.py --activity-id 18000000001

    # Pick an accent palette and output directory
    python generate_share_image.py --activity-id 18000000001 \
        --palette cool --output-dir /tmp

    # Imperial units (miles, min/mi)
    python generate_share_image.py --activity-id 18000000001 --units imperial

    # Use a FIT file you already downloaded (skips the download)
    python generate_share_image.py --activity-id 18000000001 \
        --fit /tmp/18000000001_ACTIVITY.fit

    # Preview the design with synthetic data (no Garmin auth needed)
    python generate_share_image.py --demo

Auth is identical to garmin_cli.py: CLI flags > env vars > ~/.garmin_tokens/.
Run `python garmin_auth.py` first if you have no tokens.

Dependencies (also declared inline for `uv run`): requests, brotli,
requests-oauthlib, fitdecode, matplotlib.
"""

from __future__ import annotations

import argparse
import math
import os
import sys
import tempfile
from datetime import datetime
from pathlib import Path

import numpy as np

import matplotlib
matplotlib.use("Agg")  # headless rendering
import matplotlib.pyplot as plt
from matplotlib import font_manager
from matplotlib.collections import LineCollection
from matplotlib.colors import LinearSegmentedColormap, to_rgb
from matplotlib.lines import Line2D


# ── Design constants ───────────────────────────────────────────────────────

WIDTH, HEIGHT = 1080, 1920  # 9:16
DPI = 100

# Background gradient (dark, near-black with a faint blue cast)
BG_TOP = "#0C1018"
BG_BOTTOM = "#04060B"

WHITE = "#F5F7FA"
GRAY = "#8A93A6"   # secondary labels
DIM = "#4A5266"    # footer / hairlines

# Accent palettes — route gradient stops + glow + single accent.
# The palette is chosen at generation time via --palette.
PALETTES = {
    "sunset": {
        "stops": ["#FF2E97", "#FF6A3D", "#FFD23F"],
        "glow": "#FF6A3D",
        "accent": "#FFB037",
    },
    "cool": {
        "stops": ["#22D3EE", "#6366F1", "#A855F7"],
        "glow": "#6366F1",
        "accent": "#67E8F9",
    },
    "strava": {
        "stops": ["#FC4C02", "#FF7A33"],
        "glow": "#FC4C02",
        "accent": "#FF7A33",
    },
    "mono": {
        "stops": ["#9CA3AF", "#FFFFFF"],
        "glow": "#FFFFFF",
        "accent": "#FFFFFF",
    },
}


def pick_font(prefs: list[str]) -> str:
    """Return the first installed font family from prefs, else DejaVu Sans.

    Keeps the card looking good on machines that have nicer fonts (macOS,
    designer setups) while guaranteeing a working fallback everywhere
    (matplotlib always ships DejaVu Sans).
    """
    available = {f.name for f in font_manager.fontManager.ttflist}
    for name in prefs:
        if name in available:
            return name
    return "DejaVu Sans"


# Prefer condensed/grotesk faces for the big numbers; fall back gracefully.
DISPLAY_FONT = pick_font(
    ["DIN Condensed", "Oswald", "Bebas Neue", "Helvetica Neue",
     "Arial Narrow", "Roboto Condensed", "DejaVu Sans"]
)
LABEL_FONT = pick_font(
    ["Helvetica Neue", "Avenir Next", "Inter", "Roboto", "Arial", "DejaVu Sans"]
)


def spaced(text: str, gap: str = " ") -> str:
    """Insert a thin space between characters for a 'tracked' label look."""
    return gap.join(list(text))


# ── Formatting helpers ───────────────────────────────────────────────────────

def fmt_distance(meters: float, imperial: bool) -> tuple[str, str]:
    """Return (value_string, unit_label) for the headline distance."""
    if meters is None:
        return "—", "DISTANCE"
    if imperial:
        miles = meters / 1609.344
        return f"{miles:.2f}", "MILES"
    km = meters / 1000.0
    return f"{km:.2f}", "KILOMETERS"


def fmt_pace(speed_mps: float, imperial: bool) -> str:
    """Average pace from speed (m/s) as M:SS per km or mile."""
    if not speed_mps or speed_mps <= 0:
        return "—"
    sec_per_unit = (1609.344 if imperial else 1000.0) / speed_mps
    m = int(sec_per_unit // 60)
    s = int(round(sec_per_unit - m * 60))
    if s == 60:
        m, s = m + 1, 0
    return f"{m}:{s:02d}"


def fmt_duration(seconds: float) -> str:
    """Seconds → H:MM:SS (or M:SS if under an hour)."""
    if seconds is None:
        return "—"
    seconds = int(round(seconds))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m}:{s:02d}"


def fmt_int(value: float, suffix: str = "") -> str:
    if value is None:
        return "—"
    return f"{int(round(value))}{suffix}"


def fmt_date(start_time_local: str | None) -> str:
    """Parse Garmin 'YYYY-MM-DD HH:MM:SS' into a friendly label."""
    if not start_time_local:
        return ""
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S.%f", "%Y-%m-%dT%H:%M:%S"):
        try:
            dt = datetime.strptime(start_time_local, fmt)
            return dt.strftime("%b %d, %Y · %-I:%M %p")
        except (ValueError, TypeError):
            continue
    return start_time_local


# ── Garmin data acquisition ──────────────────────────────────────────────────

def make_client(cookie: str | None, csrf_token: str | None):
    """Resolve auth the same way garmin_cli.py does and return a GarminClient."""
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from garmin_cli import GarminClient  # noqa: E402

    cookie = cookie or os.environ.get("GARMIN_COOKIE")
    csrf_token = csrf_token or os.environ.get("GARMIN_CSRF_TOKEN")
    if cookie:
        return GarminClient(cookie=cookie, csrf_token=csrf_token)

    from garmin_auth import load_tokens  # noqa: E402
    tokens = load_tokens()
    if not tokens:
        print(
            "Error: No credentials found. Run `python garmin_auth.py`, or set "
            "GARMIN_COOKIE + GARMIN_CSRF_TOKEN, or pass --cookie/--csrf-token.",
            file=sys.stderr,
        )
        sys.exit(1)
    oauth1, oauth2 = tokens
    return GarminClient(oauth1_token=oauth1, oauth2_token=oauth2)


def _semicircles_to_deg(value: float) -> float:
    """FIT stores lat/lon in semicircles (int32). Convert to degrees.

    Some readers may already hand back degrees; only convert when the
    magnitude is clearly outside the valid degree range (±180).
    """
    if value is None:
        return None
    if abs(value) > 180:
        return value * (180.0 / 2**31)
    return float(value)


def parse_fit_track(fit_path: str) -> list[tuple[float, float]]:
    """Extract (lat, lon) trackpoints from a FIT file's 'record' messages."""
    import fitdecode

    points: list[tuple[float, float]] = []
    with fitdecode.FitReader(fit_path) as fit:
        for frame in fit:
            if not isinstance(frame, fitdecode.FitDataMessage):
                continue
            if frame.name != "record":
                continue
            lat = frame.get_value("position_lat", fallback=None)
            lon = frame.get_value("position_long", fallback=None)
            if lat is None or lon is None:
                continue
            dlat = _semicircles_to_deg(lat)
            dlon = _semicircles_to_deg(lon)
            if dlat is not None and dlon is not None:
                points.append((dlat, dlon))
    return points


def get_activity_data(args) -> tuple[dict, list[tuple[float, float]]]:
    """Return (stats_dict, track_points) for a real Garmin activity."""
    client = make_client(args.cookie, args.csrf_token)
    detail = client.get_activity(args.activity_id)

    summary = detail.get("summaryDTO", {}) or {}
    type_dto = detail.get("activityTypeDTO", {}) or {}
    name = (
        args.title
        or detail.get("activityName")
        or type_dto.get("typeKey", "Activity").replace("_", " ").title()
    )
    stats = {
        "name": name,
        "type_key": type_dto.get("typeKey", ""),
        "location": summary.get("locationName") or detail.get("locationName") or "",
        "start_time": summary.get("startTimeLocal") or detail.get("startTimeLocal"),
        "distance": summary.get("distance"),
        "duration": summary.get("movingDuration") or summary.get("duration"),
        "avg_speed": summary.get("averageSpeed"),
        "avg_hr": summary.get("averageHR"),
        "max_hr": summary.get("maxHR"),
        "cadence": summary.get("averageRunningCadenceInStepsPerMinute"),
        "calories": summary.get("calories"),
        "elev_gain": summary.get("elevationGain"),
    }

    fit_path = args.fit
    track: list[tuple[float, float]] = []
    has_poly = summary.get("hasPolyline", detail.get("hasPolyline", True))
    if not fit_path and has_poly is not False:
        tmpdir = tempfile.mkdtemp(prefix="garmin_share_")
        try:
            fit_path = client.download_activity(args.activity_id, output_dir=tmpdir)
        except Exception as e:  # indoor activity / no file — render stats only
            print(f"Note: could not download FIT ({e}); rendering without route.",
                  file=sys.stderr)
            fit_path = None
    if fit_path:
        track = parse_fit_track(fit_path)
        if not track:
            print("Note: FIT file has no GPS track; rendering without route.",
                  file=sys.stderr)
    return stats, track


def demo_data() -> tuple[dict, list[tuple[float, float]]]:
    """Synthetic activity for previewing the design without Garmin access."""
    rng = np.random.default_rng(7)
    t = np.linspace(0, 2 * math.pi, 700)
    radius = 0.013 + 0.004 * np.sin(3 * t) + 0.0022 * np.cos(5 * t + 1.0)
    lat0, lon0 = 37.4419, -122.1430
    lat = lat0 + radius * np.sin(t) * 0.72 + rng.normal(0, 0.00016, t.size)
    lon = lon0 + radius * np.cos(t) + rng.normal(0, 0.00016, t.size)
    track = list(zip(lat.tolist(), lon.tolist()))
    stats = {
        "name": "Morning Run",
        "type_key": "running",
        "location": "Palo Alto, California",
        "start_time": "2026-05-24 07:32:11",
        "distance": 12430.0,
        "duration": 4123.0,
        "avg_speed": 12430.0 / 4123.0,
        "avg_hr": 148,
        "max_hr": 172,
        "cadence": 164.0,
        "calories": 842,
        "elev_gain": 248.0,
    }
    return stats, track


# ── Rendering ────────────────────────────────────────────────────────────────

def _vertical_gradient(top: str, bottom: str, h: int = 320, w: int = 180) -> np.ndarray:
    """RGB array, row 0 = bottom (origin='lower')."""
    c_top = np.array(to_rgb(top))
    c_bot = np.array(to_rgb(bottom))
    f = np.linspace(0, 1, h)[:, None, None]  # 0 bottom → 1 top
    grad = c_bot[None, None, :] * (1 - f) + c_top[None, None, :] * f
    return np.repeat(grad, w, axis=1)


def _radial_glow(color: str, cx: float, cy: float, h: int = 320, w: int = 180,
                 radius: float = 0.55, strength: float = 0.45) -> np.ndarray:
    """RGBA glow centered at (cx, cy) in [0,1] coords (origin='lower')."""
    ys = np.linspace(0, 1, h)[:, None]
    xs = np.linspace(0, 1, w)[None, :]
    # elliptical: stretch vertically to suit the tall canvas
    d = np.sqrt((xs - cx) ** 2 + ((ys - cy) / 1.6) ** 2)
    alpha = np.clip(1 - d / radius, 0, 1) ** 2 * strength
    rgb = np.array(to_rgb(color))
    out = np.zeros((h, w, 4))
    out[..., :3] = rgb
    out[..., 3] = alpha
    return out


# ── Map basemap (Web-Mercator XYZ tiles) ─────────────────────────────────────

TILE = 256
# Dark, label-rich basemap (Strava-like). Free for reasonable personal use;
# attribution is rendered on the card. A User-Agent is required by the CDN.
TILE_URL = "https://{s}.basemaps.cartocdn.com/dark_all/{z}/{x}/{y}{r}.png"
TILE_SUBDOMAINS = "abcd"
TILE_UA = "garmin-share-image/1.0 (personal use; matplotlib)"
MAP_ATTRIBUTION = "© OpenStreetMap  © CARTO"


def _merc_px(lat: float, lon: float, z: int) -> tuple[float, float]:
    """Project lat/lon to global Web-Mercator pixel coords at zoom z.

    y increases southward (image convention). One tile = TILE logical px.
    """
    n = TILE * (2 ** z)
    x = (lon + 180.0) / 360.0 * n
    s = math.sin(math.radians(max(min(lat, 85.05), -85.05)))
    y = (0.5 - math.log((1 + s) / (1 - s)) / (4 * math.pi)) * n
    return x, y


def _map_view(lat_min, lat_max, lon_min, lon_max, z, box_ar, pad_frac=0.12):
    """Return the Mercator-pixel view box [xmin,xmax,ymin,ymax] (y: north→south)
    padded around the route and expanded to match the axes box aspect ratio."""
    xmin, _ = _merc_px(0, lon_min, z)
    xmax, _ = _merc_px(0, lon_max, z)
    _, ymin = _merc_px(lat_max, 0, z)  # north → smaller y
    _, ymax = _merc_px(lat_min, 0, z)  # south → larger y
    pad = pad_frac * max(xmax - xmin, ymax - ymin, 1.0)
    xmin -= pad; xmax += pad; ymin -= pad; ymax += pad
    w, h = xmax - xmin, ymax - ymin
    cx, cy = (xmin + xmax) / 2, (ymin + ymax) / 2
    if w / h < box_ar:
        w = h * box_ar
    else:
        h = w / box_ar
    return [cx - w / 2, cx + w / 2, cy - h / 2, cy + h / 2]


def _choose_zoom(lat_min, lat_max, lon_min, lon_max, box_ar, max_px=1200) -> int:
    """Largest zoom whose padded/aspect-expanded view fits within max_px."""
    for z in range(18, 1, -1):
        xmin, xmax, ymin, ymax = _map_view(lat_min, lat_max, lon_min, lon_max, z, box_ar)
        if max(xmax - xmin, ymax - ymin) <= max_px:
            return z
    return 3


def build_basemap(view, z, retina=True):
    """Download + stitch the tiles covering `view`. Returns (rgba_array, extent).

    extent is in Mercator logical px [left, right, bottom, top] for imshow
    with origin='upper'. Raises on any network/tile failure (caller falls back).
    """
    import io
    import requests
    from PIL import Image

    xmin, xmax, ymin, ymax = view
    scale = 2 if retina else 1
    px = TILE * scale
    tx0, tx1 = math.floor(xmin / TILE), math.floor(xmax / TILE)
    ty0, ty1 = math.floor(ymin / TILE), math.floor(ymax / TILE)
    nx, ny = tx1 - tx0 + 1, ty1 - ty0 + 1
    canvas = Image.new("RGBA", (nx * px, ny * px))
    for i, tx in enumerate(range(tx0, tx1 + 1)):
        for j, ty in enumerate(range(ty0, ty1 + 1)):
            url = TILE_URL.format(s=TILE_SUBDOMAINS[(tx + ty) % 4], z=z, x=tx, y=ty,
                                  r="@2x" if retina else "")
            resp = requests.get(url, headers={"User-Agent": TILE_UA}, timeout=12)
            resp.raise_for_status()
            tile = Image.open(io.BytesIO(resp.content)).convert("RGBA")
            if tile.size != (px, px):
                tile = tile.resize((px, px))
            canvas.paste(tile, (i * px, j * px))
    extent = [tx0 * TILE, (tx1 + 1) * TILE, (ty1 + 1) * TILE, ty0 * TILE]
    return np.asarray(canvas), extent


def draw_route(ax, X, Y, pal: dict, zbase: int = 2) -> None:
    """Glow + gradient-colored route line with start/end markers on `ax`."""
    cmap = LinearSegmentedColormap.from_list("route", pal["stops"])
    segs = np.stack([np.column_stack([X[:-1], Y[:-1]]),
                     np.column_stack([X[1:], Y[1:]])], axis=1)
    ax.plot(X, Y, color=pal["glow"], lw=22, alpha=0.10,
            solid_capstyle="round", solid_joinstyle="round", zorder=zbase)
    ax.plot(X, Y, color=pal["glow"], lw=12, alpha=0.18,
            solid_capstyle="round", solid_joinstyle="round", zorder=zbase + 1)
    lc = LineCollection(segs, cmap=cmap, linewidths=5.5,
                        capstyle="round", joinstyle="round", zorder=zbase + 2)
    lc.set_array(np.linspace(0, 1, len(segs)))
    ax.add_collection(lc)
    ax.scatter([X[0]], [Y[0]], s=150, c=pal["accent"], edgecolors="white",
               linewidths=1.6, zorder=zbase + 4)
    ax.scatter([X[-1]], [Y[-1]], s=150, facecolors="none", edgecolors="white",
               linewidths=2.6, zorder=zbase + 4)


def render(stats: dict, track: list[tuple[float, float]], palette_name: str,
           imperial: bool, out_path: Path, use_map: bool = True) -> Path:
    pal = PALETTES[palette_name]

    fig = plt.figure(figsize=(WIDTH / DPI, HEIGHT / DPI), dpi=DPI)
    fig.patch.set_facecolor(BG_BOTTOM)

    # ── Background: gradient + accent glow behind the route ──────────────────
    bg = fig.add_axes([0, 0, 1, 1])
    bg.set_axis_off()
    bg.imshow(_vertical_gradient(BG_TOP, BG_BOTTOM), extent=[0, 1, 0, 1],
              aspect="auto", origin="lower", zorder=0)
    bg.imshow(_radial_glow(pal["glow"], cx=0.5, cy=0.66), extent=[0, 1, 0, 1],
              aspect="auto", origin="lower", zorder=1)
    bg.set_xlim(0, 1)
    bg.set_ylim(0, 1)

    # ── Header ───────────────────────────────────────────────────────────────
    name = stats["name"] or "Activity"
    if len(name) > 26:
        name = name[:25].rstrip() + "…"
    fig.text(0.07, 0.945, name, ha="left", va="center",
             fontsize=42, fontweight="bold", color=WHITE, family=DISPLAY_FONT)

    sub_bits = []
    type_label = (stats.get("type_key") or "").replace("_", " ").upper()
    if type_label:
        sub_bits.append(type_label)
    if stats.get("location"):
        sub_bits.append(stats["location"])
    date_str = fmt_date(stats.get("start_time"))
    if date_str:
        sub_bits.append(date_str)
    fig.text(0.07, 0.915, spaced("   ·   ".join(sub_bits)) if sub_bits else "",
             ha="left", va="center", fontsize=15.5, color=GRAY, family=LABEL_FONT)

    # ── Route map ─────────────────────────────────────────────────────────────
    map_box = [0.05, 0.455, 0.90, 0.40]  # left, bottom, width, height
    box_ar = (map_box[2] * WIDTH) / (map_box[3] * HEIGHT)
    ax = fig.add_axes(map_box)
    ax.set_axis_off()
    ax.set_facecolor("none")

    have_track = bool(track) and len(track) > 1
    map_drawn = False
    if have_track:
        # Downsample very dense tracks for speed.
        step = max(1, len(track) // 2500)
        pts = track[::step]
        if pts[-1] != track[-1]:
            pts.append(track[-1])
        lat = np.array([p[0] for p in pts])
        lon = np.array([p[1] for p in pts])

        if use_map:
            try:
                z = _choose_zoom(lat.min(), lat.max(), lon.min(), lon.max(), box_ar)
                view = _map_view(lat.min(), lat.max(), lon.min(), lon.max(), z, box_ar)
                img, extent = build_basemap(view, z)
            except Exception as e:  # network/tile failure → stylized fallback
                print(f"Note: map tiles unavailable ({e}); using stylized background.",
                      file=sys.stderr)
            else:
                ax.imshow(img, extent=extent, origin="upper", zorder=1,
                          interpolation="lanczos")
                gx = np.array([_merc_px(la, lo, z)[0] for la, lo in zip(lat, lon)])
                gy = np.array([_merc_px(la, lo, z)[1] for la, lo in zip(lat, lon)])
                draw_route(ax, gx, gy, pal, zbase=2)
                ax.set_xlim(view[0], view[1])
                ax.set_ylim(view[3], view[2])  # invert: north (small y) on top
                ax.set_aspect("equal", adjustable="datalim")
                # Map attribution (required by Carto/OSM).
                fig.text(map_box[0] + map_box[2] - 0.012, map_box[1] + 0.010,
                         MAP_ATTRIBUTION, ha="right", va="bottom", fontsize=10,
                         color="#C9D2E3", alpha=0.75, family=LABEL_FONT,
                         zorder=20)
                map_drawn = True

        if not map_drawn:
            # Stylized fallback: route on the dark gradient (no map).
            xs = lon * math.cos(math.radians(float(lat.mean())))  # aspect correction
            draw_route(ax, xs, lat, pal, zbase=2)
            pad_x = (xs.max() - xs.min()) * 0.10 or 0.001
            pad_y = (lat.max() - lat.min()) * 0.10 or 0.001
            ax.set_xlim(xs.min() - pad_x, xs.max() + pad_x)
            ax.set_ylim(lat.min() - pad_y, lat.max() + pad_y)
            ax.set_aspect("equal", adjustable="datalim")
    else:
        ax.text(0.5, 0.5, spaced("NO GPS TRACK"), ha="center", va="center",
                fontsize=18, color=DIM, family=LABEL_FONT, transform=ax.transAxes)

    # Subtle frame around the map area.
    if map_drawn:
        fig.add_artist(plt.Rectangle((map_box[0], map_box[1]), map_box[2], map_box[3],
                                     transform=fig.transFigure, fill=False,
                                     edgecolor="#FFFFFF", alpha=0.16, lw=1.4,
                                     zorder=15))

    # ── Headline distance ──────────────────────────────────────────────────────
    dist_val, dist_unit = fmt_distance(stats.get("distance"), imperial)
    fig.text(0.5, 0.400, dist_val, ha="center", va="center",
             fontsize=150, fontweight="bold", color=WHITE, family=DISPLAY_FONT)
    fig.text(0.5, 0.347, spaced(dist_unit), ha="center", va="center",
             fontsize=23, color=pal["accent"], family=LABEL_FONT)

    # ── Stat grid (2 columns × 3 rows) ─────────────────────────────────────────
    pace_unit = "/MI" if imperial else "/KM"
    cells = [
        (fmt_pace(stats.get("avg_speed"), imperial), f"PACE {pace_unit}"),
        (fmt_duration(stats.get("duration")), "MOVING TIME"),
        (fmt_int(stats.get("avg_hr")), "AVG HR (BPM)"),
        (fmt_int(stats.get("cadence")), "CADENCE (SPM)"),
        (fmt_int(stats.get("calories")), "CALORIES"),
        (fmt_int(stats.get("elev_gain")), "ELEV GAIN (M)"),
    ]
    col_x = [0.295, 0.705]
    row_y = [0.272, 0.170, 0.072]

    def hline(y: float, x0: float = 0.10, x1: float = 0.90) -> None:
        fig.add_artist(Line2D([x0, x1], [y, y], transform=fig.transFigure,
                              color=DIM, lw=1.0, alpha=0.35))

    hline(0.320)
    hline(0.220)
    hline(0.120)
    fig.add_artist(Line2D([0.5, 0.5], [0.05, 0.312], transform=fig.transFigure,
                          color=DIM, lw=1.0, alpha=0.30))

    for i, (value, label) in enumerate(cells):
        x = col_x[i % 2]
        y = row_y[i // 2]
        fig.text(x, y + 0.012, value, ha="center", va="center",
                 fontsize=52, fontweight="bold", color=WHITE, family=DISPLAY_FONT)
        fig.text(x, y - 0.030, spaced(label), ha="center", va="center",
                 fontsize=15, color=GRAY, family=LABEL_FONT)

    # ── Footer ──────────────────────────────────────────────────────────────────
    fig.text(0.5, 0.016, spaced("GARMIN CONNECT"), ha="center", va="center",
             fontsize=12.5, color=DIM, family=LABEL_FONT)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_path, dpi=DPI, facecolor=fig.get_facecolor(),
                pad_inches=0)
    plt.close(fig)
    return out_path


# ── CLI ───────────────────────────────────────────────────────────────────────

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="generate_share_image.py",
        description="Render a 9:16 social-media share card for a Garmin activity.",
    )
    p.add_argument("--activity-id", type=int, help="Garmin activity ID")
    p.add_argument("--palette", choices=sorted(PALETTES), default="sunset",
                   help="Accent palette for the route + highlights (default: sunset)")
    p.add_argument("--map", dest="use_map", action=argparse.BooleanOptionalAction,
                   default=True,
                   help="Use a dark map basemap behind the route (default: on). "
                        "Use --no-map for the offline stylized background. Falls "
                        "back to stylized automatically if tiles can't be fetched.")
    p.add_argument("--units", choices=["metric", "imperial"], default="metric",
                   help="Distance/pace units (default: metric)")
    p.add_argument("--output-dir", default=".", help="Directory for the PNG (default: .)")
    p.add_argument("--fit", help="Path to an already-downloaded FIT file (skips download)")
    p.add_argument("--title", help="Override the activity name shown on the card")
    p.add_argument("--cookie", help="Cookie header value (overrides GARMIN_COOKIE)")
    p.add_argument("--csrf-token", help="CSRF token value (overrides GARMIN_CSRF_TOKEN)")
    p.add_argument("--demo", action="store_true",
                   help="Render with synthetic data (no Garmin auth required)")
    return p


def main() -> None:
    args = build_parser().parse_args()
    imperial = args.units == "imperial"

    if args.demo:
        stats, track = demo_data()
        stem = "demo"
    else:
        if not args.activity_id:
            print("Error: --activity-id is required (or use --demo).", file=sys.stderr)
            sys.exit(1)
        stats, track = get_activity_data(args)
        stem = str(args.activity_id)

    out_path = Path(args.output_dir) / f"{stem}_share_{args.palette}.png"
    render(stats, track, args.palette, imperial, out_path, use_map=args.use_map)
    print(f"Saved: {out_path}", file=sys.stderr)
    print(str(out_path))


if __name__ == "__main__":
    main()
