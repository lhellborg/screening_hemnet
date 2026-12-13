"""Local web UI (FastAPI) for browsing search results — in Swedish, with a map.

Run with: hemnet-search serve   (open http://127.0.0.1:8000)
Everything runs locally; the page queries the local SQLite DB. The map uses
Leaflet (vendored) + OpenStreetMap tiles (free, no key). Type your searches in
Swedish, or click the fuzzy-word chips.
"""

from __future__ import annotations

import html
import json
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, Query
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles

from .config import Config
from .db import Database
from .embed import Embedder
from .search import Filters, search

STATIC_DIR = Path(__file__).resolve().parent / "static"
NEAR_DEFAULT_M = 2000.0  # "near a trail" when no distance filter is set

CHIPS = [
    "vacker utsikt", "sjönära", "avskilt", "jakt", "fiske", "fjällnära",
    "ski-in ski-out", "nära skidspår", "nära skoterled", "öppen spis",
    "bastu", "timmerhus", "renoveringsobjekt", "nyproducerat", "garage", "naturskönt",
]


def _km(d) -> str:
    if d is None:
        return "okänt"
    return f"{d/1000:.1f}".replace(".", ",") + " km"


def _price(p) -> str:
    return f"{int(p):,} kr".replace(",", " ") if p else "—"


_SOURCE_LABEL = {"areal": "Areal", "ludvig": "Ludvig & Co", "hemnet": "Hemnet",
                 "maklarhuset": "Mäklarhuset", "fastighetsbyran": "Fastighetsbyrån"}


_DWELL_TYPES = ("lantligt boende", "gård", "villa", "fritidshus", "radhus")
_LAND_TYPES = ("skog", "åker", "mark", "tomt", "produktionslantbruk", "lantbruk")
_HOUSE_WORDS = ("bostadshus", "boningshus", "mangårdsbyggnad", "fritidshus", "torp",
                "permanentbostad", "mangård", "bebott")
_BARE_WORDS = ("obebyggd", "obebyggt")
_LAND_WORDS = ("skogsfastighet", "skogsskifte", "skogsmark", "skogsbruksfastighet")


def _dwelling(l: dict) -> tuple[str, str, str]:
    """Flag whether a property has a habitable dwelling or is bare forest land.
    boarea/byggår aren't captured for Areal/Ludvig, so classify from type + prose.
    Returns (key, label, css-class); key is 'hus' | 'skog' | '?'."""
    typ = (l.get("type") or "").lower()
    blob = f"{typ} {(l.get('title') or '').lower()} {(l.get('description') or '').lower()}"
    if any(w in blob for w in _BARE_WORDS):
        return ("skog", "🌲 Ren skog", "dw-skog")
    if any(t in typ for t in _DWELL_TYPES) or any(w in blob for w in _HOUSE_WORDS):
        return ("hus", "🏠 Bostad", "dw-hus")
    if any(t in typ for t in _LAND_TYPES) or any(w in blob for w in _LAND_WORDS):
        return ("skog", "🌲 Ren skog", "dw-skog")
    return ("?", "⚪ Oklart", "dw-unknown")


def _nav(active: str) -> str:
    """Tab bar shared by the map and the value-list pages."""
    tabs = [("/", "karta", "🗺️ Karta"), ("/lista", "lista", "📊 Värdelista")]
    out = []
    for href, key, label in tabs:
        cls = "tab active" if key == active else "tab"
        out.append(f'<a class="{cls}" href="{href}">{label}</a>')
    return f'<nav class="tabs">{"".join(out)}</nav>'


def _source_badge(l: dict) -> str:
    src = (l.get("source") or "hemnet").lower()
    if src not in _SOURCE_LABEL:
        src = "hemnet"
    return f'<span class="src src-{src}">{html.escape(_SOURCE_LABEL[src])}</span>'


def _forest_facts(l: dict) -> list[str]:
    """Skog-specific facts (Areal): areal in ha + virkesförråd."""
    out = []
    if l.get("forest_ha"):
        out.append(f"{l['forest_ha']:g} ha")
    if l.get("timber_m3sk"):
        out.append(f"{int(l['timber_m3sk']):,} m³sk".replace(",", " "))
    return out


def _harvest_line(l: dict) -> Optional[str]:
    """Near-term timber uttag + estimated net value band from the skogsbruksplan."""
    nmin, nmax = l.get("harvest_net_min"), l.get("harvest_net_max")
    if nmin is None and nmax is None:
        return None
    vol = (f"{int(l['harvest_m3sk']):,} m³sk".replace(",", " ")
           if l.get("harvest_m3sk") else "")
    band = f"{_price(nmin)} – {_price(nmax)}"
    return f"uttag {vol} · rotnetto {band}".strip(" ·")


def _core_facts(l: dict) -> list[str]:
    """The shared 'price · boarea · tomt · rok' facts used by cards and popups."""
    return [x for x in [
        _price(l.get("price")),
        f"{int(l['living_area'])} m²" if l.get("living_area") else None,
        f"tomt {int(l['plot_area'])} m²" if l.get("plot_area") else None,
        f"{l['rooms']:g} rok" if l.get("rooms") else None,
    ] if x]


