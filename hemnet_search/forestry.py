"""Value forest properties from their skogsbruksplan.

Specialized forest brokers (Areal.se first) publish a skogsbruksplan — usually a
PDF prospekt, occasionally an HTML table on the listing page. Its key table,
"Skogens fördelning på huggningsklasser", breaks the standing volume down by
huggningsklass (K1..S3) with the tall/gran/löv split. From that we estimate what
can be harvested in the near term and spread the uttag over reasonable years,
valued with Södra's prisindex (config `forestry:`).

Because the exact timmer/massaved split isn't known from the plan, the net value
is reported as a min–max band: min = everything valued as massaved, max =
`timmer_share_max` of the barrvolym valued as sågtimmer.
"""

from __future__ import annotations

import hashlib
import io
import re
from typing import Any, Optional
from urllib.parse import urljoin

import httpx

from .config import Config, ForestryConfig
from .db import Database
from .http import FetchBlocked, PoliteClient

# Huggningsklass codes as they appear in the plan tables.
_HKL_CODES = ("K1", "K2", "R1", "R2", "G1", "G2", "S1", "S2", "S3", "E1", "E2", "E3")
_HKL_RE = re.compile(r"\b(" + "|".join(_HKL_CODES) + r")\b")
_NUM_RE = re.compile(r"^\d+(?:[.,]\d+)?$")
_PDF_HREF_RE = re.compile(r'href=["\']([^"\']+?\.pdf[^"\']*)["\']', re.IGNORECASE)


def _num(s: Any) -> Optional[float]:
    if s is None:
        return None
    t = str(s).replace("\xa0", "").replace(" ", "").replace("%", "").strip()
    if not _NUM_RE.match(t):
        return None
    return float(t.replace(",", "."))


# --------------------------------------------------------------------------
# Parsing the huggningsklass table
# --------------------------------------------------------------------------
def _row_from_cells(cells: list[Any]) -> Optional[dict]:
    """Turn one table row (list of cells) into a huggningsklass record, or None.

    A data row looks like ['Gallringsskog G1', '164,5', '82', '19298', '117',
    '93', '3', '3'] — a short label carrying the hkl code, then numeric columns
    in separate cells: areal ha, areal %, virkesförråd m³sk, m³sk/ha, tall %,
    gran %, löv %. The plan's legend blob also mentions codes, but crams
    everything into one long cell, so we reject long labels and require the
    numbers to arrive as their own cells."""
    vals = [c for c in cells if c is not None and str(c).strip() != ""]
    if not vals:
        return None
    label = str(vals[0]).strip()
    if len(label) > 40:  # legend / descriptive blob, not a data row
        return None
    m = _HKL_RE.search(label)
    if not m:
        return None
    nums: list[float] = []
    for c in vals[1:]:
        n = _num(c)
        if n is None:
            break  # stop at the first non-numeric cell (trailing notes etc.)
        nums.append(n)
    if len(nums) < 3:  # need at least areal, (%), virkesförråd
        return None

    def at(i: int) -> Optional[float]:
        return nums[i] if i < len(nums) else None

    return {
        "hkl": m.group(1),
        "area_ha": at(0),
        "m3sk": at(2),
        "m3sk_per_ha": at(3),
        "tall_pct": at(4),
        "gran_pct": at(5),
        "lov_pct": at(6),
    }


def _dedup_keep_richest(rows: list[dict]) -> list[dict]:
    """One row per huggningsklass; if a code repeats keep the one with the most fields."""
    best: dict[str, dict] = {}
    for r in rows:
        cur = best.get(r["hkl"])
        if cur is None or sum(v is not None for v in r.values()) > sum(v is not None for v in cur.values()):
            best[r["hkl"]] = r
    return list(best.values())


