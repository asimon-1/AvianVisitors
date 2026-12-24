#!/usr/bin/env python3
"""Frame-Pi client: turn a collage screenshot into Inky panel pixels.

Runs on the frame Pi (a 3 A+ or Zero 2 W) on a systemd timer. Each run it decides whether a
refresh is worth it (the species set or call-count brackets changed, and it
is not quiet hours), then crops the title and collage from the screenshot,
centres and mats them, and pushes the result to the Inky Impression 13.3".
``--preview out.png`` writes an approximate 6-ink dither instead, so the
look can be checked on any machine without the panel.
"""

from __future__ import annotations

import argparse
import base64
import fcntl
import hashlib
import inspect
import io
import json
import os
import re
import statistics
import sys
import time
import urllib.request
from datetime import datetime

from PIL import Image, ImageChops, ImageDraw

try:
    import tomllib
except ModuleNotFoundError:  # Python < 3.11
    import tomli as tomllib

PANEL_W, PANEL_H = 1200, 1600  # portrait; the panel itself is 1600x1200

# Approximate Spectra-6 inks, used only for --preview. On hardware the Inky
# library maps to the panel's real palette.
SPECTRA6 = [
    (236, 234, 223),
    (26, 26, 28),
    (165, 60, 56),
    (198, 176, 74),
    (49, 71, 130),
    (58, 110, 72),
]

DEFAULTS = {
    "base_url": "http://birdnet.local",
    "species_source": "",  # "" = the recent API; "birdweather" = one station or a ZIP
    "zip": "",  # BirdWeather ZIP / postal code (use one locator only)
    "bw_station_id": "",  # public BirdWeather station ID (use instead of zip)
    "bw_days": 7,  # BirdWeather lookback window, in days
    "bw_since_midnight": False,  # ZIP mode: only today's dated BirdWeather detections
    "max_birds_displayed": 0,
    "max_birds_added_per_render": 1,
    "fifo_rotation": False,
    "daily_start_hour": 0,
    "bw_country": "us",  # geocoder country for the ZIP
    "hours": 24,
    "image": "",  # local PNG written by the shooter
    "image_url": "",  # or a published screenshot URL
    "shoot": False,  # or capture inline (needs a browser; the 3 A+ and Zero 2 W both handle it)
    "shoot_title": None,
    "shoot_subtitle": None,
    "shoot_headline_px": 42,
    "shoot_eyebrow_px": 18,
    "shoot_lowercase": False,
    "shoot_mat": 0.04,
    "shoot_small_floor": 0.04,
    "shoot_count_exp": 0.65,
    "bird_names": False,
    "mat": 0.0,  # extra global shrink of the content inside the A5 opening
    "opening": 0.7071,  # opening height as a panel fraction; 0.7071 preserves A5
    "zoom": 1.0,  # enlarge the finished layout around the panel centre
    "rotate": 90,  # 90 or 270 if the frame hangs the other way up
    "saturation": 0.6,
    "panel": "",  # "el133uf1" forces the 13.3" driver if auto() fails
    "quiet_start": 0,
    "quiet_end": 0,  # 0/0 = no quiet hours
    "heal_hours": 24,
    "state": "~/.birdframe/state.json",
    "cache": "~/.birdframe",
    "bundle_root": "~/.birdframe/bundles",
    "timeout": 180,  # seconds; a Zero 2 W needs ~70-120s to shoot the collage
    "basic_user": None,
    "basic_pass": None,
}


def _auth(cfg):
    if not cfg.get("basic_user"):
        return None
    raw = f"{cfg['basic_user']}:{cfg.get('basic_pass') or ''}".encode()
    return "Basic " + base64.b64encode(raw).decode()


# --- change detection -------------------------------------------------------
def slugify(sci):
    return re.sub(r"[^a-z0-9]+", "-", sci.lower()).strip("-")


def _bucket(n):
    for i, edge in enumerate((1, 2, 5, 15, 40, 100, 300, 1000)):
        if n <= edge:
            return i
    return 8


def fetch_recent(base, hours, timeout, auth=None):
    url = f"{base.rstrip('/')}/avian/api/birdnet-api.php?action=recent&hours={hours}"
    req = urllib.request.Request(url, headers={"User-Agent": "AvianVisitors-frame/1.0"})
    if auth:
        req.add_header("Authorization", auth)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = json.loads(r.read(2_000_000))
    if not isinstance(data, dict) or not isinstance(data.get("species"), list):
        raise ValueError("recent API has no species list")  # noqa: TRY004 - malformed response
    return data["species"]


