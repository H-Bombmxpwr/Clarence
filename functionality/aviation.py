# functionality/aviation.py
"""
Aviation data clients used by cogs/flight.py.

Free, no key:
  adsb.lol          live ADS-B positions        https://api.adsb.lol
  adsbdb            callsign → route, aircraft  https://www.adsbdb.com
  aviationweather   METAR / TAF                 https://aviationweather.gov/data/api/
  OurAirports       airport database (CSV)      https://ourairports.com/data/
Free tier with key (AERODATABOX_KEY, via RapidAPI):
  AeroDataBox       schedules, status, FIDS     https://aerodatabox.com
"""
import asyncio
import csv
import math
import os
import re
import sqlite3
import time
from dataclasses import dataclass
from typing import Any, Optional

import aiohttp

from functionality.store import data_path

ADSBLOL = "https://api.adsb.lol/v2"
ADSBDB = "https://api.adsbdb.com/v0"
AWC = "https://aviationweather.gov/api/data"
AERODATABOX = "https://aerodatabox.p.rapidapi.com"
AIRPORTS_CSV = "https://davidmegginson.github.io/ourairports-data/airports.csv"
AIRPORTS_MAX_AGE = 30 * 86400
HEADERS = {"User-Agent": "Clarence Discord Bot (https://github.com/H-Bombmxpwr/Clarence)"}

FLIGHT_NUMBER_RE = re.compile(r"^([A-Z]{3}|[A-Z0-9]{2})\s*(\d{1,4}[A-Z]?)$")
HEX_RE = re.compile(r"^[0-9A-F]{6}$")
REG_RE = re.compile(r"^(N\d{1,5}[A-Z]{0,2}|[A-Z0-9]{1,2}-[A-Z0-9]{2,5}|[A-Z]{1,2}\d{3,5}|[A-Z]-[A-Z]{4})$")


class ApiError(Exception):
    pass


class NoApiKey(ApiError):
    pass


# ---------------------------------------------------------------------------- HTTP with small TTL cache

_cache: dict[str, tuple[float, Any]] = {}


async def get_json(session: aiohttp.ClientSession, url: str, *, params: dict = None, headers: dict = None,
                   ttl: float = 30, allow_404: bool = True) -> Any:
    key = url + "?" + "&".join(f"{k}={v}" for k, v in sorted((params or {}).items()))
    hit = _cache.get(key)
    if hit and time.monotonic() - hit[0] < ttl:
        return hit[1]
    async with session.get(url, params=params, headers={**HEADERS, **(headers or {})},
                           timeout=aiohttp.ClientTimeout(total=20)) as r:
        if r.status == 404 and allow_404:
            data = None
        elif r.status == 204:
            data = None
        elif r.status == 429:
            raise ApiError("Rate limited by the data provider — try again in a minute.")
        elif r.status in (401, 403):
            raise ApiError(f"The data provider rejected the request (HTTP {r.status}). Check the API key.")
        elif r.status >= 400:
            raise ApiError(f"Data provider error (HTTP {r.status}).")
        else:
            data = await r.json(content_type=None)
    if len(_cache) > 500:
        _cache.clear()
    _cache[key] = (time.monotonic(), data)
    return data


# ---------------------------------------------------------------------------- helpers

def haversine_nm(lat1, lon1, lat2, lon2) -> float:
    r = 3440.065  # Earth radius in nautical miles
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def compass(deg: Optional[float]) -> str:
    if deg is None:
        return "—"
    dirs = ["N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE", "S", "SSW", "SW", "WSW", "W", "WNW", "NW", "NNW"]
    return dirs[round(deg / 22.5) % 16]


def flag(country_code: Optional[str]) -> str:
    if not country_code or len(country_code) != 2:
        return ""
    return "".join(chr(0x1F1E6 + ord(c) - ord("A")) for c in country_code.upper())


# ---------------------------------------------------------------------------- airports (OurAirports)