def parse_hkl_from_pdf(pdf_bytes: bytes) -> list[dict]:
    """Extract the huggningsklass rows from a skogsbruksplan PDF (pcSKOG/Foran/…)."""
    import pdfplumber

    rows: list[dict] = []
    try:
        with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
            for page in pdf.pages:
                text = page.extract_text() or ""
                # Only mine tables on the huggningsklass page (not the åldersklass one,
                # which has the same column layout but age bands instead of hkl codes).
                if "huggningsklass" not in text.lower():
                    continue
                for table in page.extract_tables():
                    for cells in table:
                        rec = _row_from_cells(cells)
                        if rec:
                            rows.append(rec)
    except Exception:
        return []
    return _dedup_keep_richest(rows)


def parse_hkl_from_html(html: str) -> list[dict]:
    """Extract huggningsklass rows from an HTML <table> when a broker renders one."""
    rows: list[dict] = []
    for tbl in re.findall(r"<table\b.*?</table>", html, re.IGNORECASE | re.DOTALL):
        if "huggningsklass" not in re.sub(r"<[^>]+>", " ", tbl).lower():
            continue
        for tr in re.findall(r"<tr\b.*?</tr>", tbl, re.IGNORECASE | re.DOTALL):
            cells = [re.sub(r"<[^>]+>", " ", td).strip()
                     for td in re.findall(r"<t[dh]\b.*?</t[dh]>", tr, re.IGNORECASE | re.DOTALL)]
            rec = _row_from_cells(cells)
            if rec:
                rows.append(rec)
    return _dedup_keep_richest(rows)


# Anchor whose href OR visible text points at a document. Catches both a plain
# ".../plan.pdf" href and Fastighetsbyrån's "<a href='/Fil/123'>Skogsbruksplan.pdf</a>"
# (a file-id URL with no .pdf extension, the filename only in the link text).
_ANCHOR_RE = re.compile(r'<a\b[^>]*href=["\']([^"\']+)["\'][^>]*>(.*?)</a>', re.IGNORECASE | re.DOTALL)
_PLAN_WORDS = ("skogsbruksplan", "skogsbruk", "avverkning", "åtgärdsförslag", "atgardsforslag", "prospekt")
_DOC_SKIP = ("karta", "planritning", "energideklar", "undersokningsplikt", "ortofoto",
             "tillaggstjanst", "budgivning", "anmalan", "kolbalans", "kolforr")


def _pdf_candidates(page_html: str, page_url: str) -> list[str]:
    """PDF/document URLs on the page, best (skogsbruksplan) first. Recognizes links
    by a .pdf extension, a .pdf in the link text, or a media file-id host, and skips
    obvious non-plan docs (maps, floor plans, disclosures)."""
    scored: list[tuple[int, str]] = []
    seen: set[str] = set()

    def add(href: str, blob: str):
        low = blob.lower()
        if any(s in low for s in _DOC_SKIP):
            return
        url = urljoin(page_url, href.replace("&amp;", "&"))
        if url in seen:
            return
        seen.add(url)
        pri = 0 if any(w in low for w in _PLAN_WORDS) else 1
        scored.append((pri, url))

    for href, inner in _ANCHOR_RE.findall(page_html):
        text = re.sub(r"<[^>]+>", " ", inner)
        low_href = href.lower().split("?")[0]
        if (low_href.endswith(".pdf") or ".pdf" in text.lower()
                or re.search(r"/(fil|file|document|dokument)/\d+", href, re.IGNORECASE)):
            add(href, href + " " + text)
    for href in _PDF_HREF_RE.findall(page_html):  # bare .pdf hrefs outside anchors
        add(href, href)
    return [u for _, u in sorted(scored, key=lambda x: x[0])]


# --------------------------------------------------------------------------
# Valuation
# --------------------------------------------------------------------------
# "Avverkningsförslag" block (pcSKOG/ATA/Foran): the plan's own proposed harvest
# over the plan period — föryngringsavverkning (final felling) + gallring (thinning).
# Tolerant to OCR noise on the Swedish letters (only the number matters).
_SLUT_RE = re.compile(r"ryngringsavverkning\D{0,15}(\d[\d  ]{0,6})", re.IGNORECASE)
_GALL_RE = re.compile(r"\bGallring\D{0,15}(\d[\d  ]{0,6})", re.IGNORECASE)


