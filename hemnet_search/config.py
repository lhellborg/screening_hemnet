"""Load and access the YAML configuration."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG_PATH = PROJECT_ROOT / "config.yaml"


@dataclass
class FetchConfig:
    user_agent: str = "hemnet-search/0.1 (personal)"
    min_delay_seconds: float = 3.0
    jitter_seconds: float = 2.0
    max_retries: int = 4
    respect_robots: bool = True
    max_pages_per_search: int = 50
    backend: str = "httpx"            # "httpx" (fast) or "playwright" (passes JS challenges)
    browser_wait_seconds: float = 20.0  # max wait for an anti-bot challenge to clear
    listing_refresh_days: float = 7.0   # skip re-fetching a listing seen this recently
    listing_refresh_quota: int = 10     # ...but refresh this many of the oldest per run


@dataclass
class ForestryConfig:
    """Forest-valuation settings (see the `forestry:` block in config.yaml)."""

    enabled: bool = True
    m3sk_to_m3fub: float = 0.84
    prices: dict[str, float] = field(default_factory=lambda: {
        "timmer_tall": 990.0, "timmer_gran": 1200.0,
        "massaved_barr": 640.0, "massaved_lov": 630.0,
    })
    harvest_cost: dict[str, float] = field(default_factory=lambda: {
        "slutavverkning": 160.0, "gallring": 320.0,
    })
    timmer_share_max: float = 0.65
    horizon_years: int = 10
    classes: dict[str, dict] = field(default_factory=lambda: {
        "S2": {"uttag": 1.0, "typ": "slutavverkning", "year": 1},
        "S1": {"uttag": 1.0, "typ": "slutavverkning", "year": 4},
        "G2": {"uttag": 0.35, "typ": "gallring", "year": 2},
        "G1": {"uttag": 0.25, "typ": "gallring", "year": 7},
    })

    @classmethod
    def from_raw(cls, raw: dict[str, Any]) -> "ForestryConfig":
        base = cls()
        if not raw:
            return base
        prices = dict(base.prices); prices.update(raw.get("prices") or {})
        cost = dict(base.harvest_cost); cost.update(raw.get("harvest_cost") or {})
        classes = raw.get("classes") or base.classes
        return cls(
            enabled=bool(raw.get("enabled", True)),
            m3sk_to_m3fub=float(raw.get("m3sk_to_m3fub", base.m3sk_to_m3fub)),
            prices={k: float(v) for k, v in prices.items()},
            harvest_cost={k: float(v) for k, v in cost.items()},
            timmer_share_max=float(raw.get("timmer_share_max", base.timmer_share_max)),
            horizon_years=int(raw.get("horizon_years", base.horizon_years)),
            classes={str(k): dict(v) for k, v in classes.items()},
        )


@dataclass
class Config:
    location_ids: list[int] = field(default_factory=list)
    item_types: list[str] = field(default_factory=list)
    # Focus the specialized-broker sources (Areal, Ludvig) on these counties/landskap
    # (as they appear in each source's data). Empty = keep all. Objects with a KNOWN
    # county outside this set are skipped at ingest; unknown-county objects are kept.
    focus_counties: list[str] = field(default_factory=list)
    bbox: list[float] = field(default_factory=lambda: [60.6, 12.5, 64.4, 19.5])
    fetch: FetchConfig = field(default_factory=FetchConfig)
    embeddings_model: str = "intfloat/multilingual-e5-base"
    ollama_enabled: bool = False
    ollama_url: str = "http://localhost:11434"
    ollama_model: str = "llama3.1"
    # Extra source: Areal.se (skogs-/lantbruksfastigheter)
    areal_enabled: bool = True
    areal_max: int = 150   # cap objects per run (newest-first from the sitemap)
    ludvig_enabled: bool = True
    ludvig_max: int = 150  # cap objects per run (from the property sitemap)
    maklarhuset_enabled: bool = True
    maklarhuset_max: int = 60  # cap gård objects per run (Götaland only)
    fastighetsbyran_enabled: bool = True
    fastighetsbyran_max: int = 120  # cap gård/skog objects per run (Götaland only)
    forestry: ForestryConfig = field(default_factory=ForestryConfig)
    db_path: Path = PROJECT_ROOT / "data" / "hemnet.sqlite"
    cache_dir: Path = PROJECT_ROOT / "data" / "cache"

    @classmethod
    def load(cls, path: str | os.PathLike[str] | None = None) -> "Config":
        cfg_path = Path(path) if path else DEFAULT_CONFIG_PATH
        raw: dict[str, Any] = {}
        if cfg_path.exists():
            raw = yaml.safe_load(cfg_path.read_text()) or {}

        fetch_raw = raw.get("fetch", {}) or {}
        paths_raw = raw.get("paths", {}) or {}
        emb_raw = raw.get("embeddings", {}) or {}
        ollama_raw = raw.get("ollama", {}) or {}

        def resolve(p: str, default: Path) -> Path:
            if not p:
                return default
            pp = Path(p)
            return pp if pp.is_absolute() else (PROJECT_ROOT / pp)

        return cls(
            location_ids=[int(x) for x in (raw.get("location_ids") or [])],
            item_types=list(raw.get("item_types") or []),
            focus_counties=[str(x) for x in (raw.get("focus_counties") or [])],
            bbox=[float(x) for x in (raw.get("bbox") or [60.6, 12.5, 64.4, 19.5])],
            fetch=FetchConfig(
                user_agent=fetch_raw.get("user_agent", FetchConfig.user_agent),
                min_delay_seconds=float(fetch_raw.get("min_delay_seconds", 3.0)),
                jitter_seconds=float(fetch_raw.get("jitter_seconds", 2.0)),
                max_retries=int(fetch_raw.get("max_retries", 4)),
                respect_robots=bool(fetch_raw.get("respect_robots", True)),
                max_pages_per_search=int(fetch_raw.get("max_pages_per_search", 50)),
                backend=str(fetch_raw.get("backend", "httpx")),
                browser_wait_seconds=float(fetch_raw.get("browser_wait_seconds", 20.0)),
                listing_refresh_days=float(fetch_raw.get("listing_refresh_days", 7.0)),
                listing_refresh_quota=int(fetch_raw.get("listing_refresh_quota", 10)),
            ),
            embeddings_model=emb_raw.get("model", cls.embeddings_model),
            ollama_enabled=bool(ollama_raw.get("enabled", False)),
            ollama_url=ollama_raw.get("url", "http://localhost:11434"),
            ollama_model=ollama_raw.get("model", "llama3.1"),
            areal_enabled=bool((raw.get("areal") or {}).get("enabled", True)),
            areal_max=int((raw.get("areal") or {}).get("max", 150)),
            ludvig_enabled=bool((raw.get("ludvig") or {}).get("enabled", True)),
            ludvig_max=int((raw.get("ludvig") or {}).get("max", 150)),
            maklarhuset_enabled=bool((raw.get("maklarhuset") or {}).get("enabled", True)),
            maklarhuset_max=int((raw.get("maklarhuset") or {}).get("max", 60)),
            fastighetsbyran_enabled=bool((raw.get("fastighetsbyran") or {}).get("enabled", True)),
            fastighetsbyran_max=int((raw.get("fastighetsbyran") or {}).get("max", 120)),
            forestry=ForestryConfig.from_raw(raw.get("forestry") or {}),
            db_path=resolve(paths_raw.get("db", ""), PROJECT_ROOT / "data" / "hemnet.sqlite"),
            cache_dir=resolve(paths_raw.get("cache", ""), PROJECT_ROOT / "data" / "cache"),
        )

    def ensure_dirs(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