@dataclass(slots=True)
class Airport:
    ident: str
    type: str
    name: str
    lat: float
    lon: float
    elevation_ft: Optional[int]
    country: str
    region: str
    city: str
    scheduled: bool
    icao: str
    iata: str
    wikipedia: str
    home: str

    @property
    def code(self) -> str:
        return self.icao or self.ident

    @property
    def label(self) -> str:
        codes = "/".join(c for c in (self.iata, self.code) if c)
        return f"{codes} — {self.name}" + (f", {self.city}" if self.city else "")


class AirportDB:
    """~49k airports in an SQLite file. Holding them as Python objects cost ~180MB of RAM around the clock."""

    COLUMNS = ("ident, type, name, lat, lon, elevation_ft, country, region, city, scheduled, "
               "icao, iata, wikipedia, home")
    RANK = {"large_airport": 0, "medium_airport": 1, "small_airport": 2, "seaplane_base": 3}

    def __init__(self):
        self._db: Optional[sqlite3.Connection] = None
        self._lock = asyncio.Lock()

    @property
    def ready(self) -> bool:
        return self._db is not None

    async def ensure_loaded(self, session: aiohttp.ClientSession):
        if self._db:
            return
        async with self._lock:
            if self._db:
                return
            path = data_path("airports.db")
            fresh = os.path.exists(path) and time.time() - os.path.getmtime(path) < AIRPORTS_MAX_AGE
            if not fresh:
                csv_path = data_path("airports.csv")
                try:
                    async with session.get(AIRPORTS_CSV, timeout=aiohttp.ClientTimeout(total=60)) as r:
                        r.raise_for_status()
                        with open(csv_path, "wb") as f:
                            async for chunk in r.content.iter_chunked(1 << 16):
                                f.write(chunk)
                    await asyncio.to_thread(self._build, csv_path, path)
                except Exception as e:
                    if not os.path.exists(path):  # otherwise keep using the older copy
                        raise ApiError("Couldn't download the airport database.") from e
                finally:
                    if os.path.exists(csv_path):
                        os.remove(csv_path)
            self._db = sqlite3.connect(path)

    @classmethod
    def _rows(cls, csv_path: str):
        with open(csv_path, encoding="utf-8", newline="") as f:
            for row in csv.DictReader(f):
                if row["type"] not in cls.RANK:
                    continue
                try:
                    lat, lon = float(row["latitude_deg"]), float(row["longitude_deg"])
                    elevation = int(row["elevation_ft"]) if row["elevation_ft"] else None
                except ValueError:
                    continue
                icao = row.get("icao_code") or (row["gps_code"] if len(row["gps_code"] or "") == 4 else "")
                scheduled = row["scheduled_service"] == "yes"
                yield (row["ident"], row["type"], row["name"], lat, lon, elevation, row["iso_country"],
                       row["iso_region"], row["municipality"], scheduled, icao, row["iata_code"],
                       row["wikipedia_link"], row["home_link"],
                       # search helpers: size order, and lowercase in Python because SQLite's lower() is ASCII-only
                       cls.RANK[row["type"]] * 2 + (not scheduled), row["name"].lower(), row["municipality"].lower())

    @classmethod
    def _build(cls, csv_path: str, path: str):
        """Build next to the final path and swap it in, so a crash never leaves a half-written database."""
        tmp = path + ".tmp"
        if os.path.exists(tmp):
            os.remove(tmp)
        db = sqlite3.connect(tmp)
        try:
            db.execute(f"CREATE TABLE airports ({cls.COLUMNS}, rank, name_lc, city_lc)")
            db.executemany(f"INSERT INTO airports VALUES ({','.join('?' * 17)})", cls._rows(csv_path))
            for col in ("ident", "icao", "iata"):
                db.execute(f"CREATE INDEX idx_{col} ON airports ({col} COLLATE NOCASE)")
            db.commit()
        finally:
            db.close()
        os.replace(tmp, path)

    def _query(self, where: str, params: dict) -> list[Airport]:
        if not self._db:
            return []
        rows = self._db.execute(f"SELECT {self.COLUMNS} FROM airports WHERE {where}", params)
        return [Airport(*r[:9], bool(r[9]), *r[10:]) for r in rows]

    def _by_code(self, code: str, limit: int = 1) -> list[Airport]:
        if not code:
            return []
        # bigger airports win code collisions
        return self._query("ident = :c COLLATE NOCASE OR icao = :c COLLATE NOCASE OR iata = :c COLLATE NOCASE "
                           "ORDER BY rank, rowid LIMIT :n", {"c": code, "n": limit})

    def lookup(self, query: str) -> Optional[Airport]:
        q = query.strip().upper()
        # autocomplete values look like "JFK/KJFK — John F Kennedy..."
        for code in (q, *q.split(" ")[0].split("/")):
            found = self._by_code(code)
            if found:
                return found[0]
        results = self.search(query, 1)
        return results[0] if results else None

    def search(self, query: str, limit: int = 25) -> list[Airport]:
        q = query.strip().lower()
        if not q:
            return self._query("type = 'large_airport' ORDER BY rank, rowid LIMIT :n", {"n": limit})
        # exact code matches first, then name/city matches in airport-size order
        exact = self._by_code(q, limit)
        codes = {a.ident for a in exact}
        # position 1 = starts with; anywhere in the text only counts for 3+ characters
        found = "= 1" if len(q) < 3 else "> 0"
        matches = self._query(f"instr(name_lc, :q) {found} OR instr(city_lc, :q) {found} "
                              "ORDER BY rank, rowid LIMIT :n", {"q": q, "n": limit + len(exact)})
        return (exact + [a for a in matches if a.ident not in codes])[:limit]

    def nearest(self, lat: float, lon: float, limit: int = 5) -> list[tuple[Airport, float]]:
        pool = self._query("type IN ('large_airport', 'medium_airport')", {})
        dists = sorted(((a, haversine_nm(lat, lon, a.lat, a.lon)) for a in pool), key=lambda x: x[1])
        return dists[:limit]