def _species_pct(text: str, species: str) -> Optional[float]:
    """% for a species from its Virkesförråd line ("Tall 18240 82 155,7" -> 82).
    The line is m³sk · % · ha, so the percentage is the second number."""
    m = re.search(rf"\b{species}\b([^\n]{{0,40}})", text, re.IGNORECASE)
    if not m:
        return None
    nums = re.findall(r"\d+(?:[.,]\d+)?", m.group(1))
    if len(nums) >= 2:
        v = float(nums[1].replace(",", "."))
        return v if 0 < v <= 100 else None
    return None


def _int(s: Optional[str]) -> Optional[int]:
    if not s:
        return None
    d = re.sub(r"[  ]", "", s)
    return int(d) if d.isdigit() else None


def parse_avverkning(text: str) -> Optional[dict]:
    """The plan's own avverkningsförslag (m³sk) + overall trädslag split, from the
    sammanställning text (works for both a text-PDF and OCR'd scan).

    Anchored to the structured 'Avverkningsförslag' block, so it doesn't get fooled
    by the prose page ('...186 m³sk gallring och 124 m³sk slutavverkning'), where the
    numbers sit on the wrong side of the labels."""
    m = re.search(r"[ÅA]tgärdsförslag|Avverkningsförslag", text, re.IGNORECASE)
    if not m:
        return None
    scope = text[m.start():m.start() + 260]
    slut = _int(x.group(1)) if (x := _SLUT_RE.search(scope)) else None
    gall = _int(x.group(1)) if (x := _GALL_RE.search(scope)) else None
    if not slut and not gall:
        return None
    return {"slutavverkning": slut or 0, "gallring": gall or 0,
            "tall_pct": _species_pct(text, "Tall"), "gran_pct": _species_pct(text, "Gran")}


def _value_volume(m3sk: float, cost_key: str, tall: float, gran: float, lov: float,
                  fc: ForestryConfig) -> tuple[float, float]:
    """Rotnetto min–max for a cut volume (m³sk), split by trädslag. min = all
    massaved; max = timmer_share_max of the barrvolym as sågtimmer, löv always massaved."""
    p = fc.prices
    tot = (tall + gran + lov) or 100.0
    fub = m3sk * fc.m3sk_to_m3fub
    v_tall, v_gran, v_lov = fub * tall / tot, fub * gran / tot, fub * lov / tot
    gross_min = (v_tall + v_gran) * p["massaved_barr"] + v_lov * p["massaved_lov"]
    ts = fc.timmer_share_max
    gross_max = (
        v_tall * (ts * p["timmer_tall"] + (1 - ts) * p["massaved_barr"])
        + v_gran * (ts * p["timmer_gran"] + (1 - ts) * p["massaved_barr"])
        + v_lov * p["massaved_lov"]
    )
    cost = fc.harvest_cost.get(cost_key, 0.0) * fub
    return gross_min - cost, gross_max - cost


def estimate_from_avverkning(av: dict, fc: ForestryConfig) -> dict:
    """Value the plan's own avverkningsförslag (the preferred basis: it's the
    forester's actual proposal, and comparable across all sources)."""
    tall, gran = av.get("tall_pct"), av.get("gran_pct")
    if tall is None and gran is None:
        # Götaland-typical split when the species table can't be read (e.g. OCR'd
        # scan): more gran/löv than the tall-heavy north. Only shifts the max.
        tall, gran = 25.0, 40.0
    tall, gran = (tall or 0.0), (gran or 0.0)
    lov = max(0.0, 100.0 - tall - gran)
    nmin = nmax = 0.0
    total = 0
    for vol, key in ((av["slutavverkning"], "slutavverkning"), (av["gallring"], "gallring")):
        if vol and vol > 0:
            cmin, cmax = _value_volume(vol, key, tall, gran, lov, fc)
            nmin += cmin
            nmax += cmax
            total += vol
    return {"harvest_m3sk": total, "net_min": round(nmin), "net_max": round(nmax),
            "method": "avverkningsförslag"}


