"""Fetch and parse skogs-/lantbruksfastigheter from Areal.se.

Areal is a WordPress site with no property REST API, so we read the public pages
and parse the facts. The pages are server-rendered, so plain httpx works; a headless
browser is used only as a per-URL fallback if a page comes back without its facts
(e.g. an anti-bot interstitial). Areal publishes no coordinates, so we geocode the
area/kommun to an approximate position. Objects are upserted into the same
`listings` table as Hemnet, tagged `source = 'areal'`.
"""

from __future__ import annotations

import html as _html
import json
import re
from typing import Any, Optional

from .config import Config
from .db import Database
from .geocode import geocode_place
from .http import FetchBlocked, PoliteClient

BASE = "https://areal.se"
SITEMAP = BASE + "/fastighet-sitemap.xml"
GEO_UA = "hemnet-search/0.1 (personal, non-commercial)"
# The sitemap is newest-first and its tail is history: after this many consecutive
# sold/inactive objects there is nothing active further down — stop.
SOLD_STREAK_STOP = 25

_OBJ_HREF = re.compile(r'href="(https?://areal\.se/fastighet/[^"#?]+?)"')
# Swedish counties (landskap/län tokens as they appear in slugs).
_COUNTY_TOKENS = {
    "jamtland": "Jämtland", "harjedalen": "Härjedalen", "dalarna": "Dalarna",
    "gavleborg": "Gävleborg", "halsingland": "Hälsingland", "vasternorrland": "Västernorrland",
    "angermanland": "Ångermanland", "medelpad": "Medelpad", "vasterbotten": "Västerbotten",
    "varmland": "Värmland", "halland": "Halland", "skane": "Skåne", "smaland": "Småland",
    "uppland": "Uppland", "sodermanland": "Södermanland", "narke": "Närke",
    "vastergotland": "Västergötland", "ostergotland": "Östergötland", "bohuslan": "Bohuslän",
    "norrbotten": "Norrbotten", "lappland": "Lappland", "blekinge": "Blekinge",
    "gotland": "Gotland", "vastmanland": "Västmanland",
}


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


def _title_from_slug(slug: str) -> str:
    return slug.replace("-", " ").strip().capitalize()


def _ld_graph(html: str) -> list[dict]:
    m = re.search(
        r'<script[^>]*type=[\'"]application/ld\+json[\'"][^>]*>(.*?)</script>', html, re.DOTALL
    )
    if not m:
        return []
    try:
        data = json.loads(m.group(1))
    except json.JSONDecodeError:
        return []
    return data.get("@graph", [data]) if isinstance(data, dict) else []


def parse_detail(html: str, url: str) -> Optional[dict[str, Any]]:
    slug = _slug(url)
    text = _text(html)
    graph = _ld_graph(html)

    def node_of(*types):
        for nd in graph:
            t = nd.get("@type")
            t = t if isinstance(t, list) else [t]
            if any(x in t for x in types):
                return nd
        return {}

    rel = node_of("RealEstateListing", "WebPage")
    img = node_of("ImageObject")

    # Facts block: "Kommun: X Objektstyp: Y Pris(idé): N SEK"
    kommun = re.search(r"Kommun:\s*(.+?)\s+(?:Objektstyp|Pris|Anbud|Video|Bilder)", text)
    objtyp = re.search(r"Objektstyp:\s*(.+?)\s+(?:Pris|Kommun|Anbud|Video|Bilder)", text)
    price = re.search(r"(?:Pris(?:idé)?|Utgångspris|Accepterat pris):\s*([\d\s\xa0]+?)\s*(?:SEK|kr)\b", text)
    price_val = _num(price.group(1)) if price else None
    if price_val is None:
        return None  # no active price → sold/inactive; skip

    # Best-effort forestry figures.
    areal_ha = re.search(r"(?:Total\s*areal|Totalareal|Areal|Landareal)\D{0,12}?([\d\s\xa0]{2,7}(?:,\d+)?)\s*ha\b", text)
    timber = re.search(r"([\d\s\xa0]{2,9})\s*m³sk\b", text)

    # County token from the slug (e.g. ...-jamtland-ragunda).
    county = None
    for tok, name in _COUNTY_TOKENS.items():
        if re.search(rf"\b{tok}\b", slug):
            county = name
            break

    title = rel.get("name") or _title_from_slug(slug)
    if title and title.lower().endswith("- areal"):
        title = title[:-7].strip()

    # Description: the prose after the facts nav; keep the skog/virkesförråd text (good for search).
    desc = None
    if " Karta " in text:
        desc = text.split(" Karta ", 1)[1]
    elif "Fastighetsuppgifter" in text:
        desc = text.split("Fastighetsuppgifter", 1)[1]
    desc = _html.unescape(desc[:2500]).strip() if desc else _title_from_slug(slug)

    image_url = img.get("contentUrl") or img.get("url") or rel.get("thumbnailUrl")
    ha = _num(areal_ha.group(1)) if areal_ha else None

    # Fastighetsbeteckning (e.g. "Markaryd Tiböke 1:13") — used for dedup vs Hemnet.
    bet = re.search(
        r"[Ff]astighet(?:en|sbeteckning)?\W{0,3}"
        r"([A-ZÅÄÖ][\wÅÄÖåäö]+(?:[ \-][A-ZÅÄÖ0-9][\wÅÄÖåäö]+){0,3}[ \-]\d+:\d+)",
        text,
    )

    return {
        "id": f"areal:{slug}",
        "url": url,
        "source": "areal",
        "type": (objtyp.group(1).strip() if objtyp else None) or "Skog",
        "price": int(price_val),
        "plot_area": ha * 10000 if ha else None,
        "forest_ha": ha,
        "timber_m3sk": _num(timber.group(1)) if timber else None,
        "municipality": kommun.group(1).strip() if kommun else None,
        "county": county,
        "fastighet": bet.group(1).strip() if bet else None,
        "title": title,
        "description": desc,
        "image_url": image_url,
        "_area": _title_from_slug(slug).split()[0] if slug else None,  # geocode hint
        "raw": {"slug": slug, "ld_name": rel.get("name")},
    }