airport_db = AirportDB()


# ---------------------------------------------------------------------------- live ADS-B (adsb.lol)

async def live_by_callsign(session, callsign: str) -> list[dict]:
    data = await get_json(session, f"{ADSBLOL}/callsign/{callsign.upper()}", ttl=10)
    return (data or {}).get("ac") or []


async def live_by_hex(session, hex_code: str) -> list[dict]:
    data = await get_json(session, f"{ADSBLOL}/hex/{hex_code.lower()}", ttl=10)
    return (data or {}).get("ac") or []


async def live_by_reg(session, reg: str) -> list[dict]:
    data = await get_json(session, f"{ADSBLOL}/reg/{reg.upper()}", ttl=10)
    return (data or {}).get("ac") or []


async def live_near(session, lat: float, lon: float, radius_nm: int) -> list[dict]:
    data = await get_json(session, f"{ADSBLOL}/point/{lat:.4f}/{lon:.4f}/{min(radius_nm, 250)}", ttl=15)
    return (data or {}).get("ac") or []


# ---------------------------------------------------------------------------- routes / aircraft (adsbdb)

async def route_for_callsign(session, callsign: str) -> Optional[dict]:
    data = await get_json(session, f"{ADSBDB}/callsign/{callsign.upper()}", ttl=3600)
    resp = (data or {}).get("response")
    return resp.get("flightroute") if isinstance(resp, dict) else None


async def aircraft_info(session, hex_or_reg: str) -> Optional[dict]:
    data = await get_json(session, f"{ADSBDB}/aircraft/{hex_or_reg.upper()}", ttl=86400)
    resp = (data or {}).get("response")
    return resp.get("aircraft") if isinstance(resp, dict) else None