def estimate_harvest(rows: list[dict], fc: ForestryConfig) -> dict:
    """Fallback valuation from the huggningsklass table when a plan has no
    avverkningsförslag: take `uttag` of each class's virkesförråd and value it."""
    default_split = (80.0, 15.0, 5.0)
    total = 0.0
    nmin = nmax = 0.0
    for r in rows:
        rule = fc.classes.get(r["hkl"])
        if not rule or not r.get("m3sk"):
            continue
        cut = r["m3sk"] * float(rule.get("uttag", 0))
        if cut <= 0:
            continue
        tall, gran, lov = r.get("tall_pct"), r.get("gran_pct"), r.get("lov_pct")
        if tall is None and gran is None and lov is None:
            tall, gran, lov = default_split
        cmin, cmax = _value_volume(cut, rule.get("typ", "gallring"),
                                   tall or 0, gran or 0, lov or 0, fc)
        total += cut
        nmin += cmin
        nmax += cmax
    return {"harvest_m3sk": round(total), "net_min": round(nmin), "net_max": round(nmax),
            "method": "huggningsklass"}


# --------------------------------------------------------------------------
# Orchestration
# --------------------------------------------------------------------------
def _fetch_pdf(client: httpx.Client, url: str, cache_dir, referer: Optional[str] = None) -> Optional[bytes]:
    """Download a PDF, caching bytes on disk (keyed by URL) to avoid refetching.
    A Referer is sent because some media hosts (e.g. media.fastighetsbyran.se)
    hotlink-protect their files and serve a non-PDF page without it."""
    path = cache_dir / (hashlib.sha256(url.encode()).hexdigest()[:24] + ".pdf")
    if path.exists():
        return path.read_bytes()
    try:
        resp = client.get(url, headers={"Referer": referer} if referer else None)
    except httpx.HTTPError:
        return None
    if resp.status_code != 200 or not resp.content:
        return None
    ctype = resp.headers.get("content-type", "")
    if "pdf" not in ctype.lower() and not resp.content[:5].startswith(b"%PDF"):
        return None
    try:
        path.write_bytes(resp.content)
    except OSError:
        pass
    return resp.content


_HAS_SWE: Optional[bool] = None


def _ocr_lang() -> str:
    """'swe' if Swedish tesseract data is installed, else 'eng' (numbers still read)."""
    global _HAS_SWE
    if _HAS_SWE is None:
        try:
            import pytesseract
            _HAS_SWE = "swe" in pytesseract.get_languages(config="")
        except Exception:
            _HAS_SWE = False
    return "swe" if _HAS_SWE else "eng"


def _ocr_pdf(pdf_bytes: bytes, max_pages: int = 8) -> str:
    """OCR a scanned (image-only) plan PDF. Stops once the sammanställning is found,
    so map pages aren't wasted. The sammanställning sits in the first pages."""
    try:
        import fitz  # pymupdf
        import pytesseract
        from PIL import Image
    except Exception:
        return ""
    lang = _ocr_lang()
    out = []
    try:
        doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    except Exception:
        return ""
    try:
        for i, page in enumerate(doc):
            if i >= max_pages:
                break
            pix = page.get_pixmap(dpi=200)
            img = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
            t = pytesseract.image_to_string(img, lang=lang, config="--psm 6")
            out.append(t)
            # Stop on the structured Avverkningsförslag block (the sammanställning
            # page) — not the prose page, whose "gallring och 124" would misparse.
            if re.search(r"[Aa]vverkningsförslag", t):
                break
    finally:
        doc.close()
    return "\n".join(out)