def signature(species, scope=""):
    items = sorted((slugify(s["sci"]), _bucket(int(s.get("n") or 1))) for s in species)
    material = [scope, items] if scope else items
    return hashlib.sha256(json.dumps(material).encode()).hexdigest()[:16]


def panel_signature(species, scope, bundle):
    sig = signature(species, scope)
    if bundle is not None:
        sig = hashlib.sha256(
            (
                sig
                + ":"
                + bundle.reference.get(
                    "selection_revision", bundle.reference["revision"]
                )
            ).encode()
        ).hexdigest()[:16]
    return sig


def birdweather_locator(cfg):
    """Return (kind, value) for the one configured BirdWeather source."""
    station = cfg.get("bw_station_id")
    has_station = station not in (None, "", 0)
    zip_code = cfg.get("zip")
    has_zip = isinstance(zip_code, str) and bool(zip_code.strip())
    if has_station and has_zip:
        raise ValueError(
            "BirdWeather config must use either bw_station_id or zip, not both"
        )
    if has_station:
        import birdweather

        return "station", birdweather.station_id(station)
    if has_zip:
        return "zip", zip_code.strip()
    raise ValueError("BirdWeather config needs bw_station_id or zip")


def birdweather_signature_scope(cfg):
    kind, value = birdweather_locator(cfg)
    if cfg.get("bw_since_midnight"):
        if kind != "zip":
            raise ValueError("bw_since_midnight requires a BirdWeather ZIP")
        today = cfg.get("_bw_now") or datetime.now()
        return f"birdweather:zip:{cfg['bw_country']}:{value}:today:{today.date().isoformat()}"
    if kind == "station":
        return f"birdweather:station:{value}:days:{cfg['bw_days']}"
    return f"birdweather:zip:{cfg['bw_country']}:{value}:days:{cfg['bw_days']}"


def fetch_species(
    cfg,
    auth=None,
    drawable=None,
    minimum_radius=None,
    radius_info=None,
    required_slugs=None,
):
    """The species list the signature is built from: the BirdNET-Pi recent API
    by default, or BirdWeather detections from one station or near a ZIP when
    species_source = "birdweather"."""
    if cfg.get("species_source") == "birdweather":
        import birdweather

        kind, value = birdweather_locator(cfg)
        inventory = {} if drawable is None else {"drawable": drawable}
        if cfg.get("bw_since_midnight"):
            if kind != "zip":
                raise ValueError("bw_since_midnight requires a BirdWeather ZIP")
            radius_options = {}
            if minimum_radius is not None:
                radius_options["minimum_radius"] = minimum_radius
            if radius_info is not None:
                radius_options["radius_info"] = radius_info
            if required_slugs is not None:
                radius_options["required_slugs"] = required_slugs
            return birdweather.species_for_zip_since_midnight(
                value,
                country=cfg["bw_country"],
                today=cfg.get("_bw_now") or datetime.now(),
                **inventory,
                **radius_options,
            )
        if kind == "station":
            return birdweather.species_for_station(
                value, days=cfg["bw_days"], **inventory
            )
        return birdweather.species_for_zip(
            value,
            country=cfg["bw_country"],
            days=cfg["bw_days"],
            **inventory,
        )
    return fetch_recent(cfg["base_url"], cfg["hours"], cfg["timeout"], auth)


# --- image ------------------------------------------------------------------
def get_image(src, timeout, auth=None):
    if re.match(r"^https?://", src):
        req = urllib.request.Request(
            src, headers={"User-Agent": "AvianVisitors-frame/1.0"}
        )
        if auth:
            req.add_header("Authorization", auth)
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return Image.open(io.BytesIO(r.read(20_000_000))).convert("RGB")
    return Image.open(os.path.expanduser(src)).convert("RGB")


def fit_panel(img):
    if img.size != (PANEL_W, PANEL_H):
        img = img.resize((PANEL_W, PANEL_H), Image.LANCZOS)
    return img


def _paper(img):
    """Median of the four corners, robust to a stray inked corner."""
    w, h = img.size
    px = (img.getpixel(p) for p in ((4, 4), (w - 5, 4), (4, h - 5), (w - 5, h - 5)))
    return tuple(int(statistics.median(c)) for c in zip(*px))