async def airline_icao(session, iata: str) -> Optional[dict]:
    data = await get_json(session, f"{ADSBDB}/airline/{iata.upper()}", ttl=86400)
    resp = (data or {}).get("response")
    if isinstance(resp, list) and resp:
        # several airlines can share an IATA code; prefer the one that has both codes
        return next((a for a in resp if a.get("icao") and a.get("iata") == iata.upper()), resp[0])
    return None


async def normalize_flight(session, query: str) -> tuple[str, Optional[str]]:
    """
    Turn 'UA 1', 'UAL1', 'ual1' into (icao_callsign, iata_flight_number).
    Returns (query, None) unchanged if it doesn't look like a flight number.
    """
    q = query.upper().replace(" ", "")
    m = FLIGHT_NUMBER_RE.match(q)
    if not m:
        return q, None
    prefix, number = m.groups()
    if len(prefix) == 3:
        return q, None
    airline = await airline_icao(session, prefix)
    if airline and airline.get("icao"):
        return f"{airline['icao']}{number}", f"{prefix}{number}"
    return q, f"{prefix}{number}"


# ---------------------------------------------------------------------------- weather (aviationweather.gov)

async def metar(session, icao: str) -> Optional[dict]:
    data = await get_json(session, f"{AWC}/metar", params={"ids": icao.upper(), "format": "json"}, ttl=300)
    return data[0] if isinstance(data, list) and data else None


async def taf(session, icao: str) -> Optional[str]:
    async with session.get(f"{AWC}/taf", params={"ids": icao.upper(), "format": "raw"}, headers=HEADERS,
                           timeout=aiohttp.ClientTimeout(total=15)) as r:
        if r.status != 200:
            return None
        text = (await r.text()).strip()
    return text or None


# ---------------------------------------------------------------------------- schedules (AeroDataBox)

def aerodatabox_enabled() -> bool:
    return bool(os.getenv("AERODATABOX_KEY"))


async def _adb(session, path: str, params: dict = None, ttl: float = 120) -> Any:
    key = os.getenv("AERODATABOX_KEY")
    if not key:
        raise NoApiKey()
    headers = {"X-RapidAPI-Key": key, "X-RapidAPI-Host": "aerodatabox.p.rapidapi.com"}
    return await get_json(session, f"{AERODATABOX}{path}", params=params, headers=headers, ttl=ttl)


async def flight_status(session, number: str, date_local: Optional[str] = None) -> list[dict]:
    path = f"/flights/number/{number.replace(' ', '')}" + (f"/{date_local}" if date_local else "")
    data = await _adb(session, path, {"withAircraftImage": "true", "withLocation": "false"})
    return data if isinstance(data, list) else []


async def airport_board(session, icao: str, start_local: str, end_local: str, direction: str = "Both") -> dict:
    """FIDS for an airport between two local times (YYYY-MM-DDTHH:mm, max 12h apart)."""
    params = {"direction": direction, "withLeg": "true", "withCancelled": "true", "withCodeshared": "false",
              "withCargo": "false", "withPrivate": "false"}
    data = await _adb(session, f"/flights/airports/icao/{icao.upper()}/{start_local}/{end_local}", params)
    return data or {"departures": [], "arrivals": []}


async def airport_board_relative(session, icao: str, offset_minutes: int = -30, duration_minutes: int = 360,
                                 direction: str = "Both") -> dict:
    """FIDS for an airport relative to the airport's current local time (duration max 720)."""
    params = {"offsetMinutes": offset_minutes, "durationMinutes": min(duration_minutes, 720), "direction": direction,
              "withLeg": "true", "withCancelled": "true", "withCodeshared": "false", "withCargo": "false",
              "withPrivate": "false"}
    data = await _adb(session, f"/flights/airports/icao/{icao.upper()}", params)
    return data or {"departures": [], "arrivals": []}