def _pdf_text(pdf_bytes: bytes) -> str:
    """Plan text: the PDF's own text layer, or OCR when it's a scanned image PDF."""
    txt = ""
    try:
        import pdfplumber
        with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
            for p in pdf.pages[:12]:
                txt += (p.extract_text() or "") + "\n"
    except Exception:
        txt = ""
    # A real text layer (any content) is parsed directly; only a scanned image PDF
    # (empty/near-empty text) is worth the cost of OCR.
    if len(txt.strip()) >= 200:
        return txt
    ocr = _ocr_pdf(pdf_bytes)
    return ocr or txt


def _value_plan(page_html: str, page_url: str, pdf_client: httpx.Client, cache_dir,
                fc: ForestryConfig) -> tuple[Optional[dict], list[dict], Optional[str]]:
    """Return (harvest estimate, huggningsklass rows, source PDF url). Values from the
    plan's own avverkningsförslag (preferred), falling back to the huggningsklass table."""
    hkl = parse_hkl_from_html(page_html)
    if hkl:
        return estimate_harvest(hkl, fc), hkl, None
    for pdf_url in _pdf_candidates(page_html, page_url)[:6]:
        data = _fetch_pdf(pdf_client, pdf_url, cache_dir, referer=page_url)
        if not data:
            continue
        text = _pdf_text(data)
        av = parse_avverkning(text)
        hkl = parse_hkl_from_pdf(data)  # text-table detail (empty for scanned PDFs)
        if av:
            return estimate_from_avverkning(av, fc), hkl, pdf_url
        if hkl:
            return estimate_harvest(hkl, fc), hkl, pdf_url
    return None, [], None


def run_plan(cfg: Config, db: Database, *, max_listings: Optional[int] = None) -> dict[str, int]:
    """Parse skogsbruksplaner for forest-ish listings and store harvest estimates."""
    fc = cfg.forestry
    if not fc.enabled:
        return {"skipped": 1}
    todo = db.listings_needing_plan(max_attempts=3)
    if max_listings:
        todo = todo[:max_listings]
    counts = {"checked": 0, "planned": 0, "no_plan": 0, "blocked": 0}

    page_client = PoliteClient(cfg.fetch, cfg.cache_dir)
    pdf_client = httpx.Client(
        headers={"User-Agent": cfg.fetch.user_agent}, follow_redirects=True, timeout=60.0
    )
    try:
        for i, row in enumerate(todo, 1):
            # The plan PDF lives on the listing's own page (Areal/Ludvig/Mäklarhuset)
            # or the broker page (Hemnet), both captured by broker_url or url.
            page_url = row["broker_url"] or row["url"]
            if not page_url:
                continue
            counts["checked"] += 1
            try:
                html = page_client.get(page_url, max_age_seconds=30 * 24 * 3600)
            except FetchBlocked:
                counts["blocked"] += 1
                db.record_plan_attempt(row["id"]); db.conn.commit()
                continue
            except Exception:
                db.record_plan_attempt(row["id"]); db.conn.commit()
                continue

            try:
                est, hkl, pdf_url = _value_plan(html, page_url, pdf_client, cfg.cache_dir, fc)
            except Exception:
                # A single malformed/huge PDF (e.g. PyMuPDF's "Overly large
                # image" on a bad scan) shouldn't abort the whole batch.
                counts["no_plan"] += 1
                db.record_plan_attempt(row["id"]); db.conn.commit()
                continue
            if not est:
                counts["no_plan"] += 1
                db.record_plan_attempt(row["id"]); db.conn.commit()
                continue

            db.replace_forest_plan(row["id"], hkl)
            db.set_harvest(row["id"], est["harvest_m3sk"] or None,
                           est["net_min"], est["net_max"], pdf_url)
            db.conn.commit()
            counts["planned"] += 1
            if i % 5 == 0:
                print(f"[plan {i}/{len(todo)}] planned so far: {counts['planned']}")
    finally:
        page_client.close()
        pdf_client.close()
    return counts
