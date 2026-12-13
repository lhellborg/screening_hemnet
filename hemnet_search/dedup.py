"""Deduplicate Hemnet (an aggregator) against the real broker firms.

The same skogs-/lantbruksfastighet appears both on the selling broker's own site
(Areal, Ludvig, Mäklarhuset — which publish the skogsbruksplan and the authoritative
facts) and on Hemnet, which is just an index across many brokers. So the broker row is
the primary and the Hemnet row is flagged as the duplicate — we keep the information
from the real firm, not the aggregator's summary. Forestry figures from the duplicate
are merged onto the kept row so nothing is lost. Flagged duplicates are excluded from
search/map/list. It's reversible (re-run recomputes from scratch).

A Hemnet object whose broker we don't ingest directly (e.g. Fastighetsbyrån) is kept,
and the plan step still reads its data from the real broker page via `broker_url`.

Matching is high-confidence only, to avoid hiding distinct objects:
  1. same fastighetsbeteckning (normalized) against a higher-priority source, or
  2. same municipality AND identical price — only to match a Hemnet row against a
     broker row (not between two broker objects, which could be distinct).
"""

from __future__ import annotations

import re

from .db import Database

# Primary wins over later sources: the real broker firms first, the Hemnet
# aggregator last, so the broker's own listing is the one that's kept.
SOURCE_PRIORITY = ["areal", "ludvig", "maklarhuset", "fastighetsbyran", "hemnet"]


def _norm_bet(s: str | None) -> str | None:
    if not s:
        return None
    return re.sub(r"\s+", " ", s).strip().upper() or None


def _norm_muni(s: str | None) -> str | None:
    """Normalize a municipality for matching: drop 'kommun' and any 'X, Y kommun'
    prefix so Hemnet's 'Ljungby kommun' matches a broker's 'Ljungby'."""
    if not s:
        return None
    s = s.split(",")[-1]  # "Söråker, Timrå kommun" -> "Timrå kommun"
    s = re.sub(r"\bkommun\b", "", s, flags=re.IGNORECASE)
    return re.sub(r"\s+", " ", s).strip().lower() or None


def dedup(db: Database) -> dict[str, int]:
    db.clear_duplicates()  # recompute from a clean slate
    c = db.conn

    def rank(src: str | None) -> int:
        s = (src or "hemnet").lower()
        return SOURCE_PRIORITY.index(s) if s in SOURCE_PRIORITY else len(SOURCE_PRIORITY)

    rows = sorted(
        c.execute(
            "SELECT id, source, price, municipality, fastighet, forest_ha, timber_m3sk FROM listings"
        ).fetchall(),
        key=lambda r: rank(r["source"]),
    )

    by_bet: dict[str, str] = {}          # fastighetsbeteckning -> kept id (any source)
    by_pk: dict[tuple, str] = {}         # (kommun, price) -> kept id (broker rows only)
    marked = 0
    for r in rows:
        src = (r["source"] or "hemnet").lower()
        b = _norm_bet(r["fastighet"])
        muni = _norm_muni(r["municipality"])
        pk = (muni, r["price"]) if r["price"] and muni else None
        primary = None
        if b and b in by_bet:
            primary = by_bet[b]
        elif src == "hemnet" and pk and pk in by_pk:
            # Hemnet rarely exposes fastighetsbeteckning, so fall back to matching a
            # Hemnet row against an already-registered broker row by kommun + price.
            primary = by_pk[pk]
        if primary:
            db.mark_duplicate(r["id"], primary)
            db.merge_forest_into(primary, r["forest_ha"], r["timber_m3sk"])
            marked += 1
            continue
        # Not a duplicate — register it so later (lower-priority) rows dedup against it.
        if b:
            by_bet.setdefault(b, r["id"])
        if pk and src != "hemnet":  # only broker rows anchor the price+kommun fallback
            by_pk.setdefault(pk, r["id"])

    db.conn.commit()
    return {"duplicates": marked}
