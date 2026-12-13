"""Fetch gård/skog objects in Götaland from Fastighetsbyrån (fastighetsbyran.com).

A large general broker with many forest/farm objects. The gård category is enumerable
per county at `/sv/sverige/till-salu/gard/<lan>`, and object pages are server-rendered
with the facts plus a directly-linked skogsbruksplan on media.fastighetsbyran.se (a
`/Fil/<id>` URL — served only with a Referer, handled by the forestry plan step).
Objects upsert into the shared listings table tagged `source = 'fastighetsbyran'`.
"""

from __future__ import annotations

import html as _html
import re
from typing import Any, Optional

import httpx

from .config import Config
from .db import Database
from .geocode import geocode_place
from .http import FetchBlocked, PoliteClient

BASE = "https://www.fastighetsbyran.com"
GEO_UA = "hemnet-search/0.1 (personal, non-commercial)"

# Götaland county URL-slug -> landskap (matches focus_counties / other sources).
GOTALAND_LAN = {
    "skane-lan": "Skåne", "blekinge-lan": "Blekinge", "hallands-lan": "Halland",
    "kronobergs-lan": "Småland", "kalmar-lan": "Småland", "jonkopings-lan": "Småland",
    "vastra-gotalands-lan": "Västergötland", "ostergotlands-lan": "Östergötland",
    "gotlands-lan": "Gotland",
    # Bergslagen
    "varmlands-lan": "Värmland", "orebro-lan": "Närke",
    "vastmanlands-lan": "Västmanland", "dalarnas-lan": "Dalarna",
}
_OBJ_RE = re.compile(
    r"https://www\.fastighetsbyran\.com/sv/sverige/till-salu/[a-z-]+/[a-z-]+/objekt/\?objektID=\d+")


def _text(html: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html))


def _num(s: Optional[str]) -> Optional[float]:
    if not s:
        return None
    s = s.replace("\xa0", " ").replace(" ", "").replace(",", ".")
    m = re.search(r"\d+(?:\.\d+)?", s)
    return float(m.group()) if m else None


def object_urls(user_agent: str, focus: set[str] | None = None) -> list[str]:
    """Gård/skog object URLs for the focus counties (all known ones if empty)."""
    seen: list[str] = []
    with httpx.Client(headers={"User-Agent": user_agent}, follow_redirects=True, timeout=25.0) as c:
        for slug, landskap in GOTALAND_LAN.items():
            if focus and landskap not in focus:
                continue
            try:
                html = c.get(f"{BASE}/sv/sverige/till-salu/gard/{slug}").text
            except httpx.HTTPError:
                continue
            for url in _OBJ_RE.findall(html):
                if url not in seen:
                    seen.append(url)
    return seen


def parse_detail(html: str, url: str) -> Optional[dict[str, Any]]:
    text = _text(html)
    seg = url.split("/till-salu/", 1)[1].split("/") if "/till-salu/" in url else []
    county = GOTALAND_LAN.get(seg[0]) if seg else None
    kommun_slug = seg[1] if len(seg) > 1 else None
    objid = re.search(r"objektID=(\d+)", url)
    if not objid:
        return None

    # Price: first plausible "N kr" (utgångspris).
    price = None
    for m in re.finditer(r"([\d\s\xa0]{6,})\s*kr\b", text):
        v = _num(m.group(1))
        if v and v >= 100_000:
            price = int(v)
            break

    ha = _num(m.group(1)) if (m := re.search(r"([\d\s\xa0]{1,7},?\d*)\s*ha\b", text)) else None
    m3sk = _num(m.group(1)) if (m := re.search(r"([\d\s\xa0]{2,7})\s*m³?3?sk\b", text)) else None
    boarea = _num(m.group(1)) if (m := re.search(r"Boarea\D{0,4}(\d[\d.,]*)", text)) else None

    h1 = re.search(r"<h1[^>]*>(.*?)</h1>", html, re.DOTALL)
    name = _text(h1.group(1)).strip() if h1 else (
        kommun_slug.replace("-kommun", "").replace("-", " ").title() if kommun_slug else "Gård")

    # Fastighetsbeteckning: from a page label, else the skogsbruksplan doc filename
    # ("Skogsbruksplan 2025 - Ramnekärr 1:3.pdf" -> "Ramnekärr 1:3").
    bet = re.search(r"Fastighetsbeteckning\W{0,3}([A-ZÅÄÖ][\wÅÄÖåäö ]+?\d+:\d+)", text)
    if not bet:
        bet = re.search(r"[Ss]kogsbruksplan[^<]*?-\s*([A-ZÅÄÖ][\wÅÄÖåäö ]+?\d+:\d+)", html)
    fastighet = bet.group(1).strip() if bet else None
    # Municipality = the kommun from the URL (so it matches Hemnet's kommun for dedup),
    # not the fastighet's trakt name.
    municipality = (kommun_slug.replace("-kommun", "").replace("-", " ").title()
                    if kommun_slug else (fastighet.split()[0].title() if fastighet else None))

    if price is None and ha is None:
        return None

    img = re.search(r'property="og:image"\s+content="([^"]+)"', html)
    desc = text.split("Beskrivning", 1)[1] if "Beskrivning" in text else name
    desc = _html.unescape(desc[:2500]).strip()

    return {
        "id": f"fastighetsbyran:{objid.group(1)}",
        "url": url,
        "source": "fastighetsbyran",
        "type": "Gård",
        "price": price,
        "living_area": boarea,
        "plot_area": ha * 10000 if ha else None,
        "forest_ha": ha,
        "timber_m3sk": m3sk,
        "municipality": municipality,
        "county": county,
        "fastighet": fastighet,
        "broker_url": url,  # skogsbruksplan (/Fil/<id>) is linked here
        "title": name,
        "description": desc,
        "image_url": img.group(1) if img else None,
        "_area": municipality,
        "raw": {"objektID": objid.group(1)},
    }


def ingest(cfg: Config, db: Database, *, max_listings: Optional[int] = None,
           refresh: bool = False) -> dict[str, int]:
    """Fetch Fastighetsbyrån gård/skog objects in the focus counties, geocode, and upsert."""
    counts = {"urls": 0, "parsed": 0, "geocoded": 0, "skipped": 0, "blocked": 0}
    max_age = None if refresh else 24 * 3600

    urls = object_urls(cfg.fetch.user_agent, set(cfg.focus_counties))
    counts["urls"] = len(urls)
    print(f"[fastighetsbyran] {len(urls)} gård-objekt i fokusregionen")
    if max_listings:
        urls = urls[:max_listings]

    client = PoliteClient(cfg.fetch, cfg.cache_dir)
    try:
        for i, url in enumerate(urls, 1):
            try:
                html = client.get(url, max_age_seconds=max_age)
            except FetchBlocked as exc:
                print(f"[fastighetsbyran {i}/{len(urls)}] blocked: {exc}")
                counts["blocked"] += 1
                continue
            except Exception:
                continue
            row = parse_detail(html, url)
            if not row:
                counts["skipped"] += 1
                continue
            area = row.pop("_area", None)
            coords = geocode_place(db, area, row.get("municipality"), GEO_UA)
            if not coords and row.get("county"):
                coords = geocode_place(db, area, row["county"], GEO_UA)
            if coords:
                row["lat"], row["lon"] = coords
                counts["geocoded"] += 1
            db.upsert_listing(row)
            db.conn.commit()
            counts["parsed"] += 1
            if i % 10 == 0:
                print(f"[fastighetsbyran {i}/{len(urls)}] parsed {counts['parsed']}")
    finally:
        client.close()
    return counts