def sitemap_urls(user_agent: str) -> list[str]:
    """All Areal object URLs from the fastighet sitemap, newest first (by lastmod).

    The sitemap holds the full history (incl. sold); we fetch newest-first and the
    parser keeps only objects with an active price, so sold/inactive fall away."""
    import httpx

    try:
        xml = httpx.get(SITEMAP, headers={"User-Agent": user_agent}, timeout=30.0,
                        follow_redirects=True).text
    except httpx.HTTPError as exc:
        print(f"[areal sitemap] error: {exc}")
        return []
    entries = re.findall(
        r"<loc>(https?://areal\.se/fastighet/[^<]+)</loc>\s*<lastmod>([^<]+)</lastmod>", xml
    )
    if not entries:
        locs = re.findall(r"<loc>(https?://areal\.se/fastighet/[^<]+)</loc>", xml)
        return locs
    entries.sort(key=lambda e: e[1], reverse=True)
    return [u for u, _ in entries]


def _has_facts(html: str) -> bool:
    """True if the page carries its content (facts block / structured data) — i.e.
    it is a real Areal page, not an anti-bot interstitial or an empty shell."""
    return "application/ld+json" in html or "Kommun:" in _text(html)


def ingest(
    cfg: Config,
    db: Database,
    *,
    max_listings: Optional[int] = None,
    refresh: bool = False,
) -> dict[str, int]:
    """Fetch active Areal objects (from the sitemap, newest first), geocode, and
    upsert into the shared listings table. Sold/inactive objects (no active price)
    are skipped; after a long streak of them we're past the active inventory and stop."""
    counts = {"urls": 0, "parsed": 0, "geocoded": 0, "sold_skipped": 0,
              "region_skipped": 0, "blocked": 0}
    max_age = None if refresh else 24 * 3600
    focus = set(cfg.focus_counties or [])

    urls = sitemap_urls(cfg.fetch.user_agent)
    counts["urls"] = len(urls)
    print(f"[areal] {len(urls)} objects in sitemap (newest first)")
    if max_listings:
        urls = urls[:max_listings]

    plain = PoliteClient(cfg.fetch, cfg.cache_dir)
    browser = None  # launched only if a page needs rendering

    def fetch_rendered(url: str) -> str:
        nonlocal browser
        if browser is None:
            from .browser import BrowserClient

            browser = BrowserClient(cfg.fetch, cfg.cache_dir, render=True)
        # Bypass the cache: the cached copy is the factless page we just rejected.
        return browser.get(url, use_cache=False)

    sold_streak = 0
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
                    print(f"[areal {i}/{len(urls)}] blocked: {exc}")
                    counts["blocked"] += 1
                    continue
            row = parse_detail(html, url)
            if not row:
                counts["sold_skipped"] += 1  # no active price → sold/inactive
                sold_streak += 1
                if sold_streak >= SOLD_STREAK_STOP:
                    print(f"[areal] {sold_streak} sold in a row after {i} urls — "
                          "past the active inventory, stopping")
                    break
                continue
            sold_streak = 0
            # Focus on southern Sweden: skip objects with a known non-focus county
            # (keep unknown-county ones so nothing southern is lost to a parse miss).
            if focus and row.get("county") and row["county"] not in focus:
                counts["region_skipped"] += 1
                continue
            area = row.pop("_area", None)
            coords = geocode_place(db, area, row.get("municipality"), GEO_UA)
            if coords:
                row["lat"], row["lon"] = coords
                counts["geocoded"] += 1
            db.upsert_listing(row)
            db.conn.commit()
            counts["parsed"] += 1
            if i % 10 == 0:
                print(f"[areal {i}/{len(urls)}] parsed {counts['parsed']}, geocoded {counts['geocoded']}")
    finally:
        plain.close()
        if browser is not None:
            browser.close()
    return counts
