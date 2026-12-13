"""SQLite storage: schema and access helpers. Everything lives in one file on disk."""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator, Optional

SCHEMA = """
CREATE TABLE IF NOT EXISTS listings (
    id            TEXT PRIMARY KEY,         -- Hemnet listing id
    url           TEXT NOT NULL,
    type          TEXT,                     -- villa, fritidshus, ...
    price         INTEGER,                  -- asking price (SEK)
    fee           INTEGER,                  -- monthly fee (SEK), if any
    living_area   REAL,                     -- boarea (m2)
    plot_area     REAL,                     -- tomtarea (m2)
    rooms         REAL,
    lat           REAL,
    lon           REAL,
    municipality  TEXT,
    county        TEXT,
    title         TEXT,
    description   TEXT,
    build_year    INTEGER,                   -- byggår
    energy_class  TEXT,                      -- energiklass (A-G)
    broker_url    TEXT,                      -- link to the broker's own listing page
    fastighet     TEXT,                      -- fastighetsbeteckning (best-effort)
    taxeringsvarde INTEGER,                  -- taxeringsvärde (SEK), from broker page
    image_url     TEXT,                      -- listing photo
    source        TEXT NOT NULL DEFAULT 'hemnet',  -- hemnet | areal
    forest_ha     REAL,                      -- skogsmark/areal (hektar), best-effort
    timber_m3sk   REAL,                      -- virkesförråd (m³sk), best-effort
    dup_of        TEXT,                      -- id of the kept listing this one duplicates
    enrich_attempts INTEGER NOT NULL DEFAULT 0,  -- broker-page enrich tries without a taxeringsvärde
    enrich_last_at  TEXT,
    harvest_m3sk    REAL,                    -- near-term uttag volume (m³sk) from the skogsbruksplan
    harvest_net_min INTEGER,                 -- estimated net (rotnetto) SEK, floor (all massaved)
    harvest_net_max INTEGER,                 -- estimated net (rotnetto) SEK, ceiling (high timmerandel)
    plan_pdf_url    TEXT,                    -- URL of the parsed skogsbruksplan/prospekt PDF
    plan_attempts   INTEGER NOT NULL DEFAULT 0,  -- plan-parse tries that found no huggningsklass table
    plan_parsed_at  TEXT,
    first_seen    TEXT NOT NULL,
    last_seen     TEXT NOT NULL,
    raw_json      TEXT                       -- full original payload
);

CREATE TABLE IF NOT EXISTS geo (
    listing_id     TEXT PRIMARY KEY REFERENCES listings(id) ON DELETE CASCADE,
    dist_ski_m     REAL,
    dist_scooter_m REAL,
    computed_at    TEXT
);

CREATE TABLE IF NOT EXISTS forest_plan (
    listing_id   TEXT NOT NULL REFERENCES listings(id) ON DELETE CASCADE,
    hkl          TEXT NOT NULL,             -- huggningsklass (K1,K2,R1,R2,G1,G2,S1,S2,S3,E1..)
    area_ha      REAL,
    m3sk         REAL,                      -- virkesförråd for the class (total m³sk)
    m3sk_per_ha  REAL,
    tall_pct     REAL,
    gran_pct     REAL,
    lov_pct      REAL,
    PRIMARY KEY (listing_id, hkl)
);

CREATE TABLE IF NOT EXISTS embeddings (
    listing_id   TEXT PRIMARY KEY REFERENCES listings(id) ON DELETE CASCADE,
    model        TEXT NOT NULL,
    dim          INTEGER NOT NULL,
    vector       BLOB NOT NULL,             -- float32 little-endian
    source_hash  TEXT NOT NULL,             -- hash of embedded text, to detect changes
    embedded_at  TEXT
);

CREATE TABLE IF NOT EXISTS trails (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    kind      TEXT NOT NULL,                 -- ski | scooter | downhill | lift
    name      TEXT,
    geom_json TEXT NOT NULL,                 -- JSON list of [lat, lon] points
    min_lat   REAL, min_lon REAL,            -- bounding box, for fast bbox prefilter
    max_lat   REAL, max_lon REAL
);

CREATE TABLE IF NOT EXISTS saved (
    listing_id TEXT PRIMARY KEY REFERENCES listings(id) ON DELETE CASCADE,
    note       TEXT,
    saved_at   TEXT
);

CREATE TABLE IF NOT EXISTS geocache (
    query TEXT PRIMARY KEY,
    lat   REAL,
    lon   REAL,
    ts    TEXT
);

CREATE INDEX IF NOT EXISTS idx_listings_price ON listings(price);
CREATE INDEX IF NOT EXISTS idx_listings_county ON listings(county);
CREATE INDEX IF NOT EXISTS idx_listings_type ON listings(type);
CREATE INDEX IF NOT EXISTS idx_listings_plot ON listings(plot_area);
CREATE INDEX IF NOT EXISTS idx_listings_living ON listings(living_area);
CREATE INDEX IF NOT EXISTS idx_listings_lat ON listings(lat);
CREATE INDEX IF NOT EXISTS idx_geo_ski ON geo(dist_ski_m);
CREATE INDEX IF NOT EXISTS idx_geo_scooter ON geo(dist_scooter_m);
CREATE INDEX IF NOT EXISTS idx_embeddings_model ON embeddings(model);
CREATE INDEX IF NOT EXISTS idx_trails_kind ON trails(kind);
"""


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Database:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(self.path)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON")
        # WAL lets the web UI read while an ingest writes; busy_timeout rides out
        # the brief moments a writer still holds the lock.
        self.conn.execute("PRAGMA journal_mode = WAL")
        self.conn.execute("PRAGMA busy_timeout = 5000")
        self.conn.executescript(SCHEMA)
        self._migrate()
        self.conn.commit()

    def _migrate(self) -> None:
        """Add columns introduced after a DB was first created."""
        cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(listings)")}
        for name, decl in (
            ("build_year", "INTEGER"),
            ("energy_class", "TEXT"),
            ("broker_url", "TEXT"),
            ("fastighet", "TEXT"),
            ("taxeringsvarde", "INTEGER"),
            ("image_url", "TEXT"),
            ("source", "TEXT NOT NULL DEFAULT 'hemnet'"),
            ("forest_ha", "REAL"),
            ("timber_m3sk", "REAL"),
            ("dup_of", "TEXT"),
            ("enrich_attempts", "INTEGER NOT NULL DEFAULT 0"),
            ("enrich_last_at", "TEXT"),
            ("harvest_m3sk", "REAL"),
            ("harvest_net_min", "INTEGER"),
            ("harvest_net_max", "INTEGER"),
            ("plan_pdf_url", "TEXT"),
            ("plan_attempts", "INTEGER NOT NULL DEFAULT 0"),
            ("plan_parsed_at", "TEXT"),
        ):
            if name not in cols:
                self.conn.execute(f"ALTER TABLE listings ADD COLUMN {name} {decl}")

        # Trail bounding-box columns (for fast bbox prefilter) + backfill.
        tcols = {r["name"] for r in self.conn.execute("PRAGMA table_info(trails)")}
        added = False
        for name in ("min_lat", "min_lon", "max_lat", "max_lon"):
            if name not in tcols:
                self.conn.execute(f"ALTER TABLE trails ADD COLUMN {name} REAL")
                added = True
        if added:
            for row in self.conn.execute(
                "SELECT id, geom_json FROM trails WHERE min_lat IS NULL"
            ).fetchall():
                lats = [c[0] for c in json.loads(row["geom_json"])]
                lons = [c[1] for c in json.loads(row["geom_json"])]
                self.conn.execute(
                    "UPDATE trails SET min_lat=?, min_lon=?, max_lat=?, max_lon=? WHERE id=?",
                    (min(lats), min(lons), max(lats), max(lons), row["id"]),
                )
        self.conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_trails_bbox ON trails(min_lat, max_lat, min_lon, max_lon)"
        )

    # -- context manager ----------------------------------------------------
    def __enter__(self) -> "Database":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def close(self) -> None:
        self.conn.close()

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        try:
            yield self.conn
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise

    # -- listings -----------------------------------------------------------
    def upsert_listing(self, row: dict[str, Any]) -> None:
        """Insert or update a listing. Preserves first_seen, refreshes last_seen."""
        existing = self.conn.execute(
            "SELECT first_seen FROM listings WHERE id = ?", (row["id"],)
        ).fetchone()
        first_seen = existing["first_seen"] if existing else now_iso()
        payload = {
            "id": row["id"],
            "url": row["url"],
            "type": row.get("type"),
            "price": row.get("price"),
            "fee": row.get("fee"),
            "living_area": row.get("living_area"),
            "plot_area": row.get("plot_area"),
            "rooms": row.get("rooms"),
            "lat": row.get("lat"),
            "lon": row.get("lon"),
            "municipality": row.get("municipality"),
            "county": row.get("county"),
            "title": row.get("title"),
            "description": row.get("description"),
            "build_year": row.get("build_year"),
            "energy_class": row.get("energy_class"),
            "broker_url": row.get("broker_url"),
            "fastighet": row.get("fastighet"),
            "image_url": row.get("image_url"),
            "source": row.get("source", "hemnet"),
            "forest_ha": row.get("forest_ha"),
            "timber_m3sk": row.get("timber_m3sk"),
            "first_seen": first_seen,
            "last_seen": now_iso(),
            "raw_json": json.dumps(row.get("raw") or {}, ensure_ascii=False),
        }
        cols = ", ".join(payload.keys())
        placeholders = ", ".join(f":{k}" for k in payload)
        updates = ", ".join(f"{k}=excluded.{k}" for k in payload if k != "id")
        self.conn.execute(
            f"INSERT INTO listings ({cols}) VALUES ({placeholders}) "
            f"ON CONFLICT(id) DO UPDATE SET {updates}",
            payload,
        )

    def all_listings(self) -> list[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM listings").fetchall()

    def listing_seen_map(self) -> dict[str, str]:
        """id -> last_seen for every stored listing (to skip re-fetching fresh ones)."""
        return {
            r["id"]: r["last_seen"]
            for r in self.conn.execute("SELECT id, last_seen FROM listings")
        }

    def touch_listing(self, listing_id: str) -> None:
        """Refresh last_seen without re-fetching (the listing showed up in search results)."""
        self.conn.execute(
            "UPDATE listings SET last_seen = ? WHERE id = ?", (now_iso(), listing_id)
        )

    def listings_with_coords(self) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT id, lat, lon FROM listings WHERE lat IS NOT NULL AND lon IS NOT NULL"
        ).fetchall()

    def listings_for_map(self) -> list[sqlite3.Row]:
        """All listings with coordinates plus the facts a map marker needs."""
        return self.conn.execute(
            "SELECT l.id, l.title, l.type, l.price, l.lat, l.lon, l.taxeringsvarde, l.url, "
            "l.living_area, l.plot_area, l.rooms, l.build_year, l.energy_class, "
            "l.fastighet, l.broker_url, l.municipality, l.image_url, l.source, "
            "l.forest_ha, l.timber_m3sk, "
            "l.harvest_m3sk, l.harvest_net_min, l.harvest_net_max, "
            "g.dist_ski_m, g.dist_scooter_m "
            "FROM listings l LEFT JOIN geo g ON g.listing_id = l.id "
            "WHERE l.lat IS NOT NULL AND l.lon IS NOT NULL AND l.dup_of IS NULL"
        ).fetchall()

    def valued_listings(self) -> list[sqlite3.Row]:
        """Non-duplicate listings that have a harvest valuation and a price — the
        rows the 'Värdelista' tab ranks by kvot (harvest net ÷ price)."""
        return self.conn.execute(
            "SELECT id, title, type, source, url, broker_url, municipality, county, price, "
            "description, forest_ha, harvest_m3sk, harvest_net_min, harvest_net_max "
            "FROM listings WHERE dup_of IS NULL AND harvest_net_min IS NOT NULL "
            "AND price IS NOT NULL AND price > 0"
        ).fetchall()

    def trails_in_bbox(self, s: float, w: float, n: float, e: float) -> list[dict]:
        """Trails overlapping the bbox. Uses the indexed bbox columns to avoid
        JSON-parsing every trail's geometry — only survivors are parsed."""
        rows = self.conn.execute(
            "SELECT kind, geom_json FROM trails "
            "WHERE max_lat >= ? AND min_lat <= ? AND max_lon >= ? AND min_lon <= ?",
            (s, n, w, e),
        ).fetchall()
        return [{"kind": r["kind"], "coords": json.loads(r["geom_json"])} for r in rows]

    # -- geocode cache ------------------------------------------------------
    def get_geocode(self, query: str) -> Optional[tuple[float, float]]:
        r = self.conn.execute(
            "SELECT lat, lon FROM geocache WHERE query = ?", (query,)
        ).fetchone()
        if r is None or r["lat"] is None:
            return None
        return (r["lat"], r["lon"])

    def geocode_known(self, query: str) -> bool:
        """True if we've already looked this query up (even a miss), to avoid re-querying."""
        return self.conn.execute(
            "SELECT 1 FROM geocache WHERE query = ?", (query,)
        ).fetchone() is not None

    def set_geocode(self, query: str, lat: Optional[float], lon: Optional[float]) -> None:
        self.conn.execute(
            "INSERT INTO geocache (query, lat, lon, ts) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(query) DO UPDATE SET lat=excluded.lat, lon=excluded.lon, ts=excluded.ts",
            (query, lat, lon, now_iso()),
        )

    def set_listing_coords(self, listing_id: str, lat: float, lon: float) -> None:
        self.conn.execute(
            "UPDATE listings SET lat = ?, lon = ? WHERE id = ?", (lat, lon, listing_id)
        )

    def embeddings_signature(self, model: str) -> tuple[int, Optional[str]]:
        """A cheap signature (count, latest timestamp) to detect embedding changes."""
        r = self.conn.execute(
            "SELECT COUNT(*) c, MAX(embedded_at) m FROM embeddings WHERE model = ?", (model,)
        ).fetchone()
        return (r["c"], r["m"])

    def set_taxering(self, listing_id: str, taxeringsvarde: Optional[int], fastighet: Optional[str] = None) -> None:
        if fastighet:
            self.conn.execute(
                "UPDATE listings SET taxeringsvarde = ?, fastighet = COALESCE(?, fastighet) WHERE id = ?",
                (taxeringsvarde, fastighet, listing_id),
            )
        else:
            self.conn.execute(
                "UPDATE listings SET taxeringsvarde = ? WHERE id = ?", (taxeringsvarde, listing_id)
            )

    # -- dedup --------------------------------------------------------------
    def clear_duplicates(self) -> None:
        self.conn.execute("UPDATE listings SET dup_of = NULL")

    def mark_duplicate(self, dup_id: str, primary_id: str) -> None:
        self.conn.execute("UPDATE listings SET dup_of = ? WHERE id = ?", (primary_id, dup_id))

    def merge_forest_into(self, primary_id: str, forest_ha, timber_m3sk) -> None:
        """Copy Areal forestry figures onto the kept listing where it lacks them."""
        self.conn.execute(
            "UPDATE listings SET forest_ha = COALESCE(forest_ha, ?), "
            "timber_m3sk = COALESCE(timber_m3sk, ?) WHERE id = ?",
            (forest_ha, timber_m3sk, primary_id),
        )

    def listings_needing_taxering(self, max_attempts: Optional[int] = 3) -> list[sqlite3.Row]:
        """Listings whose broker page might yield a taxeringsvärde. Pages that were
        checked `max_attempts` times without one are given up on (None = no limit)."""
        sql = ("SELECT id, broker_url, type, title FROM listings "
               "WHERE broker_url IS NOT NULL AND taxeringsvarde IS NULL")
        params: list = []
        if max_attempts is not None:
            sql += " AND enrich_attempts < ?"
            params.append(max_attempts)
        return self.conn.execute(sql, params).fetchall()

    def record_enrich_attempt(self, listing_id: str) -> None:
        self.conn.execute(
            "UPDATE listings SET enrich_attempts = enrich_attempts + 1, "
            "enrich_last_at = ? WHERE id = ?",
            (now_iso(), listing_id),
        )

    # -- forestry / skogsbruksplan -----------------------------------------
    def listings_needing_plan(self, max_attempts: Optional[int] = 3) -> list[sqlite3.Row]:
        """Forest-ish listings whose skogsbruksplan hasn't been parsed yet. We look
        at the listing page (Areal) or the broker page (Hemnet) for a plan PDF.
        Areal objects come first (specialized forest brokers). Pages tried
        `max_attempts` times without a huggningsklass table are given up on."""
        sql = (
            "SELECT id, url, broker_url, source, type, forest_ha FROM listings "
            "WHERE dup_of IS NULL AND plan_parsed_at IS NULL "
            "AND (source = 'areal' OR forest_ha IS NOT NULL "
            "     OR type LIKE '%kog%' OR type LIKE '%ård%' OR type LIKE '%antbruk%')"
        )
        params: list = []
        if max_attempts is not None:
            sql += " AND plan_attempts < ?"
            params.append(max_attempts)
        # Biggest forests first (across all sources), so the highest-value objects
        # get a skogsbruksplan before small gård/tomt pages that rarely have one.
        sql += " ORDER BY forest_ha IS NULL, forest_ha DESC"
        return self.conn.execute(sql, params).fetchall()

    def replace_forest_plan(self, listing_id: str, rows: list[dict]) -> None:
        self.conn.execute("DELETE FROM forest_plan WHERE listing_id = ?", (listing_id,))
        self.conn.executemany(
            "INSERT INTO forest_plan (listing_id, hkl, area_ha, m3sk, m3sk_per_ha, "
            "tall_pct, gran_pct, lov_pct) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [(listing_id, r["hkl"], r.get("area_ha"), r.get("m3sk"),
              r.get("m3sk_per_ha"), r.get("tall_pct"), r.get("gran_pct"),
              r.get("lov_pct")) for r in rows],
        )

    def set_harvest(self, listing_id: str, m3sk: Optional[float],
                    net_min: Optional[int], net_max: Optional[int],
                    plan_pdf_url: Optional[str]) -> None:
        self.conn.execute(
            "UPDATE listings SET harvest_m3sk = ?, harvest_net_min = ?, "
            "harvest_net_max = ?, plan_pdf_url = ?, plan_parsed_at = ? WHERE id = ?",
            (m3sk, net_min, net_max, plan_pdf_url, now_iso(), listing_id),
        )

    def record_plan_attempt(self, listing_id: str) -> None:
        self.conn.execute(
            "UPDATE listings SET plan_attempts = plan_attempts + 1 WHERE id = ?",
            (listing_id,),
        )

    def forest_plan_rows(self, listing_id: str) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT hkl, area_ha, m3sk, m3sk_per_ha, tall_pct, gran_pct, lov_pct "
            "FROM forest_plan WHERE listing_id = ?", (listing_id,)
        ).fetchall()

    # -- geo ----------------------------------------------------------------
    def set_geo(self, listing_id: str, dist_ski_m: Optional[float], dist_scooter_m: Optional[float]) -> None:
        self.conn.execute(
            "INSERT INTO geo (listing_id, dist_ski_m, dist_scooter_m, computed_at) "
            "VALUES (?, ?, ?, ?) "
            "ON CONFLICT(listing_id) DO UPDATE SET "
            "dist_ski_m=excluded.dist_ski_m, dist_scooter_m=excluded.dist_scooter_m, "
            "computed_at=excluded.computed_at",
            (listing_id, dist_ski_m, dist_scooter_m, now_iso()),
        )

    # -- trails -------------------------------------------------------------
    def clear_trails(self) -> None:
        self.conn.execute("DELETE FROM trails")

    def add_trail(self, kind: str, name: Optional[str], coords: list[list[float]]) -> None:
        lats = [c[0] for c in coords]
        lons = [c[1] for c in coords]
        self.conn.execute(
            "INSERT INTO trails (kind, name, geom_json, min_lat, min_lon, max_lat, max_lon) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (kind, name, json.dumps(coords), min(lats), min(lons), max(lats), max(lons)),
        )

    def trails(self, kind: Optional[str] = None) -> list[sqlite3.Row]:
        if kind:
            return self.conn.execute("SELECT * FROM trails WHERE kind = ?", (kind,)).fetchall()
        return self.conn.execute("SELECT * FROM trails").fetchall()

    # -- embeddings ---------------------------------------------------------
    def listings_for_embedding(self) -> list[sqlite3.Row]:
        """The text fields we embed plus any stored embedding's (model, hash),
        in one query — instead of a per-listing meta lookup over SELECT *."""
        return self.conn.execute(
            "SELECT l.id, l.title, l.type, l.municipality, l.county, l.description, "
            "e.model AS emb_model, e.source_hash "
            "FROM listings l LEFT JOIN embeddings e ON e.listing_id = l.id"
        ).fetchall()

    def get_embedding_meta(self, listing_id: str) -> Optional[sqlite3.Row]:
        return self.conn.execute(
            "SELECT listing_id, model, dim, source_hash FROM embeddings WHERE listing_id = ?",
            (listing_id,),
        ).fetchone()

    def set_embedding(self, listing_id: str, model: str, dim: int, vector: bytes, source_hash: str) -> None:
        self.conn.execute(
            "INSERT INTO embeddings (listing_id, model, dim, vector, source_hash, embedded_at) "
            "VALUES (?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(listing_id) DO UPDATE SET "
            "model=excluded.model, dim=excluded.dim, vector=excluded.vector, "
            "source_hash=excluded.source_hash, embedded_at=excluded.embedded_at",
            (listing_id, model, dim, vector, source_hash, now_iso()),
        )

    def all_embeddings(self, model: str) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT listing_id, dim, vector FROM embeddings WHERE model = ?", (model,)
        ).fetchall()

    # -- saved --------------------------------------------------------------
    def save_listing(self, listing_id: str, note: str = "") -> None:
        self.conn.execute(
            "INSERT INTO saved (listing_id, note, saved_at) VALUES (?, ?, ?) "
            "ON CONFLICT(listing_id) DO UPDATE SET note=excluded.note",
            (listing_id, note, now_iso()),
        )
        self.conn.commit()