# The opening is a 1:sqrt(2) rectangle centred in the panel. `opening` sets
# how much of the panel height it covers; 0.7071 preserves the A5 default.
def opening_size(opening):
    if isinstance(opening, bool):
        raise ValueError("opening must be greater than 0 and at most 1")  # noqa: TRY004 - config validation
    try:
        opening = float(opening)
    except (TypeError, ValueError) as exc:
        raise ValueError("opening must be greater than 0 and at most 1") from exc
    if not 0 < opening <= 1:
        raise ValueError("opening must be greater than 0 and at most 1")
    h = PANEL_H * opening
    return h / 1.41421, h


def _place(content, paper, mat, opening):
    box_w, box_h = opening_size(opening)
    s = min(box_w * (1 - mat) / content.width, box_h * (1 - mat) / content.height)
    nw, nh = max(1, round(content.width * s)), max(1, round(content.height * s))
    content = content.resize((nw, nh), Image.LANCZOS)
    canvas = Image.new("RGB", (PANEL_W, PANEL_H), paper)
    canvas.paste(content, ((PANEL_W - nw) // 2, (PANEL_H - nh) // 2))
    return canvas


def _region_bbox(img, paper, y0, y1):
    region = img.crop((0, y0, img.width, y1))
    diff = ImageChops.difference(region, Image.new("RGB", region.size, paper))
    bb = diff.convert("L").point(lambda p: 255 if p > 34 else 0).getbbox()
    return None if not bb else (bb[0], y0 + bb[1], bb[2], y0 + bb[3])


def _scale_w(img, target_w):
    s = target_w / img.width
    return img.resize(
        (max(1, round(img.width * s)), max(1, round(img.height * s))), Image.LANCZOS
    )


def _scale_h(img, target_h):
    s = target_h / img.height
    return img.resize(
        (max(1, round(img.width * s)), max(1, round(img.height * s))), Image.LANCZOS
    )


def _centroid_x(img, paper):
    """Horizontal centre of ink weight (what the eye reads as centred)."""
    m = ImageChops.difference(img, Image.new("RGB", img.size, paper)).convert("L")
    cols = list(m.resize((img.width, 1), Image.BOX).tobytes())
    total = sum(cols) or 1
    return sum(x * v for x, v in enumerate(cols)) / total


# Content layout inside the A5 opening: the title and collage are sized
# independently (as fractions of the opening width), so tuning one leaves the
# other untouched. gap is a fraction of the opening height.
TITLE_H_FRAC, COLLAGE_FRAC, GAP_FRAC = 0.065, 0.66, 0.1


def mat_and_center(img, mat, opening):
    """Crop the title and collage, size each to a fraction of the opening,
    stack with a gap, and centre on the panel."""
    img = img.convert("RGB")
    paper = _paper(img)
    mask = ImageChops.difference(img, Image.new("RGB", img.size, paper))
    mask = mask.convert("L").point(lambda p: 255 if p > 34 else 0)
    full = mask.getbbox()
    if not full:
        return img
    levels = list(mask.resize((1, img.height), Image.BOX).tobytes())  # per-row content
    top, bot = full[1], full[3]
    split, run = None, 0
    for y in range(top, bot):
        if levels[y] <= 2:
            run += 1
            if (
                run >= 60
            ):  # split below the headline; a 60px band clears the ~30px eyebrow/headline gap so the title stays whole
                cy = y
                while cy < bot and levels[cy] <= 2:
                    cy += 1
                split = (y - run + 1, cy)
                break
        else:
            run = 0
    tb = _region_bbox(img, paper, top, split[0]) if split else None
    cb = _region_bbox(img, paper, split[1], bot + 1) if split else None
    ow, oh = opening_size(opening)
    box_w, box_h = ow * (1 - mat), oh * (1 - mat)
    if not (tb and cb):
        return _place(img.crop(full), paper, mat, opening)
    title = _scale_h(img.crop(tb), box_h * TITLE_H_FRAC)
    gap = round(box_h * GAP_FRAC)
    # Size the collage to fill the room left under the fixed-size title,
    # binding on whichever of width or remaining height runs out first, so the
    # title stays a consistent size whether the collage is tall or compact
    # instead of ballooning when the collage happens to be short.
    coll = img.crop(cb)
    cs = min(
        box_w * COLLAGE_FRAC / coll.width, (box_h - title.height - gap) / coll.height
    )
    collage = coll.resize(
        (max(1, round(coll.width * cs)), max(1, round(coll.height * cs))), Image.LANCZOS
    )
    ccx = _centroid_x(collage, paper)  # centre the collage by ink weight, not bbox
    half = max(ccx, collage.width - ccx)
    # A wildly off-centre collage can push the centroid-mirrored width (2*half)
    # past the A5 opening; shrink only the collage, never the fixed-size title,
    # so nothing spills under the physical mat.
    if 2 * half > box_w:
        s = box_w / (2 * half)
        collage = collage.resize(
            (max(1, round(collage.width * s)), max(1, round(collage.height * s))),
            Image.LANCZOS,
        )
        ccx = round(ccx * s)
        half = max(ccx, collage.width - ccx)
    cw = round(max(title.width, 2 * half))
    comp = Image.new("RGB", (cw, title.height + gap + collage.height), paper)
    comp.paste(title, ((cw - title.width) // 2, 0))
    comp.paste(collage, (round(cw / 2 - ccx), title.height + gap))
    canvas = Image.new("RGB", (PANEL_W, PANEL_H), paper)
    canvas.paste(comp, ((PANEL_W - comp.width) // 2, (PANEL_H - comp.height) // 2))
    return canvas


def zoom_panel(img, zoom):
    if (
        isinstance(zoom, bool)
        or not isinstance(zoom, (int, float))
        or not 1 <= zoom <= 2
    ):
        raise ValueError("zoom must be between 1 and 2")
    if zoom == 1:
        return img
    width, height = img.size
    enlarged = img.resize((round(width * zoom), round(height * zoom)), Image.LANCZOS)
    left = (enlarged.width - width) // 2
    top = (enlarged.height - height) // 2
    return enlarged.crop((left, top, left + width, top + height))


def quantize_spectra6(img):
    pal = Image.new("P", (1, 1))
    flat = [c for ink in SPECTRA6 for c in ink]
    flat += list(SPECTRA6[0]) * (
        (768 - len(flat)) // 3
    )  # pad the 256-entry palette with paper
    pal.putpalette(flat[:768])
    return (
        img.convert("RGB")
        .quantize(palette=pal, dither=Image.Dither.FLOYDSTEINBERG)
        .convert("RGB")
    )


def _draw_mat_box(img, opening):
    """Dev aid: outline the configured mat opening."""
    ow, oh = opening_size(opening)
    x0, y0 = round((PANEL_W - ow) / 2), round((PANEL_H - oh) / 2)
    ImageDraw.Draw(img).rectangle(
        (x0, y0, PANEL_W - x0 - 1, PANEL_H - y0 - 1), outline=(170, 60, 56), width=2
    )


# --- hardware ---------------------------------------------------------------
def push_panel(img, rotate, saturation, panel=""):
    """Rotate to the panel's landscape buffer and push. Lazy import so this
    module still loads on a machine without the Inky library."""
    if rotate not in (90, 270):
        print(f"rotate must be 90 or 270, not {rotate}; using 90", file=sys.stderr)
        rotate = 90
    if panel == "el133uf1":
        from inky.inky_el133uf1 import Inky

        dev = Inky(resolution=(1600, 1200))
    else:
        from inky.auto import auto

        dev = auto()
    buf = img.rotate(rotate, expand=True)
    if buf.size != (dev.width, dev.height):
        buf = buf.resize((dev.width, dev.height), Image.LANCZOS)
    kw = (
        {"saturation": saturation}
        if "saturation" in inspect.signature(dev.set_image).parameters
        else {}
    )
    dev.set_image(buf, **kw)
    dev.show()


# --- state ------------------------------------------------------------------
def load_state(path):
    try:
        with open(os.path.expanduser(path)) as f:
            return json.load(f)
    except Exception:  # noqa: BLE001 - discard unreadable or malformed state
        return {"signature": None, "last_refresh": 0}


def save_state(path, sig, when, midnight_species=None, displayed_species=None):
    path = os.path.expanduser(path)
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    data = {"signature": sig, "last_refresh": when}
    if midnight_species is not None:
        data["midnight_species"] = midnight_species
    if displayed_species is not None:
        data["displayed_species"] = displayed_species
    with open(tmp, "w") as f:
        json.dump(data, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)  # atomic: a power cut can't leave a half-written file


def retain_midnight_species(current, state, scope, drawable=None):
    """Keep birds found earlier today when the ZIP search radius contracts."""
    current = sorted(current, key=lambda row: -(row.get("n") or 0))
    saved = state.get("midnight_species")
    if not isinstance(saved, dict) or saved.get("scope") != scope:
        return current
    previous = saved.get("species")
    if not isinstance(previous, list):
        return current
    if drawable is None:
        import birdweather

        drawable = birdweather.drawable_slugs()

    by_slug = {slugify(row["sci"]): dict(row) for row in current}
    for row in previous:
        if (
            not isinstance(row, dict)
            or not isinstance(row.get("sci"), str)
            or not isinstance(row.get("com"), str)
        ):
            continue
        slug = slugify(row["sci"])
        if not slug or (drawable is not None and slug not in drawable):
            continue
        count = row.get("n")
        if isinstance(count, bool) or not isinstance(count, int) or count < 1:
            continue
        if slug in by_slug:
            by_slug[slug]["n"] = max(by_slug[slug]["n"], count)
        else:
            by_slug[slug] = dict(row)
    return sorted(by_slug.values(), key=lambda row: -(row.get("n") or 0))


def midnight_minimum_radius(state, scope):
    """Keep the day's widest ZIP search so retained birds get fresh counts."""
    saved = state.get("midnight_species")
    if not isinstance(saved, dict) or saved.get("scope") != scope:
        return None
    import birdweather

    radius = saved.get("radius")
    if radius in birdweather.MIDNIGHT_RADII and type(radius) is int:
        return radius
    return None


def midnight_required_slugs(state, scope):
    """Find birds in old daily state while discovering its search radius."""
    saved = state.get("midnight_species")
    if not isinstance(saved, dict) or saved.get("scope") != scope:
        return ()
    if midnight_minimum_radius(state, scope) is not None or not isinstance(
        saved.get("species"), list
    ):
        return ()
    return tuple(
        slugify(row["sci"])
        for row in saved["species"]
        if isinstance(row, dict) and isinstance(row.get("sci"), str)
    )


def max_birds_displayed(cfg):
    value = cfg["max_birds_displayed"]
    if type(value) is not int or value < 0:
        raise ValueError("max_birds_displayed must be a nonnegative integer")
    return value


def max_birds_added_per_render(cfg):
    value = cfg["max_birds_added_per_render"]
    if type(value) is not int or value < 0:
        raise ValueError("max_birds_added_per_render must be a nonnegative integer")
    return value


def fifo_settings(cfg):
    enabled = cfg["fifo_rotation"]
    hour = cfg["daily_start_hour"]
    if type(enabled) is not bool:
        raise ValueError("fifo_rotation must be a boolean")
    if type(hour) is not int or not 0 <= hour <= 23:
        raise ValueError("daily_start_hour must be an integer from 0 to 23")
    if enabled and not (
        cfg.get("species_source") == "birdweather" and cfg.get("bw_since_midnight")
    ):
        raise ValueError("fifo_rotation requires BirdWeather since-midnight mode")
    return enabled, hour


def select_fifo_species(species, state, scope, hour, max_new, max_total):
    """Return today's queue and the state to commit after the panel succeeds."""
    saved = state.get("displayed_species")
    if (
        not isinstance(saved, dict)
        or saved.get("scope") != scope
        or saved.get("fifo_rotation") is not True
    ):
        saved = {}
    by_slug = {slugify(row["sci"]): row for row in species}
    queue = []
    old_slugs = saved.get("slugs")
    for slug in old_slugs if isinstance(old_slugs, list) else []:
        if isinstance(slug, str) and slug in by_slug and slug not in queue:
            queue.append(slug)
    old_seen = saved.get("seen")
    seen = []
    for slug in old_seen if isinstance(old_seen, list) else []:
        if isinstance(slug, str) and slug not in seen:
            seen.append(slug)
    for slug in queue:
        if slug not in seen:
            seen.append(slug)
    last_hour = saved.get("last_added_hour")
    if last_hour != hour:
        available = [slug for slug in by_slug if slug not in queue]
        fresh = [slug for slug in available if slug not in seen]
        candidates = fresh or available
        limit = max_new or len(candidates)
        for slug in candidates[:limit]:
            queue.append(slug)
            if slug not in seen:
                seen.append(slug)
            if max_total and len(queue) > max_total:
                queue.pop(0)
            last_hour = hour
    return [by_slug[slug] for slug in queue], {
        "scope": scope,
        "fifo_rotation": True,
        "slugs": queue,
        "seen": seen,
        "last_added_hour": last_hour,
    }


def select_midnight_species(species, state, scope, max_new, max_total):
    saved = state.get("displayed_species")
    previous = (
        saved.get("slugs")
        if isinstance(saved, dict) and saved.get("scope") == scope
        else []
    )
    if not isinstance(previous, list):
        previous = []
    by_slug = {slugify(row["sci"]): row for row in species}
    displayed = {slug for slug in previous if isinstance(slug, str) and slug in by_slug}
    room = max_total - len(displayed) if max_total else len(species)
    if not max_new:
        max_new = len(species)
    additions = 0
    for row in species:
        slug = slugify(row["sci"])
        if slug not in displayed and additions < max_new and additions < room:
            displayed.add(slug)
            additions += 1
    return [row for row in species if slugify(row["sci"]) in displayed]


def infer_legacy_displayed(state, scope, signature_scope, bundle, midnight):
    saved = state.get("midnight_species")
    last_refresh = state.get("last_refresh", 0)
    if (
        "displayed_species" in state
        or not isinstance(saved, dict)
        or saved.get("scope") != scope
        or not isinstance(saved.get("species"), list)
        or not isinstance(last_refresh, (int, float))
        or last_refresh < midnight
    ):
        return None
    rows = saved["species"]
    if any(
        not isinstance(row, dict) or not isinstance(row.get("sci"), str) for row in rows
    ):
        return None
    for count in range(len(rows) + 1):
        prefix = rows[:count]
        if panel_signature(prefix, signature_scope, bundle) == state.get("signature"):
            return {"scope": scope, "slugs": [slugify(row["sci"]) for row in prefix]}
    return None


def in_quiet_hours(cfg, hour):
    s, e = cfg["quiet_start"], cfg["quiet_end"]
    if s == e:
        return False
    return s <= hour < e if s < e else hour >= s or hour < e


def frame_url(url, bird_names):
    """Set the frame's label preference without disturbing other URL state."""
    import urllib.parse

    parts = urllib.parse.urlsplit(url)
    query = [
        (k, v)
        for k, v in urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
        if k != "labels"
    ]
    query.append(("labels", "1" if bird_names else "0"))
    return urllib.parse.urlunsplit(parts._replace(query=urllib.parse.urlencode(query)))


# --- run --------------------------------------------------------------------
def obtain_image(cfg, species=None, bundle=None, *, capture=None):
    bundle_options = (
        {}
        if bundle is None
        else {
            "cutout_resolver": bundle.resolve,
            "dims_path": bundle.dims_path,
            "masks_path": bundle.masks_path,
            "bundle_assets": bundle.assets_response,
        }
    )
    if cfg.get("species_source") == "birdweather":
        from shoot import shoot_birdweather

        if species is None:  # gate skipped (--no-signature): fetch the list to render
            species = fetch_species(
                cfg,
                _auth(cfg),
                drawable=None if bundle is None else bundle.drawable_slugs,
            )
        out = os.path.join(os.path.expanduser(cfg["cache"]), "frame.png")
        os.makedirs(os.path.dirname(out), exist_ok=True)
        shoot_birdweather(
            out,
            species,
            title=cfg["shoot_title"],
            subtitle=cfg["shoot_subtitle"],
            timeout_ms=cfg["timeout"] * 1000,
            bird_names=cfg["bird_names"],
            capture=capture,
            **bundle_options,
        )
        return Image.open(out).convert("RGB")
    if cfg["shoot"]:
        from shoot import shoot

        out = os.path.join(os.path.expanduser(cfg["cache"]), "shot.png")
        os.makedirs(os.path.dirname(out), exist_ok=True)
        shoot(
            cfg["base_url"],
            out,
            title=cfg["shoot_title"],
            subtitle=cfg["shoot_subtitle"],
            headline_px=cfg["shoot_headline_px"],
            eyebrow_px=cfg["shoot_eyebrow_px"],
            lowercase=cfg["shoot_lowercase"],
            mat=cfg["shoot_mat"],
            small_floor=cfg["shoot_small_floor"],
            count_exp=cfg["shoot_count_exp"],
            timeout_ms=cfg["timeout"] * 1000,
            user=cfg["basic_user"],
            password=cfg["basic_pass"],
            window_hours=cfg["hours"],
            bird_names=cfg["bird_names"],
            capture=capture,
            **bundle_options,
        )
        return Image.open(out).convert("RGB")
    if bundle is not None:
        raise ValueError(
            "an active illustration bundle requires local or BirdWeather render mode"
        )
    src = cfg["image_url"] or cfg["image"]
    if not src:
        raise ValueError("set image, image_url, or shoot in config")
    # A pre-rendered frame is still someone's render, so ask it for names the
    # same way this Pi asks its own browser. A source that does not know the
    # parameter ignores it and sends what it always sent, so this is safe
    # against anything. URLs only: a local file path has no query string.
    if cfg["image_url"]:
        src = frame_url(src, cfg["bird_names"])
    return get_image(src, cfg["timeout"], _auth(cfg))


def run(cfg, preview=None, force=False, use_signature=True, mat_box=False):
    now = time.time()
    fifo_rotation, daily_start_hour = fifo_settings(cfg)
    midnight_mode = cfg.get("species_source") == "birdweather" and cfg.get(
        "bw_since_midnight"
    )
    max_birds = max_birds_displayed(cfg) if midnight_mode else 0
    max_new_birds = max_birds_added_per_render(cfg) if midnight_mode else 0
    if midnight_mode:
        cfg = {**cfg, "_bw_now": datetime.fromtimestamp(now)}
        if fifo_rotation and cfg["_bw_now"].hour < daily_start_hour:
            print("before daily start hour; skip")
            return True
    date_scope = ""
    title = cfg.get("shoot_title")
    if (
        isinstance(title, str)
        and "{date}" in title
        and (cfg["shoot"] or cfg.get("species_source") == "birdweather")
    ):
        today = datetime.fromtimestamp(now)
        date_label = f"{today:%B} {today.day}, {today:%Y}"
        cfg = {**cfg, "shoot_title": title.replace("{date}", date_label)}
        date_scope = f"title-date:{date_label}"
    state = load_state(cfg["state"])
    sig = None
    species = None
    try:
        from bundle_runtime import active_bundle

        bundle = active_bundle(cfg.get("bundle_root"))
    except Exception as error:  # noqa: BLE001 - keep the prior panel image
        print(f"active bundle validation failed: {error}", file=sys.stderr)
        return False
    midnight_scope = None
    midnight_species = None
    fifo_displayed = None
    radius_info = {}
    if use_signature or midnight_mode:
        try:
            if midnight_mode:
                midnight_scope = birdweather_signature_scope(cfg)
                signature_scope = midnight_scope
                if date_scope:
                    signature_scope += f"|{date_scope}"
                selection_state = state
                legacy_displayed = infer_legacy_displayed(
                    state,
                    midnight_scope,
                    signature_scope,
                    bundle,
                    cfg["_bw_now"]
                    .replace(hour=0, minute=0, second=0, microsecond=0)
                    .timestamp(),
                )
                if legacy_displayed is not None:
                    selection_state = {**state, "displayed_species": legacy_displayed}
                minimum_radius = midnight_minimum_radius(state, midnight_scope)
                radius_options = {
                    "minimum_radius": minimum_radius,
                    "radius_info": radius_info,
                }
                required_slugs = midnight_required_slugs(state, midnight_scope)
                if required_slugs:
                    radius_options["required_slugs"] = required_slugs
            else:
                minimum_radius = None
                radius_options = {}
            species = fetch_species(
                cfg,
                _auth(cfg),
                drawable=None if bundle is None else bundle.drawable_slugs,
                **radius_options,
            )
            if midnight_mode:
                species = retain_midnight_species(
                    species,
                    state,
                    midnight_scope,
                    drawable=None if bundle is None else bundle.drawable_slugs,
                )
                midnight_species = {
                    "scope": midnight_scope,
                    "radius": radius_info.get("miles") or minimum_radius or 15,
                    "species": species,
                }
                if fifo_rotation:
                    species, fifo_displayed = select_fifo_species(
                        species,
                        selection_state,
                        midnight_scope,
                        cfg["_bw_now"].hour,
                        max_new_birds,
                        max_birds,
                    )
                else:
                    species = select_midnight_species(
                        species,
                        selection_state,
                        midnight_scope,
                        max_new_birds,
                        max_birds,
                    )
            scope = (
                midnight_scope or birdweather_signature_scope(cfg)
                if cfg.get("species_source") == "birdweather"
                else ""
            )
            if date_scope:
                scope += f"|{date_scope}"
            sig = panel_signature(species, scope, bundle)
        except Exception as e:  # noqa: BLE001 - a failed source check is retried later
            print(f"signature fetch failed: {e}", file=sys.stderr)
            if midnight_mode:
                return False
    if (
        midnight_species is not None
        and not preview
        and midnight_species != state.get("midnight_species")
    ):
        # Keep the full daily list even when the panel does not refresh. A
        # below-cap bird or a quiet-hours detection must survive a later
        # radius contraction and become available if the cap increases.
        save_state(
            cfg["state"],
            state.get("signature"),
            state.get("last_refresh", 0),
            midnight_species=midnight_species,
            displayed_species=state.get("displayed_species"),
        )
    heal_due = now - state.get("last_refresh", 0) >= cfg["heal_hours"] * 3600
    changed = (not use_signature) or (sig is not None and sig != state.get("signature"))
    if not force and not preview:
        if in_quiet_hours(cfg, datetime.now().hour):
            print("quiet hours; skip")
            return True
        if not changed and not heal_due:
            print("no change; skip")
            return True
        print("refresh:", "changed" if changed else "heal")

    if fifo_rotation and not species:
        print("no birds available; skip")
        return True

    try:
        capture = {}
        img = fit_panel(obtain_image(cfg, species, bundle, capture=capture))
        if "species" in capture:
            scope = (
                birdweather_signature_scope(cfg)
                if cfg.get("species_source") == "birdweather"
                else ""
            )
            if date_scope:
                scope += f"|{date_scope}"
            sig = panel_signature(capture["species"], scope, bundle)
    except Exception as e:  # noqa: BLE001 - keep the prior panel image
        print(f"could not get image: {e}", file=sys.stderr)  # keep last panel image
        return False
    img = mat_and_center(img, cfg["mat"], cfg["opening"])
    img = zoom_panel(img, cfg["zoom"])
    if preview:
        out = quantize_spectra6(img)
        if mat_box:
            _draw_mat_box(out, cfg["opening"])
        out.save(preview)
        print(f"wrote preview {preview}")
        return True
    try:
        push_panel(img, cfg["rotate"], cfg["saturation"], cfg.get("panel", ""))
    except Exception as e:  # noqa: BLE001 - keep the prior panel image
        print(f"panel push failed: {e}", file=sys.stderr)
        return False
    extra_state = (
        {
            "midnight_species": midnight_species,
            "displayed_species": fifo_displayed
            if fifo_rotation
            else {
                "scope": midnight_scope,
                "slugs": [
                    slugify(row["sci"]) for row in capture.get("species", species)
                ],
            },
        }
        if midnight_mode
        else {}
    )
    save_state(
        cfg["state"],
        sig if sig is not None else state.get("signature"),
        now,
        **extra_state,
    )
    print("panel updated")
    return True


def load_config(path):
    cfg = dict(DEFAULTS)
    if path:
        with open(os.path.expanduser(path), "rb") as f:
            cfg.update(tomllib.load(f))
    return cfg


def main():
    ap = argparse.ArgumentParser(
        description="Push the collage screenshot to the Inky panel."
    )
    ap.add_argument("--config")
    ap.add_argument("--base-url")
    ap.add_argument("--image")
    ap.add_argument("--image-url")
    ap.add_argument("--preview", help="write a 6-ink preview PNG instead of pushing")
    ap.add_argument("--rotate", type=int)
    ap.add_argument("--force", action="store_true", help="refresh even if unchanged")
    ap.add_argument("--no-signature", action="store_true", help="skip change detection")
    ap.add_argument(
        "--mat-box",
        action="store_true",
        help="dev: outline the mat window on the preview",
    )
    ap.add_argument("--wait-lock", action="store_true", help=argparse.SUPPRESS)
    args = ap.parse_args()

    cfg = load_config(args.config)
    for key in ("base_url", "image", "image_url"):
        val = getattr(args, key)
        if val:
            cfg[key] = val
    if args.rotate is not None:
        cfg["rotate"] = args.rotate
    # One render at a time. A manual --force colliding with the timer's run
    # pushes two refreshes into the panel mid-cycle; on the 13.3" (two
    # half-panel controllers) that shows a split image and can wedge one
    # controller until a full power cycle. The lock lives in the cache dir
    # and is dropped automatically on exit.
    lock_path = os.path.join(os.path.expanduser(cfg["cache"]), ".render.lock")
    os.makedirs(os.path.dirname(lock_path), exist_ok=True)
    with open(lock_path, "w") as lock:
        try:
            flags = fcntl.LOCK_EX if args.wait_lock else fcntl.LOCK_EX | fcntl.LOCK_NB
            fcntl.flock(lock, flags)
        except OSError:
            print("another render is in progress; skipping")
            return 0
        succeeded = run(
            cfg,
            preview=args.preview,
            force=args.force,
            use_signature=not args.no_signature,
            mat_box=args.mat_box,
        )
    return 0 if succeeded else 1


if __name__ == "__main__":
    raise SystemExit(main())
