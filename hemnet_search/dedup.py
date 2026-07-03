"""Deduplicate Areal objects against Hemnet.

Some skogs-/lantbruksfastigheter appear on both Hemnet and Areal (Areal is often the
broker). We keep the Hemnet row as primary and flag the Areal duplicate (`dup_of`),
copying Areal's forestry figures onto the kept row so nothing is lost. Search and the
map exclude flagged duplicates. It's reversible (re-run recomputes from scratch).

Matching is high-confidence only, to avoid hiding distinct objects:
  1. same fastighetsbeteckning (normalized), or
  2. same municipality AND identical price.
"""

from __future__ import annotations

import re

from .db import Database


def _norm_bet(s: str | None) -> str | None:
    if not s:
        return None
    return re.sub(r"\s+", " ", s).strip().upper() or None


def dedup(db: Database) -> dict[str, int]:
    db.clear_duplicates()  # recompute from a clean slate
    c = db.conn

    by_bet: dict[str, str] = {}
    by_pk: dict[tuple, str] = {}
    for r in c.execute(
        "SELECT id, price, municipality, fastighet FROM listings WHERE source = 'hemnet'"
    ):
        b = _norm_bet(r["fastighet"])
        if b:
            by_bet.setdefault(b, r["id"])
        if r["price"] and r["municipality"]:
            by_pk.setdefault((r["municipality"].strip().lower(), r["price"]), r["id"])

    marked = 0
    for a in c.execute(
        "SELECT id, price, municipality, fastighet, forest_ha, timber_m3sk "
        "FROM listings WHERE source = 'areal'"
    ):
        primary = None
        b = _norm_bet(a["fastighet"])
        if b and b in by_bet:
            primary = by_bet[b]
        elif a["price"] and a["municipality"]:
            primary = by_pk.get((a["municipality"].strip().lower(), a["price"]))
        if primary:
            db.mark_duplicate(a["id"], primary)
            db.merge_forest_into(primary, a["forest_ha"], a["timber_m3sk"])
            marked += 1

    db.conn.commit()
    return {"areal_duplicates": marked}