def _decimate(coords: list, max_points: int = 40) -> list:
    """Thin a polyline for display: keep at most ~max_points evenly-spaced points,
    rounded to 5 decimals (~1 m) — full-precision floats double the JSON payload."""
    if len(coords) > max_points:
        step = -(-len(coords) // max_points)  # ceil
        thinned = coords[::step]
        if thinned[-1] != coords[-1]:
            thinned.append(coords[-1])
        coords = thinned
    return [[round(lat, 5), round(lon, 5)] for lat, lon in coords]


# --------------------------------------------------------------------------
# Map marker helpers
# --------------------------------------------------------------------------
def _popup_html(l: dict) -> str:
    """A rich info-card popup for a map marker."""
    title = html.escape(l.get("title") or l.get("type") or "Bostad")
    url = html.escape(l.get("url") or "#")
    img = ""
    if l.get("image_url"):
        img = (f'<img class="pop-img" src="{html.escape(l["image_url"])}" alt="" '
               f'loading="lazy">')
    facts = " · ".join(_core_facts(l))
    line2 = " · ".join(x for x in [
        html.escape(l.get("type") or ""),
        html.escape(l.get("municipality") or ""),
        f"byggår {l['build_year']}" if l.get("build_year") else None,
        f"energiklass {html.escape(str(l['energy_class']))}" if l.get("energy_class") else None,
    ] if x)
    dist = f'⛷ {_km(l.get("dist_ski_m"))} &nbsp; 🛷 {_km(l.get("dist_scooter_m"))}'
    tax = ""
    if l.get("taxeringsvarde"):
        tax = f'taxeringsvärde {_price(l["taxeringsvarde"])}'
        if l.get("price"):
            d = l["price"] - l["taxeringsvarde"]
            tax += f' · pris − tax {"+" if d >= 0 else "−"}{abs(int(d)):,} kr'.replace(",", " ")
    fast = f'<div class="pop-sub">{html.escape(str(l["fastighet"]))}</div>' if l.get("fastighet") else ""
    src = (l.get("source") or "hemnet").lower()
    links = [f'<a href="{url}" target="_blank" rel="noopener">{_SOURCE_LABEL.get(src, "Hemnet")} ↗</a>']
    if l.get("broker_url"):
        links.append(f'<a href="{html.escape(l["broker_url"])}" target="_blank" rel="noopener">mäklarsida ↗</a>')
    forest = _forest_facts(l)
    forest_html = f'<div class="pop-sub">skog {" · ".join(forest)}</div>' if forest else ""
    harvest = _harvest_line(l)
    harvest_html = f'<div class="pop-harvest">🌲 {html.escape(harvest)}</div>' if harvest else ""
    body = "".join([
        f'<div class="pop-title">{_source_badge(l)} {title}</div>',
        f'<div class="pop-facts">{facts}</div>',
        f'<div class="pop-sub">{line2}</div>',
        forest_html,
        harvest_html,
        f'<div class="pop-dist">{dist}</div>',
        (f'<div class="pop-sub">{tax}</div>' if tax else ""),
        fast,
        f'<div class="pop-links">{" · ".join(links)}</div>',
        '<div class="pop-note">ungefärligt läge</div>',
    ])
    return f'<div class="pop">{img}<div class="pop-body">{body}</div></div>'


def _spread_overlaps(markers: list[dict]) -> list[dict]:
    """Fan out markers that share an identical (approximate/kommun-centroid) position
    so each object gets its own visible, clickable pin instead of stacking on one point.
    Uses a deterministic sunflower spiral (stable across reloads)."""
    import math
    from collections import defaultdict

    groups: dict[tuple, list[dict]] = defaultdict(list)
    for m in markers:
        groups[(m["lat"], m["lon"])].append(m)
    for (lat, lon), grp in groups.items():
        if len(grp) <= 1:
            continue
        coslat = math.cos(math.radians(lat)) or 1.0
        for i, m in enumerate(sorted(grp, key=lambda x: str(x["id"]))):
            ang = i * 2.399963229728653  # golden angle
            rad = 0.0022 * math.sqrt(i + 0.5)  # ~0.2 km inner, grows with count
            m["lat"] = round(lat + rad * math.cos(ang), 5)
            m["lon"] = round(lon + rad * math.sin(ang) / coslat, 5)
    return markers


def _marker(l: dict, thr_ski: float, thr_scooter: float) -> dict:
    ds, dsc = l.get("dist_ski_m"), l.get("dist_scooter_m")
    near = (ds is not None and ds <= thr_ski) or (dsc is not None and dsc <= thr_scooter)
    return {
        "id": l["id"],
        "lat": round(l["lat"], 5),
        "lon": round(l["lon"], 5),
        "near": near,
        "popup": _popup_html(l),
    }


MAP_JS = """
<script>
(function () {
  L.Icon.Default.imagePath = "/static/images/";
  var data = JSON.parse(document.getElementById("markers").textContent || "[]");
  // Canvas renderer: thousands of trail polylines + markers as SVG nodes make the
  // browser crawl; on canvas they draw in one pass.
  var map = L.map("map", { scrollWheelZoom: true, preferCanvas: true });
  window.hemnetMap = map;
  L.tileLayer("https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png", {
    maxZoom: 18,
    attribution: '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a>'
  }).addTo(map);

  var byId = {}, latlngs = [];
  data.forEach(function (m) {
    var mk = L.circleMarker([m.lat, m.lon], {
      radius: 7, weight: 2, color: "#ffffff",
      fillColor: m.near ? "#2e9e4f" : "#2b6cb0", fillOpacity: 0.9
    }).addTo(map);
    mk.bindPopup(m.popup, { maxWidth: 300, minWidth: 250, className: "objpop" });
    mk.on("click", function () { highlight(m.id); });
    byId[m.id] = mk;
    latlngs.push([m.lat, m.lon]);
  });
  if (latlngs.length) map.fitBounds(latlngs, { padding: [30, 30] });
  else map.setView([62.5, 15.5], 6);

  document.querySelectorAll(".card").forEach(function (c) {
    c.addEventListener("click", function (e) {
      if (e.target.closest("a")) return;
      var mk = byId[c.dataset.id];
      if (mk) { map.panTo(mk.getLatLng()); mk.openPopup(); }
    });
  });
  function highlight(id) {
    // Highlight the matching card but DON'T scroll — stay on the map.
    var c = document.querySelector('.card[data-id="' + id + '"]');
    if (!c) return;
    document.querySelectorAll(".card.hl").forEach(function (x) { x.classList.remove("hl"); });
    c.classList.add("hl");
  }

  // Trails overlay (loaded on demand for the current view)
  var trailLayer = L.layerGroup(), trailsOn = false;
  function loadTrails() {
    if (!trailsOn) return;
    var b = map.getBounds();
    fetch("/api/trails?s=" + b.getSouth() + "&w=" + b.getWest() +
          "&n=" + b.getNorth() + "&e=" + b.getEast())
      .then(function (r) { return r.json(); })
      .then(function (t) {
        trailLayer.clearLayers();
        (t.ski || []).forEach(function (ln) {
          L.polyline(ln, { color: "#2b6cb0", weight: 2, opacity: 0.6 }).addTo(trailLayer);
        });
        (t.scooter || []).forEach(function (ln) {
          L.polyline(ln, { color: "#c0392b", weight: 2, opacity: 0.6 }).addTo(trailLayer);
        });
        (t.downhill || []).forEach(function (ln) {
          L.polyline(ln, { color: "#e67e22", weight: 3, opacity: 0.8 }).addTo(trailLayer);
        });
        (t.lift || []).forEach(function (ln) {
          L.polyline(ln, { color: "#000000", weight: 2, opacity: 0.8, dashArray: "4 4" }).addTo(trailLayer);
        });
      });
  }
  map.on("moveend", loadTrails);

  var Toggle = L.Control.extend({
    options: { position: "topright" },
    onAdd: function () {
      var d = L.DomUtil.create("div", "leaflet-bar trail-toggle");
      d.innerHTML = '<label><input type="checkbox" id="trailchk"> visa leder &amp; liftar</label>' +
        '<div class="trail-legend">' +
        '<span style="color:#2b6cb0">— skidspår</span> ' +
        '<span style="color:#c0392b">— skoterled</span> ' +
        '<span style="color:#e67e22">— utförsåkning</span> ' +
        '<span style="color:#000">--- skidlift</span></div>';
      L.DomEvent.disableClickPropagation(d);
      return d;
    }
  });
  map.addControl(new Toggle());
  document.getElementById("trailchk").addEventListener("change", function (e) {
    trailsOn = e.target.checked;
    if (trailsOn) { trailLayer.addTo(map); loadTrails(); }
    else { map.removeLayer(trailLayer); }
  });
})();
</script>
"""


PAGE = """<!doctype html>
<html lang="sv"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Hemnet-sök (lokal)</title>
<link rel="stylesheet" href="/static/leaflet.css">
<script src="/static/leaflet.js"></script>
<style>
  :root {{ color-scheme: light dark; }}
  * {{ box-sizing: border-box; }}
  body {{ font-family: system-ui, sans-serif; margin: 0; background: #f4f6f4; color: #1a1a1a; }}
  header {{ background: #2b5d34; color: #fff; padding: 18px 24px; }}
  header h1 {{ margin: 0; font-size: 20px; font-weight: 600; }}
  header p {{ margin: 4px 0 0; font-size: 13px; opacity: .85; }}
  .tabs {{ display: flex; gap: 8px; margin-top: 13px; }}
  .tabs .tab {{ color: #eaf3ea; text-decoration: none; font-size: 14px; font-weight: 600;
       padding: 7px 15px; border-radius: 999px; background: rgba(255,255,255,.13); }}
  .tabs .tab:hover {{ background: rgba(255,255,255,.24); }}
  .tabs .tab.active {{ background: #fff; color: #2b5d34; }}
  form {{ background: #fff; padding: 18px 24px; border-bottom: 1px solid #e3e3e3; }}
  .searchrow {{ display: flex; gap: 10px; }}
  .searchrow input[type=text] {{ flex: 1; padding: 11px 12px; font-size: 15px;
       border: 1px solid #bcc; border-radius: 8px; }}
  button.go {{ background: #2b5d34; color: #fff; border: 0; padding: 0 22px; border-radius: 8px;
       font-size: 15px; font-weight: 600; cursor: pointer; }}
  .chips {{ margin: 12px 0 4px; display: flex; flex-wrap: wrap; gap: 7px; }}
  .chip {{ border: 1px solid #c4d3c4; background: #eef4ee; color: #2b5d34; border-radius: 999px;
       padding: 5px 12px; font-size: 13px; cursor: pointer; user-select: none; }}
  .chip.active {{ background: #2b5d34; color: #fff; border-color: #2b5d34; }}
  .filters {{ display: grid; gap: 14px 18px; margin-top: 14px;
       grid-template-columns: repeat(auto-fit, minmax(190px, 1fr)); align-items: end; }}
  label {{ display: block; font-size: 12px; color: #555; margin-bottom: 4px; }}
  input[type=number], select {{ width: 100%; padding: 8px; border: 1px solid #ccc;
       border-radius: 6px; font-size: 14px; }}
  input[type=range] {{ width: 100%; accent-color: #2b5d34; }}
  .rangeval {{ font-weight: 600; color: #2b5d34; }}
  main {{ padding: 18px 24px; max-width: 1000px; }}
  #map {{ height: 440px; border-radius: 12px; margin: 4px 0 18px; z-index: 0; }}
  .trail-toggle {{ background: #fff; padding: 5px 8px; font-size: 12px; }}
  .trail-legend {{ margin-top: 4px; font-size: 11px; font-weight: 600; line-height: 1.5; }}
  .trail-legend span {{ margin-right: 6px; white-space: nowrap; }}
  .objpop .leaflet-popup-content {{ margin: 0; width: 258px !important; }}
  .pop-img {{ width: 100%; height: 140px; object-fit: cover; display: block; border-radius: 12px 12px 0 0; }}
  .pop-body {{ padding: 9px 12px 11px; }}
  .pop-title {{ font-weight: 700; font-size: 14px; margin-bottom: 3px; line-height: 1.25; }}
  .pop-facts {{ font-size: 13px; color: #222; }}
  .pop-sub {{ font-size: 12px; color: #555; margin-top: 2px; }}
  .pop-dist {{ font-size: 12px; color: #1e4527; margin-top: 6px; font-weight: 600; }}
  .pop-harvest {{ font-size: 12px; color: #7a4a12; margin-top: 4px; font-weight: 600; }}
  .harvest {{ background: #fbeee0; color: #7a4a12; border-radius: 8px; padding: 6px 11px;
       font-size: 13px; font-weight: 600; margin: 6px 0; display: inline-block; }}
  .pop-links {{ margin-top: 8px; font-size: 13px; }}
  .pop-links a {{ color: #2b5d34; font-weight: 600; text-decoration: none; }}
  .pop-note {{ font-size: 11px; color: #999; margin-top: 6px; }}
  .meta {{ color: #555; font-size: 14px; margin-bottom: 14px; }}
  .card {{ background: #fff; border: 1px solid #e3e3e3; border-radius: 12px; padding: 15px 17px;
       margin-bottom: 13px; cursor: pointer; }}
  .card.hl {{ outline: 2px solid #2b5d34; }}
  .card h3 {{ margin: 0 0 5px; font-size: 17px; }}
  a.listing {{ color: #2b5d34; text-decoration: none; }}
  a.listing:hover {{ text-decoration: underline; }}
  .facts {{ color: #222; font-size: 14px; margin: 3px 0 9px; }}
  .dist {{ display: flex; gap: 10px; flex-wrap: wrap; margin: 8px 0; }}
  .dist span {{ background: #eef4ee; color: #1e4527; border-radius: 8px; padding: 5px 11px;
       font-size: 13px; font-weight: 600; }}
  .dist span.far {{ background: #f3eeee; color: #7a5a5a; }}
  .dist span.unknown {{ background: #f0f0f0; color: #888; font-weight: 400; }}
  .snippet {{ color: #444; font-size: 13px; line-height: 1.5; margin: 8px 0 0; }}
  a.broker {{ display: inline-block; margin-top: 9px; font-size: 13px; color: #2b5d34; font-weight: 600; text-decoration: none; }}
  a.broker:hover {{ text-decoration: underline; }}
  .rel {{ float: right; font-size: 12px; color: #888; }}
  .src {{ font-size: 11px; font-weight: 700; padding: 1px 7px; border-radius: 999px;
       vertical-align: middle; letter-spacing: .02em; }}
  .src-hemnet {{ background: #eef4ee; color: #2b5d34; }}
  .src-areal {{ background: #fbeee0; color: #a5591b; }}
  .src-ludvig {{ background: #e6eef7; color: #1d4e89; }}
  .src-maklarhuset {{ background: #f0e6f2; color: #6b2b7a; }}
  .src-fastighetsbyran {{ background: #fde8e8; color: #b0341d; }}
  footer {{ padding: 16px 24px; color: #888; font-size: 12px; }}
</style></head>
<body>
<header>
  <h1>🏡 Hemnet-sök</h1>
  <p>Lokal, gratis sökning med karta — skriv på svenska, eller klicka på orden nedan.</p>
  {nav}
</header>
<form method="get" action="/" id="searchform">
  <div class="searchrow">
    <input type="text" name="q" id="q" value="{q}" placeholder="t.ex. avskilt fritidshus med utsikt och egen jaktmark">
    <button class="go" type="submit">Sök</button>
  </div>
  <div class="chips" id="chips">{chips}</div>
  <div class="filters">
    <div><label>Max pris (kr)</label><input type="number" name="max_price" value="{max_price}" step="50000" min="0"></div>
    <div><label>Min boarea (m²)</label><input type="number" name="min_area" value="{min_area}" step="5" min="0"></div>
    <div><label>Min tomt (m²)</label><input type="number" name="min_plot" value="{min_plot}" step="100" min="0"></div>
    <div><label>Typ</label><select name="typ">{typeopts}</select></div>
    <div><label>Källa</label><select name="kalla">{kallaopts}</select></div>
    <div>
      <label>Max avstånd till <b>skidspår</b>: <span class="rangeval" id="skival">{ski_label}</span></label>
      <input type="range" name="near_ski" id="near_ski" min="0" max="15" step="0.5" value="{near_ski}" oninput="updRange('ski')">
    </div>
    <div>
      <label>Max avstånd till <b>skoterled</b>: <span class="rangeval" id="scooterval">{scooter_label}</span></label>
      <input type="range" name="near_scooter" id="near_scooter" min="0" max="15" step="0.5" value="{near_scooter}" oninput="updRange('scooter')">
    </div>
  </div>
</form>
<main>
  <div class="meta">{meta}</div>
  {map_block}
  {cards}
</main>
<footer>Bostadsdata från Hemnets publika sidor (personligt bruk). Lägen är ungefärliga.
  Karta &amp; leder &copy; OpenStreetMap-bidragsgivare.</footer>
<script>
  function syncChips() {{
    var q = document.getElementById('q').value.toLowerCase();
    document.querySelectorAll('.chip').forEach(function (c) {{
      c.classList.toggle('active', q.indexOf(c.dataset.word.toLowerCase()) !== -1);
    }});
  }}
  document.querySelectorAll('.chip').forEach(function (c) {{
    c.addEventListener('click', function () {{
      var box = document.getElementById('q'); var w = c.dataset.word; var cur = box.value.trim();
      if (cur.toLowerCase().indexOf(w.toLowerCase()) !== -1) {{
        box.value = cur.replace(new RegExp(w, 'i'), '').replace(/\\s{{2,}}/g, ' ').replace(/^[,\\s]+|[,\\s]+$/g, '');
      }} else {{ box.value = cur ? (cur + ', ' + w) : w; }}
      syncChips(); box.focus();
    }});
  }});
  function updRange(which) {{
    var v = parseFloat(document.getElementById('near_' + which).value);
    document.getElementById(which + 'val').textContent = v <= 0 ? 'valfritt' : ('≤ ' + v.toString().replace('.', ',') + ' km');
  }}
  syncChips();
</script>
{map_js}
</body></html>"""


def _chip_html(active_query: str) -> str:
    ql = active_query.lower()
    out = []
    for w in CHIPS:
        cls = "chip active" if w.lower() in ql else "chip"
        out.append(f'<span class="{cls}" data-word="{html.escape(w)}">{html.escape(w)}</span>')
    return "".join(out)


def _type_options(selected: str) -> str:
    opts = [("", "Alla typer"), ("Villa", "Villa"), ("Fritidshus", "Fritidshus"),
            ("Tomt", "Tomt"), ("Gård", "Gård"), ("Lägenhet", "Lägenhet")]
    out = []
    for val, label in opts:
        sel = " selected" if val and val.lower() in selected.lower() else ""
        out.append(f'<option value="{html.escape(val)}"{sel}>{label}</option>')
    return "".join(out)


def _kalla_options(selected: str) -> str:
    out = []
    for val, label in [("", "Alla källor"), ("hemnet", "Hemnet"), ("areal", "Areal"),
                       ("ludvig", "Ludvig & Co"), ("maklarhuset", "Mäklarhuset"),
                       ("fastighetsbyran", "Fastighetsbyrån")]:
        sel = " selected" if val == selected else ""
        out.append(f'<option value="{val}"{sel}>{label}</option>')
    return "".join(out)


def _range_label(v: float) -> str:
    return "valfritt" if v <= 0 else f"≤ {str(v).rstrip('0').rstrip('.').replace('.', ',')} km"


def _card(r) -> str:
    l = r.listing
    title = html.escape(l.get("title") or l.get("type") or "Bostad")
    facts = " · ".join(_core_facts(l) + [x for x in [
        html.escape(l.get("type") or ""),
        html.escape(f"{l.get('municipality') or ''}".strip()),
    ] if x])

    def dist_span(label: str, icon: str, d) -> str:
        if d is None:
            return f'<span class="unknown">{icon} {label}: okänt</span>'
        cls = "" if d <= 5000 else "far"
        return f'<span class="{cls}">{icon} {label}: {_km(d)}</span>'

    dist = (f'<div class="dist">{dist_span("skidspår", "⛷", r.dist_ski_m)}'
            f'{dist_span("skoterled", "🛷", r.dist_scooter_m)}</div>')
    rel = f'<span class="rel">relevans {r.score:.2f}</span>' if r.score else ""
    gap = None
    if l.get("price") and l.get("taxeringsvarde"):
        d = l["price"] - l["taxeringsvarde"]
        gap = ("pris − taxeringsvärde " + ("+" if d >= 0 else "−")
               + f"{abs(int(d)):,} kr".replace(",", " "))
    forest = _forest_facts(l)
    extra = " · ".join(x for x in [
        ("skog " + " · ".join(forest)) if forest else None,
        f"byggår {l['build_year']}" if l.get("build_year") else None,
        f"energiklass {html.escape(str(l['energy_class']))}" if l.get("energy_class") else None,
        f"taxeringsvärde {_price(l['taxeringsvarde'])}" if l.get("taxeringsvarde") else None,
        gap,
        f"fastighet {html.escape(str(l['fastighet']))}" if l.get("fastighet") else None,
    ] if x)
    extra_html = f'<div class="facts" style="color:#555">{extra}</div>' if extra else ""
    harvest = _harvest_line(l)
    harvest_html = f'<div class="harvest">🌲 {html.escape(harvest)}</div>' if harvest else ""
    broker = (f'<a class="broker" href="{html.escape(l["broker_url"])}" target="_blank" '
              f'rel="noopener">mäklarsida ↗</a>') if l.get("broker_url") else ""
    snippet = html.escape((l.get("description") or "")[:300])
    llm = f'<div class="snippet">🤖 {html.escape(r.llm_answer)}</div>' if r.llm_answer else ""
    return f"""<div class="card" data-id="{html.escape(str(l.get('id')))}">{rel}
      <h3>{_source_badge(l)} <a class="listing" href="{html.escape(l.get('url') or '#')}" target="_blank" rel="noopener">{title}</a></h3>
      <div class="facts">{facts}</div>
      {extra_html}
      {harvest_html}
      {dist}
      <p class="snippet">{snippet}</p>
      {llm}
      {broker}
    </div>"""


LIST_CSS = """
*{box-sizing:border-box}
body{font-family:system-ui,-apple-system,sans-serif;margin:0;background:#f4f6f4;color:#1a1a1a}
header{background:#2b5d34;color:#fff;padding:18px 24px}
header h1{margin:0;font-size:20px;font-weight:600}
header p{margin:4px 0 0;font-size:13px;opacity:.85}
.tabs{display:flex;gap:8px;margin-top:13px}
.tabs .tab{color:#eaf3ea;text-decoration:none;font-size:14px;font-weight:600;padding:7px 15px;border-radius:999px;background:rgba(255,255,255,.13)}
.tabs .tab:hover{background:rgba(255,255,255,.24)}
.tabs .tab.active{background:#fff;color:#2b5d34}
main{padding:18px 28px;max-width:none}
.meta{color:#555;font-size:14px;margin-bottom:14px}
.filters{display:flex;gap:7px;flex-wrap:wrap;align-items:center;margin-bottom:10px}
.flabel{font-size:11px;text-transform:uppercase;letter-spacing:.05em;color:#777;font-weight:600;margin-right:4px;min-width:62px}
.fl{font-size:13px;font-weight:600;text-decoration:none;color:#2b5d34;background:#eef4ee;border:1px solid #c4d3c4;border-radius:999px;padding:5px 12px}
.fl.active{background:#2b5d34;color:#fff;border-color:#2b5d34}
.tiles{display:flex;flex-wrap:wrap;gap:12px;margin-bottom:18px}
.tile{background:#fff;border:1px solid #e3e3e3;border-radius:10px;padding:11px 15px;min-width:120px}
.tile .k{font-size:11px;text-transform:uppercase;letter-spacing:.05em;color:#777;margin-bottom:4px}
.tile .v{font-size:20px;font-weight:650;font-variant-numeric:tabular-nums}
.tile .v small{font-size:12px;color:#777;font-weight:500}
.tablewrap{overflow-x:auto;background:#fff;border:1px solid #e3e3e3;border-radius:12px}
table{border-collapse:collapse;width:100%;min-width:920px;font-size:14px}
thead th{position:sticky;top:0;background:#fff;text-align:left;font-size:11px;text-transform:uppercase;letter-spacing:.04em;color:#777;font-weight:600;padding:11px 13px;border-bottom:2px solid #e3e3e3;white-space:nowrap;cursor:pointer;user-select:none}
thead th.num{text-align:right}
thead th:hover{color:#2b5d34}
th .arw{opacity:.55;font-size:9px;margin-left:3px}
tbody td{padding:10px 13px;border-bottom:1px solid #eee;vertical-align:middle}
tbody tr:hover{background:#eef4ee}
.num{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}
.rank{color:#999;text-align:right;font-variant-numeric:tabular-nums}
.obj a{color:#1a1a1a;text-decoration:none;font-weight:600}
.obj a:hover{color:#2b5d34;text-decoration:underline}
.obj .m{display:flex;gap:7px;align-items:center;margin-top:3px;flex-wrap:wrap}
.obj .m .mkl{color:#2b5d34;text-decoration:none;font-size:12px;font-weight:600}
.obj .m .mkl:hover{text-decoration:underline}
.typ{font-size:12px;color:#777}
.lage{white-space:nowrap}.lage .c{color:#888;font-size:12px}
.src{font-size:10px;font-weight:700;padding:1px 7px;border-radius:999px}
.dw{font-size:11px;font-weight:700;padding:1px 8px;border-radius:999px;white-space:nowrap}
.dw-hus{background:#e5f0e7;color:#1f6b39}
.dw-skog{background:#efe6d6;color:#7a5a1b}
.dw-unknown{background:#eee;color:#777}
.src-hemnet{background:#eef4ee;color:#2b5d34}
.src-areal{background:#fbeee0;color:#a5591b}
.src-ludvig{background:#e6eef7;color:#1d4e89}
.src-maklarhuset{background:#f0e6f2;color:#6b2b7a}
.src-fastighetsbyran{background:#fde8e8;color:#b0341d}
.kvot{position:relative;min-width:92px}
.kvot .bar{position:absolute;left:13px;right:13px;bottom:3px;height:3px;background:#e6e6e6;border-radius:2px}
.kvot .bar i{position:absolute;left:0;top:0;bottom:0;background:#2b5d34;border-radius:2px}
.kvot .v{font-weight:700}
.kvot.hi .v{color:#2b5d34}.kvot.lo .v{color:#999}
.foot{margin:18px 0 40px;color:#777;font-size:12.5px;max-width:72ch}
.foot b{color:#333}
"""

LIST_JS = """
(function(){
  var tb=document.querySelector('tbody'); if(!tb) return;
  var dir={};
  document.querySelectorAll('th[data-c]').forEach(function(th){
    th.addEventListener('click',function(){
      var c=+th.dataset.c, type=th.dataset.t, d=dir[c]=-(dir[c]||1);
      var rows=[].slice.call(tb.rows);
      rows.sort(function(a,b){
        if(type==='n') return (parseFloat(a.cells[c].dataset.v)-parseFloat(b.cells[c].dataset.v))*d;
        return a.cells[c].textContent.localeCompare(b.cells[c].textContent,'sv')*d;
      });
      rows.forEach(function(r,i){r.cells[0].textContent=i+1; tb.appendChild(r);});
      document.querySelectorAll('th .arw').forEach(function(a){a.textContent='';});
      var arw=th.querySelector('.arw'); if(arw) arw.textContent=d<0?'▼':'▲';
    });
  });
})();
"""


def _render_lista(rows: list[dict], kalla: str, minkvot: str, mk_val: float,
                  innehall: str) -> str:
    """The 'Värdelista' page: valued objects ranked by kvot (rotnetto medel ÷ pris)."""
    import statistics

    for r in rows:
        r["kvot"] = ((r["harvest_net_min"] + r["harvest_net_max"]) / 2) / r["price"]
    if mk_val > 0:
        rows = [r for r in rows if r["kvot"] >= mk_val]
    rows.sort(key=lambda r: r["kvot"], reverse=True)
    kmax = max((r["kvot"] for r in rows), default=1) or 1
    kvots = [r["kvot"] for r in rows]
    median = statistics.median(kvots) if kvots else 0.0
    hi = max(kvots) if kvots else 0.0
    total_med = sum((r["harvest_net_min"] + r["harvest_net_max"]) / 2 for r in rows)

    def kv(x):
        return f"{x:.2f}".replace(".", ",")

    def _grp(v):
        return f"{round(v):,}".replace(",", " ")

    trs = []
    for i, r in enumerate(rows, 1):
        k = r["kvot"]
        tier = "hi" if k >= 0.30 else ("lo" if k < 0.12 else "")
        w = max(3, round(k / kmax * 100))
        title = html.escape(r.get("title") or r.get("type") or "Objekt")
        url = html.escape(r.get("url") or "#")
        lage = html.escape(r.get("municipality") or "—")
        if r.get("county"):
            lage += f' <span class="c">· {html.escape(str(r["county"]))}</span>'
        ha, m3sk = r.get("forest_ha"), r.get("harvest_m3sk")
        ha_v = f'<td class="num" data-v="{ha or 0}">{_grp(ha) if ha else "—"}</td>'
        uttag_v = f'<td class="num" data-v="{m3sk or 0}">{_grp(m3sk) if m3sk else "—"}</td>'
        # Broker page: Hemnet stores it separately; for Areal/Ludvig the listing url is it.
        broker = r.get("broker_url") or (
            r.get("url") if (r.get("source") or "").lower() in ("areal", "ludvig") else None)
        mkl = (f' · <a class="mkl" href="{html.escape(broker)}" target="_blank" '
               f'rel="noopener">mäklarsida ↗</a>') if broker else ""
        _dk, dlabel, dcls = _dwelling(r)
        flag = f'<span class="dw {dcls}">{dlabel}</span>'
        trs.append(
            f'<tr><td class="rank">{i}</td>'
            f'<td class="obj"><a href="{url}" target="_blank" rel="noopener">{title}</a>'
            f'<div class="m">{flag}{_source_badge(r)}<span class="typ">{html.escape(r.get("type") or "")}</span>{mkl}</div></td>'
            f'<td class="lage">{lage}</td>'
            f'{ha_v}'
            f'<td class="num" data-v="{r["price"]}">{_price(r["price"])}</td>'
            f'{uttag_v}'
            f'<td class="num" data-v="{r["harvest_net_min"]}">{_price(r["harvest_net_min"])}</td>'
            f'<td class="num" data-v="{r["harvest_net_max"]}">{_price(r["harvest_net_max"])}</td>'
            f'<td class="num kvot {tier}" data-v="{k:.4f}"><span class="v">{kv(k)}</span>'
            f'<span class="bar"><i style="width:{w}%"></i></span></td></tr>'
        )

    def _href(k, mk, inh):
        parts = (([f"kalla={k}"] if k else []) + ([f"minkvot={mk}"] if mk else [])
                 + ([f"innehall={inh}"] if inh else []))
        return "/lista" + ("?" + "&".join(parts) if parts else "")

    def src_link(val, label):
        cls = "fl active" if kalla == val else "fl"
        return f'<a class="{cls}" href="{_href(val, minkvot, innehall)}">{label}</a>'

    def kvot_link(val, label):
        cls = "fl active" if minkvot == val else "fl"
        return f'<a class="{cls}" href="{_href(kalla, val, innehall)}">{label}</a>'

    def inh_link(val, label):
        cls = "fl active" if innehall == val else "fl"
        return f'<a class="{cls}" href="{_href(kalla, minkvot, val)}">{label}</a>'

    src_filters = "".join([src_link("", "Alla"), src_link("areal", "Areal"),
                           src_link("ludvig", "Ludvig & Co"), src_link("maklarhuset", "Mäklarhuset"),
                           src_link("fastighetsbyran", "Fastighetsbyrån"), src_link("hemnet", "Hemnet")])
    kvot_filters = "".join([kvot_link("", "Alla"), kvot_link("0.1", "≥ 0,10"),
                            kvot_link("0.15", "≥ 0,15"), kvot_link("0.2", "≥ 0,20"),
                            kvot_link("0.3", "≥ 0,30")])
    inh_filters = "".join([inh_link("", "Alla"), inh_link("hus", "🏠 Med bostad"),
                           inh_link("skog", "🌲 Ren skog")])
    return f"""<!doctype html><html lang="sv"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Värdelista — Hemnet-sök</title><style>{LIST_CSS}</style></head><body>
<header><h1>🏡 Hemnet-sök</h1>
  <p>Skogsfastigheter rankade på kvot — näravverkningens rotnetto i relation till pris.</p>
  {_nav("lista")}
</header>
<main>
  <div class="filters"><span class="flabel">Innehåll</span>{inh_filters}</div>
  <div class="filters"><span class="flabel">Källa</span>{src_filters}</div>
  <div class="filters"><span class="flabel">Min kvot</span>{kvot_filters}</div>
  <div class="tiles">
    <div class="tile"><div class="k">Objekt</div><div class="v">{len(rows)}</div></div>
    <div class="tile"><div class="k">Median kvot</div><div class="v">{kv(median)}</div></div>
    <div class="tile"><div class="k">Högsta kvot</div><div class="v">{kv(hi)}</div></div>
    <div class="tile"><div class="k">Σ rotnetto (medel)</div><div class="v">{total_med/1e6:.0f}<small> Mkr</small></div></div>
  </div>
  <div class="meta">Kvot = rotnetto (medel av min–max) ÷ pris. Klicka på en kolumnrubrik för att sortera om.</div>
  <div class="tablewrap"><table>
    <thead><tr>
      <th class="rank">#</th>
      <th data-c="1" data-t="s">Objekt<span class="arw"></span></th>
      <th data-c="2" data-t="s">Läge<span class="arw"></span></th>
      <th class="num" data-c="3" data-t="n">Areal (ha)<span class="arw"></span></th>
      <th class="num" data-c="4" data-t="n">Pris<span class="arw"></span></th>
      <th class="num" data-c="5" data-t="n">Uttag (m³sk)<span class="arw"></span></th>
      <th class="num" data-c="6" data-t="n">Rotnetto min<span class="arw"></span></th>
      <th class="num" data-c="7" data-t="n">Rotnetto max<span class="arw"></span></th>
      <th class="num" data-c="8" data-t="n">Kvot<span class="arw">▼</span></th>
    </tr></thead>
    <tbody>{"".join(trs)}</tbody>
  </table></div>
  <p class="foot"><b>Om siffrorna:</b> rotnetto är brutto över planperioden ur skogsbruksplanens
  huggningsklasser (S1/S2 slutavverkning, G1/G2 gallring; S3 = naturvård, ej medräknat) med Södras
  prisindex för Götaland som schablon. Min = allt uttag som massaved, max = hög timmerandel. Kvoten
  är en screening-signal, inte en färdig värdering.</p>
</main>
<script>{LIST_JS}</script>
</body></html>"""


def create_app(cfg: Config) -> FastAPI:
    app = FastAPI(title="Hemnet-sök")
    if STATIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
    embedder = Embedder(cfg.embeddings_model)  # load model once

    def _int(v: Optional[str]):
        try:
            return int(float(v)) if v not in (None, "") else None
        except ValueError:
            return None

    def _float(v: Optional[str]):
        try:
            return float(v) if v not in (None, "") else None
        except ValueError:
            return None

    trail_cache: dict[tuple, dict] = {}

    @app.get("/api/trails")
    def trails(s: float, w: float, n: float, e: float):
        key = (round(s, 2), round(w, 2), round(n, 2), round(e, 2))
        if key in trail_cache:
            return trail_cache[key]
        with Database(cfg.db_path) as db:
            rows = db.trails_in_bbox(s, w, n, e)
        # Zoom-aware budget: a wide view can't show per-trail detail anyway, so ship
        # fewer lines with fewer points; zoomed in, ship the full detail.
        span = max(n - s, e - w)
        if span >= 4:        # county+ overview
            cap, max_points = 3000, 12
        elif span >= 1.5:    # region
            cap, max_points = 6000, 25
        else:                # local
            cap, max_points = 8000, 40
        # If the view holds more trails than we want to ship, sample EVENLY across
        # them (not the first N) so coverage is spread over the whole map, not a belt.
        if len(rows) > cap:
            step = -(-len(rows) // cap)  # ceil
            rows = rows[::step]
        out: dict[str, list] = {"ski": [], "scooter": [], "downhill": [], "lift": []}
        for t in rows:
            if t["kind"] in out:
                out[t["kind"]].append(_decimate(t["coords"], max_points))
        if len(trail_cache) > 64:
            trail_cache.clear()
        trail_cache[key] = out
        return out

    @app.get("/lista", response_class=HTMLResponse)
    def lista(kalla: str = Query(""), minkvot: str = Query(""), innehall: str = Query("")):
        with Database(cfg.db_path) as db:
            rows = [dict(r) for r in db.valued_listings()]
        if kalla:
            rows = [r for r in rows if (r.get("source") or "").lower() == kalla.lower()]
        if innehall in ("hus", "skog"):
            rows = [r for r in rows if _dwelling(r)[0] == innehall]
        try:
            mk_val = float(minkvot.replace(",", ".")) if minkvot else 0.0
        except ValueError:
            mk_val = 0.0
        return HTMLResponse(_render_lista(rows, kalla, minkvot, mk_val, innehall),
                            headers={"Cache-Control": "no-store"})

    @app.get("/", response_class=HTMLResponse)
    def home(
        q: str = Query(""),
        max_price: str = Query(""),
        min_area: str = Query(""),
        min_plot: str = Query(""),
        typ: str = Query(""),
        kalla: str = Query(""),
        near_ski: str = Query("0"),
        near_scooter: str = Query("0"),
    ) -> str:
        ski_km = _float(near_ski) or 0.0
        scooter_km = _float(near_scooter) or 0.0
        thr_ski = ski_km * 1000 if ski_km > 0 else NEAR_DEFAULT_M
        thr_scooter = scooter_km * 1000 if scooter_km > 0 else NEAR_DEFAULT_M
        filters = Filters(
            max_price=_int(max_price),
            min_living_area=_float(min_area),
            min_plot_area=_float(min_plot),
            types=[typ] if typ else [],
            source=kalla or None,
            max_dist_ski_m=ski_km * 1000 if ski_km > 0 else None,
            max_dist_scooter_m=scooter_km * 1000 if scooter_km > 0 else None,
        )
        has_criteria = bool(q) or any([
            filters.max_price, filters.min_living_area, filters.min_plot_area,
            filters.types, filters.source, filters.max_dist_ski_m, filters.max_dist_scooter_m,
        ])

        results = []
        markers = []
        if has_criteria:
            with Database(cfg.db_path) as db:
                results = search(cfg, db, q, filters, limit=80, embedder=embedder)
            markers = _spread_overlaps([_marker(r.listing, thr_ski, thr_scooter)
                       for r in results if r.listing.get("lat") is not None])
            meta = (f"{len(results)} träffar" + (f' för “{html.escape(q)}”' if q else "")
                    + f" · {len(markers)} på kartan")
        else:
            with Database(cfg.db_path) as db:
                rows = [dict(x) for x in db.listings_for_map()]
            markers = _spread_overlaps([_marker(x, thr_ski, thr_scooter) for x in rows])
            meta = (f"Alla {len(markers)} objekt på kartan — sök eller filtrera ovan "
                    "för att smalna av.")

        cards = "".join(_card(r) for r in results)
        if has_criteria and not results:
            cards = ('<div class="meta">Inga träffar. Har du kört '
                     '<code>hemnet-search ingest</code>? Prova att ta bort några filter.</div>')

        map_block = ('<script id="markers" type="application/json">'
                     + json.dumps(markers) + '</script>\n<div id="map"></div>')

        page = PAGE.format(
            nav=_nav("karta"),
            q=html.escape(q),
            chips=_chip_html(q),
            max_price=html.escape(max_price),
            min_area=html.escape(min_area),
            min_plot=html.escape(min_plot),
            typeopts=_type_options(typ),
            kallaopts=_kalla_options(kalla),
            near_ski=html.escape(near_ski or "0"),
            near_scooter=html.escape(near_scooter or "0"),
            ski_label=_range_label(ski_km),
            scooter_label=_range_label(scooter_km),
            meta=meta,
            map_block=map_block,
            cards=cards,
            map_js=MAP_JS,
        )
        # Never let the browser serve a stale map — always reflect the live DB.
        return HTMLResponse(page, headers={"Cache-Control": "no-store"})

    return app
