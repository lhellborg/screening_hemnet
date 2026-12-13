"""Fetch skogs-/gårdsfastigheter in Götaland from Mäklarhuset (maklarhuset.se).

Mäklarhuset is a general broker, but has forest/farm objects in southern Sweden.
Pages are server-rendered (facts + price in the HTML/JSON-LD). The skogsbruksplan is
a scanned image PDF (`ata_skog.pdf`); the shared `forestry` plan step OCRs it, so
these objects get a full rotnetto valuation like Areal/Ludvig.

We enumerate the gård category per Götaland county (`/gard/sverige/<county>`), so the
source is Götaland-only by construction. Objects upsert into the shared listings
table tagged `source = 'maklarhuset'`.
"""

from __future__ import annotations

import html as _html
import json
import re
from typing import Any, Optional

import httpx

from .config import Config
from .db import Database
from .geocode import geocode_place
from .http import FetchBlocked, PoliteClient

BASE = "https://www.maklarhuset.se"
GEO_UA = "hemnet-search/0.1 (personal, non-commercial)"

# Götaland county URL-slug -> landskap (as stored elsewhere). Enumerated directly, so
# only southern objects are fetched.
GOTALAND_SLUGS = {
    "skane": "Skåne", "blekinge": "Blekinge", "halland": "Halland",
    "kronoberg": "Småland", "kalmar": "Småland", "jonkoping": "Småland",
    "vastra-gotaland": "Västergötland", "ostergotland": "Östergötland", "gotland": "Gotland",
    # Bergslagen
    "varmland": "Värmland", "orebro": "Närke",
    "vastmanland": "Västmanland", "dalarna": "Dalarna",
}
_OBJ_RE = re.compile(r"/bostad/sverige/[a-z0-9\-]+/[a-z0-9\-]+/[a-z0-9\-]+/\d+")


def _text(html: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html))


def _num(s: Optional[str]) -> Optional[float]:
    if not s:
        return None
    s = s.replace("\xa0", " ").replace(" ", "").replace(",", ".")
    m = re.search(r"\d+(?:\.\d+)?", s)
    return float(m.group()) if m else None


def _ld_price(html: str) -> Optional[int]:
    """Asking price from the JSON-LD Offer node."""
    for m in re.finditer(r'<script[^>]*application/ld\+json[^>]*>(.*?)</script>', html, re.DOTALL):
        try:
            data = json.loads(m.group(1))
        except json.JSONDecodeError:
            continue
        graph = data.get("@graph", [data]) if isinstance(data, dict) else data
        for nd in (graph if isinstance(graph, list) else [graph]):
            if isinstance(nd, dict):
                price = nd.get("price") or (nd.get("offers") or {}).get("price")
                if price and str(price).replace(".", "").isdigit():
                    return int(float(price))
    return None


def object_urls(user_agent: str, focus: set[str] | None = None) -> list[str]:
    """Object URLs for gård objects in the focus counties (all known ones if empty)."""
    seen: list[str] = []
    with httpx.Client(headers={"User-Agent": user_agent}, follow_redirects=True, timeout=25.0) as c:
        for slug, landskap in GOTALAND_SLUGS.items():
            if focus and landskap not in focus:
                continue
            try:
                html = c.get(f"{BASE}/gard/sverige/{slug}").text
            except httpx.HTTPError:
                continue
            for path in _OBJ_RE.findall(html):
                if path.split("/")[3] in GOTALAND_SLUGS:  # confirm a Götaland county
                    url = BASE + path
                    if url not in seen:
                        seen.append(url)
    return seen


def parse_detail(html: str, url: str) -> Optional[dict[str, Any]]:
    text = _text(html)
    seg = url.split("/")
    county = GOTALAND_SLUGS.get(seg[5]) if len(seg) > 5 else None

    price = _ld_price(html)
    if price is None:
        m = re.search(r'"price"\s*:\s*"?(\d{5,})', html)
        price = int(m.group(1)) if m else None

    h1 = re.search(r"<h1[^>]*>(.*?)</h1>", html, re.DOTALL)
    name = _text(h1.group(1)).strip() if h1 else url.rstrip("/").rsplit("/", 2)[-2].replace("-", " ").title()

    objtyp = re.search(r"Objekttyp\s*([A-ZÅÄÖ][\wåäö]+)", text)
    boarea = _num(m.group(1)) if (m := re.search(r"Boarea[/\w]*\s*(\d+)", text)) else None
    # Forest area: productive skogsmark if stated, else the plot size.
    prod = re.search(r"produktiva?\s+skogsmark\w*\D{0,18}?([\d,\.]+)\s*ha", text, re.IGNORECASE)
    tomt = re.search(r"(?:Tomtarea|Areal)\s*([\d.,]+)\s*ha", text)
    ha = _num(prod.group(1)) if prod else (_num(tomt.group(1)) if tomt else None)
    m3sk = _num(m.group(1)) if (m := re.search(r"([\d\s\xa0]{2,7})\s*m3sk", text)) else None

    bet = re.search(
        r"Fastighetsbeteckning\W{0,3}"
        r"([A-ZÅÄÖ][\wÅÄÖåäö]+(?:[ \-][A-ZÅÄÖ0-9][\wÅÄÖåäö]+){0,3}[ \-]\d+:\d+)", text)
    fastighet = bet.group(1).strip() if bet else None
    municipality = (fastighet.split()[0].title() if fastighet
                    else (seg[4].replace("-", " ").title() if len(seg) > 4 else None))

    if price is None and ha is None and m3sk is None:
        return None

    img = re.search(r'property="og:image"\s+content="([^"]+)"', html)
    desc = text.split("Beskrivning", 1)[1] if "Beskrivning" in text else name
    desc = _html.unescape(desc[:2500]).strip()

    return {
        "id": f"maklarhuset:{seg[-1]}",
        "url": url,
        "source": "maklarhuset",
        "type": (objtyp.group(1).strip() if objtyp else None) or "Gård",
        "price": price,
        "living_area": boarea,
        "plot_area": ha * 10000 if ha else None,
        "forest_ha": ha,
        "timber_m3sk": m3sk,
        "municipality": municipality,
        "county": county,
        "fastighet": fastighet,
        "broker_url": url,  # the plan PDF (ata_skog.pdf) is linked here
        "title": name,
        "description": desc,
        "image_url": img.group(1) if img else None,
        "_area": municipality,
        "raw": {"id": seg[-1]},
    }


def ingest(cfg: Config, db: Database, *, max_listings: Optional[int] = None,
           refresh: bool = False) -> dict[str, int]:
    """Fetch Mäklarhuset gård objects in the focus counties, geocode, and upsert."""
    counts = {"urls": 0, "parsed": 0, "geocoded": 0, "skipped": 0, "blocked": 0}
    max_age = None if refresh else 24 * 3600

    urls = object_urls(cfg.fetch.user_agent, set(cfg.focus_counties))
    counts["urls"] = len(urls)
    print(f"[maklarhuset] {len(urls)} gård-objekt i fokusregionen")
    if max_listings:
        urls = urls[:max_listings]

    client = PoliteClient(cfg.fetch, cfg.cache_dir)
    try:
        for i, url in enumerate(urls, 1):
            try:
                html = client.get(url, max_age_seconds=max_age)
            except FetchBlocked as exc:
                print(f"[maklarhuset {i}/{len(urls)}] blocked: {exc}")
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
    finally:
        client.close()
    return counts
