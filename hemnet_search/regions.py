"""Normalize Swedish county names to a canonical landskap, and tell Götaland apart.

Sources label a property's region inconsistently: Areal uses landskap tokens in its
slugs ("…-smaland-…"), while Ludvig's page title carries a län name ("… - Kalmar - …")
or sometimes a landskap. To filter reliably on southern Sweden we map every form to a
canonical landskap name, and expose which landskap make up Götaland (the south).
"""

from __future__ import annotations

import re
from typing import Optional

# The landskap that make up Götaland (southern Sweden). This is the natural focus set.
GOTALAND = {
    "Skåne", "Blekinge", "Halland", "Småland", "Öland", "Gotland",
    "Östergötland", "Västergötland", "Bohuslän", "Dalsland",
}

# Bergslagen (old mining/forest district): Västmanland, Närke (Örebro län), Värmland
# and Dalarna. Dalarna/Värmland are whole landskap here; the broker pages carry no
# finer split, so northern Dalarna objects are kept too (rank by distance/price).
BERGSLAGEN = {"Västmanland", "Närke", "Värmland", "Dalarna"}

# län name (without "s län") -> canonical landskap. län that span several landskap map
# to their dominant/representative one (good enough for a south/north focus filter).
_LAN_TO_LANDSKAP = {
    "skåne": "Skåne", "blekinge": "Blekinge", "halland": "Halland",
    "kronoberg": "Småland", "kalmar": "Småland", "jönköping": "Småland",
    "västra götaland": "Västergötland", "vastra gotaland": "Västergötland",
    "östergötland": "Östergötland", "gotland": "Gotland",
    # non-Götaland (recognized so we can correctly exclude them)
    "stockholm": "Uppland", "uppsala": "Uppland", "södermanland": "Södermanland",
    "örebro": "Närke", "västmanland": "Västmanland", "värmland": "Värmland",
    "dalarna": "Dalarna", "gävleborg": "Gästrikland", "dalarnas": "Dalarna",
    "västernorrland": "Ångermanland", "jämtland": "Jämtland",
    "västerbotten": "Västerbotten", "norrbotten": "Norrbotten",
}

# landskap that are valid as-is (map to themselves), incl. non-Götaland ones.
_LANDSKAP = GOTALAND | {
    "Uppland", "Södermanland", "Närke", "Västmanland", "Värmland", "Dalarna",
    "Gästrikland", "Hälsingland", "Härjedalen", "Medelpad", "Ångermanland",
    "Jämtland", "Västerbotten", "Norrbotten", "Lappland",
}
_LANDSKAP_LOWER = {s.lower(): s for s in _LANDSKAP}


def normalize_county(raw: Optional[str]) -> Optional[str]:
    """Canonical landskap for a raw county / län / landskap string, or None if
    unrecognized. Accepts 'Kronobergs län', 'Kalmar', 'Småland', 'Skåne län', …"""
    if not raw:
        return None
    t = raw.strip()
    # Strip a trailing "län" (with optional genitive -s): "Kronobergs län" -> "Kronoberg".
    t = re.sub(r"s?\s+län$", "", t, flags=re.IGNORECASE).strip()
    low = t.lower()
    if low in _LANDSKAP_LOWER:
        return _LANDSKAP_LOWER[low]
    if low in _LAN_TO_LANDSKAP:
        return _LAN_TO_LANDSKAP[low]
    # genitive form of a län ("Kronobergs" -> "kronoberg")
    if low.endswith("s") and low[:-1] in _LAN_TO_LANDSKAP:
        return _LAN_TO_LANDSKAP[low[:-1]]
    return None


def is_gotaland(raw: Optional[str]) -> Optional[bool]:
    """True/False if the county is recognized, None if unknown."""
    norm = normalize_county(raw)
    if norm is None:
        return None
    return norm in GOTALAND
