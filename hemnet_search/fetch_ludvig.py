"""Fetch and parse skogs-/lantbruksfastigheter from Ludvig & Co Fastighetsförmedling.

Ludvig & Co is Sweden's largest specialized forest/farm broker (ludvig.se). Like
Areal it is a WordPress + Mspecs site: object pages are server-rendered, list their
facts inline, and link a PDF prospekt whose skogsbruksplan uses the same pcSKOG-style
huggningsklass table — so the shared `forestry` plan step reads Ludvig prospekt
unchanged. Objects are upserted into the same `listings` table, tagged
`source = 'ludvig'`, and later deduped against Hemnet/Areal by fastighetsbeteckning.

The object catalogue is the `sleekmspecs_property` sitemap. Ludvig publishes no
coordinates, so we geocode the kommun/area to an approximate position.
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
from .regions import normalize_county

BASE = "https://ludvig.se"
SITEMAP = BASE + "/sleekmspecs_property-sitemap.xml"
GEO_UA = "hemnet-search/0.1 (personal, non-commercial)"

_PROSPEKT_SKIP = re.compile(r"kolbalans|karta|ortofoto|planritning|energideklaration", re.I)


def _place_hint(name: str) -> Optional[str]:
    """A geocodable place name from a listing title, e.g. 'Skogsgård – Hallstavik'
    -> 'Hallstavik', '… i Västervik!' -> 'Västervik', '… från Uppsala' -> 'Uppsala'."""
    if not name:
        return None
    m = re.search(r"[–—-]\s*([A-ZÅÄÖ][\wåäöÅÄÖ]{2,})\s*[!.]?\s*$", name)
    if m:
        return m.group(1)
    m = re.search(r"\b(?:i|från|vid|utanför|nära)\s+([A-ZÅÄÖ][\wåäöÅÄÖ]{2,})", name)
    if m:
        return m.group(1)
    caps = re.findall(r"[A-ZÅÄÖ][\wåäöÅÄÖ]{2,}", name)
    return caps[-1] if caps else None


def _text(html: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html))


def _num(s: Optional[str]) -> Optional[float]:
    if not s:
        return None
    s = s.replace("\xa0", " ").replace(" ", "").replace(",", ".")
    m = re.search(r"\d+(?:\.\d+)?", s)
    return float(m.group()) if m else None


def _slug(url: str) -> str:
    return url.rstrip("/").rsplit("/", 1)[-1]


def sitemap_urls(user_agent: str) -> list[str]:
    """All Ludvig object URLs from the property sitemap (skip the archive root)."""
    try:
        xml = httpx.get(SITEMAP, headers={"User-Agent": user_agent}, timeout=30.0,
                        follow_redirects=True).text
    except httpx.HTTPError as exc:
        print(f"[ludvig sitemap] error: {exc}")
        return []
    locs = re.findall(r"<loc>(https?://ludvig\.se/fastigheter/[^<]+)</loc>", xml)
    out = []
    for u in locs:
        s = _slug(u)
        if not s or s == "fastigheter" or "publiceringstest" in s or "test" == s:
            continue
        out.append(u)
    return out


def parse_detail(html: str, url: str) -> Optional[dict[str, Any]]:
    slug = _slug(url)
    text = _text(html)

    # Title carries name / category / county / areal:
    #   "<name> - Skog till salu - Norrbotten - 2 061,7 ha - Ludvig & Co ..."
    title_tag = re.search(r"<title>([^<]+)</title>", html)
    raw_title = _html.unescape(title_tag.group(1)).strip() if title_tag else slug
    segments = [s.strip() for s in raw_title.split(" - ")]

    h1 = re.search(r"<h1[^>]*>(.*?)</h1>", html, re.DOTALL)
    name = _text(h1.group(1)).strip() if h1 else (segments[0] if segments else slug)

    # Property type: the word(s) before "till salu" (Skog, Gård, Lantbruk, …).
    typ = None
    for seg in segments:
        m = re.match(r"(.+?)\s+till salu$", seg, re.IGNORECASE)
        if m:
            typ = m.group(1).strip()
            break

    # County: normalize a title segment (or a "X län" in the text) to a landskap.
    # Ludvig's segment is usually a län name ("Kalmar", "Kronoberg", "Stockholm").
    county = None
    for seg in segments:
        county = normalize_county(seg)
        if county:
            break
    if county is None:
        m = re.search(r"\b([A-ZÅÄÖ][a-zåäö]+s?)\s+län\b", text)
        if m:
            county = normalize_county(m.group(1) + " län")

    # Price: first plausible "N kr" (utgångspris). Auctions may have none.
    price_val = None
    for m in re.finditer(r"([\d\s\xa0]{5,})\s*kr\b", text):
        v = _num(m.group(1))
        if v and v >= 100_000:
            price_val = v
            break

    # Forestry facts (tolerant: the ³ in "m³sk" is sometimes split as "m 3 sk").
    ha = _num(m.group(1)) if (m := re.search(
        r"(?:Totalareal|Markareal|Areal)\D{0,6}?([\d\s\xa0]{1,7}(?:,\d+)?)\s*ha\b", text)) else None
    m3sk = _num(m.group(1)) if (m := re.search(
        r"Virkesförråd\D{0,6}?([\d\s\xa0]{2,9})\s*m\s*3?\s*sk", text)) else None

    # Fastighetsbeteckning ("ARVIDSJAUR BAKTÅIVE 1:7"); its first token ≈ kommun.
    bet = re.search(
        r"Fastighetsbeteckning\W{0,3}"
        r"([A-ZÅÄÖ][\wÅÄÖåäö]+(?:[ \-][A-ZÅÄÖ0-9][\wÅÄÖåäö]+){0,3}[ \-]\d+:\d+)",
        text,
    )
    fastighet = bet.group(1).strip() if bet else None
    # Geocode hint: the kommun/trakt from the fastighetsbeteckning, else a place
    # parsed from the title (so objects without a parseable beteckning still map).
    place = _place_hint(name)
    municipality = fastighet.split()[0].title() if fastighet else place

    if price_val is None and ha is None and m3sk is None:
        return None  # empty/inactive/test page

    img = re.search(r'property="og:image"\s+content="([^"]+)"', html)

    desc = None
    if "Beskrivning" in text:
        desc = text.split("Beskrivning", 1)[1]
    desc = _html.unescape(desc[:2500]).strip() if desc else name

    return {
        "id": f"ludvig:{slug}",
        "url": url,
        "source": "ludvig",
        "type": typ or "Skog",
        "price": int(price_val) if price_val else None,
        "plot_area": ha * 10000 if ha else None,
        "forest_ha": ha,
        "timber_m3sk": m3sk,
        "municipality": municipality,
        "county": county,
        "fastighet": fastighet,
        "broker_url": url,  # Ludvig's own page (the prospekt lives here)
        "title": name,
        "description": desc,
        "image_url": img.group(1) if img else None,
        "_area": place or municipality,  # geocode hint (place name from the title)
        "raw": {"slug": slug, "title": raw_title},
    }


def _has_facts(html: str) -> bool:
    return "Virkesförråd" in html or "Totalareal" in html or "Fastighetsbeteckning" in html


def ingest(
    cfg: Config,
    db: Database,
    *,
    max_listings: Optional[int] = None,
    refresh: bool = False,
) -> dict[str, int]:
    """Fetch active Ludvig objects (from the sitemap), geocode, and upsert into the
    shared listings table. Pages without any price/areal/virkesförråd are skipped."""
    counts = {"urls": 0, "parsed": 0, "geocoded": 0, "skipped": 0,
              "region_skipped": 0, "blocked": 0}
    max_age = None if refresh else 24 * 3600
    focus = set(cfg.focus_counties or [])

    urls = sitemap_urls(cfg.fetch.user_agent)
    counts["urls"] = len(urls)
    print(f"[ludvig] {len(urls)} objects in sitemap")
    if max_listings:
        urls = urls[:max_listings]

    plain = PoliteClient(cfg.fetch, cfg.cache_dir)
    browser = None

    def fetch_rendered(url: str) -> str:
        nonlocal browser
        if browser is None:
            from .browser import BrowserClient

            browser = BrowserClient(cfg.fetch, cfg.cache_dir, render=True)
        return browser.get(url, use_cache=False)

    try:
        for i, url in enumerate(urls, 1):
            try:
                html = plain.get(url, max_age_seconds=max_age)
                if not _has_facts(html):
                    html = fetch_rendered(url)
            except FetchBlocked:
                try:
                    html = fetch_rendered(url)
                except FetchBlocked as exc:
                    print(f"[ludvig {i}/{len(urls)}] blocked: {exc}")
                    counts["blocked"] += 1
                    continue
            row = parse_detail(html, url)
            if not row:
                counts["skipped"] += 1
                continue
            # Focus on southern Sweden: skip known non-focus counties (keep unknowns).
            if focus and row.get("county") and row["county"] not in focus:
                counts["region_skipped"] += 1
                continue
            area = row.pop("_area", None)
            # Try '<place>, <kommun>' then '<kommun>', then fall back to the landskap
            # centroid so every object still lands (approximately) on the map.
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
                print(f"[ludvig {i}/{len(urls)}] parsed {counts['parsed']}, geocoded {counts['geocoded']}")
    finally:
        plain.close()
        if browser is not None:
            browser.close()
    return counts
