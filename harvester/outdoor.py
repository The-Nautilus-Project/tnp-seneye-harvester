"""Outdoor air at Gibraltar, and whether the nursery window should be open.

The nursery's damp comes from the tanks: warm water evaporating into a closed
portacabin all night. Opening the window helps only when the air outside holds
less water than the air inside, and relative humidity cannot say when that is,
because it depends on temperature as much as on moisture. Air at 12 degrees
and 85% outside carries about 9 g of water per cubic metre; the nursery at 17
degrees and 78% carries about 11. The outside reads wetter and is drier. So
the comparison is made on absolute humidity, grams of water vapour per cubic
metre, and the percentages are shown only as context.

Two sources, read every harvest, both free and without a key:

* the METAR from Gibraltar airport (LXGB), from aviationweather.gov. A real
  measurement about two kilometres from the North Mole. Its temperature and
  dew point are whole degrees, which puts about 0.4 g/m3 of rounding on the
  humidity worked out from them, and the airport does not report through the
  night, which is exactly when the window question matters most.
* Open-Meteo's current conditions for the same spot. A model, not an
  instrument, but available every hour of the day and to a tenth of a degree.

The METAR is used whenever it is fresh, Open-Meteo otherwise, and the
dashboard says which one it is reading.

Nothing here touches the window. The page is advice for whoever is in the
nursery, the same way it reports the chillers without switching them.
"""

from __future__ import annotations

import json
import math
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any

METAR_URL = "https://aviationweather.gov/api/data/metar"
FORECAST_URL = "https://api.open-meteo.com/v1/forecast"
USER_AGENT = "tnp-seneye-harvester (The Nautilus Project nursery monitor)"

# Weather codes in a METAR that mean water is falling. RA rain, DZ drizzle,
# SH showers, TS thunderstorm. Fog and mist (FG, BR) are left out on purpose:
# they are already in the humidity figure, which is what decides.
WET_WEATHER = ("RA", "DZ", "SH", "TS")

DEFAULTS = {
    "latitude": 36.1408,
    "longitude": -5.3536,
    "metar_station": "LXGB",
    "metar_max_age_minutes": 90,
    "model_max_age_minutes": 120,
    "open_margin_gm3": 0.5,
    "close_margin_gm3": 0.0,
    "sump_floor_c": 14.0,
    "stale_hours": 3,
    # Sumps left out of the coldest-sump checks, by sump code.
    "check_exclude": [],
}


class OutdoorError(RuntimeError):
    pass


def settings(config: dict[str, Any]) -> dict[str, Any]:
    cfg = dict(DEFAULTS)
    cfg.update({k: v for k, v in (config.get("window") or {}).items()
                if not k.startswith("_")})
    cfg.setdefault("enabled", True)
    return cfg


# --------------------------------------------------------------------------
# Humidity arithmetic
# --------------------------------------------------------------------------

def vapour_pressure(t_c: float) -> float:
    """Saturation vapour pressure over water in hPa (Magnus, Alduchov and
    Eskridge 1996 coefficients)."""
    return 6.1094 * math.exp(17.625 * t_c / (t_c + 243.04))


def absolute_humidity(t_c: float | None, rh: float | None = None,
                      dew_c: float | None = None) -> float | None:
    """Grams of water vapour per cubic metre of air, from temperature and
    either relative humidity or dew point."""
    if t_c is None:
        return None
    if dew_c is not None:
        e = vapour_pressure(dew_c)
    elif rh is not None:
        e = vapour_pressure(t_c) * rh / 100.0
    else:
        return None
    return 216.7 * e / (273.15 + t_c)


def dew_point(t_c: float | None, rh: float | None) -> float | None:
    if t_c is None or rh is None or rh <= 0:
        return None
    g = math.log(rh / 100.0) + 17.625 * t_c / (243.04 + t_c)
    return 243.04 * g / (17.625 - g)


def relative_humidity(t_c: float | None, dew_c: float | None) -> float | None:
    if t_c is None or dew_c is None:
        return None
    return min(100.0, 100.0 * vapour_pressure(dew_c) / vapour_pressure(t_c))


# --------------------------------------------------------------------------
# Readings
# --------------------------------------------------------------------------

@dataclass
class OutdoorReading:
    source: str            # "metar" or "model"
    observed_at: int       # unix seconds, when the conditions applied
    fetched_at: int
    air_temperature: float | None
    humidity: float | None
    dew_point: float | None
    wet: int | None        # 1 if rain or drizzle is falling, 0 if not
    detail: str | None = None

    def as_row(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "reading_time": self.observed_at,
            "fetched_at": self.fetched_at,
            "air_temperature": self.air_temperature,
            "humidity": self.humidity,
            "dew_point": self.dew_point,
            "wet": self.wet,
            "detail": self.detail,
        }


def _num(value: Any) -> float | None:
    try:
        if value is None or value == "":
            return None
        return float(value)
    except (TypeError, ValueError):
        return None


def parse_metar(payload: Any, fetched_at: int) -> OutdoorReading | None:
    """One reading from aviationweather.gov's JSON, which is a list of
    observations, newest first."""
    if isinstance(payload, dict):
        payload = [payload]
    if not payload:
        return None
    ob = payload[0]
    t = _num(ob.get("temp"))
    td = _num(ob.get("dewp"))
    observed = ob.get("obsTime")
    if t is None or td is None or observed is None:
        return None
    wx = str(ob.get("wxString") or "")
    return OutdoorReading(
        source="metar",
        observed_at=int(observed),
        fetched_at=fetched_at,
        air_temperature=t,
        humidity=round(relative_humidity(t, td), 1),
        dew_point=td,
        wet=1 if any(code in wx for code in WET_WEATHER) else 0,
        detail=ob.get("rawOb"),
    )


def parse_model(payload: dict[str, Any], fetched_at: int) -> OutdoorReading | None:
    """One reading from Open-Meteo's `current` block, requested with
    timeformat=unixtime."""
    cur = (payload or {}).get("current") or {}
    t = _num(cur.get("temperature_2m"))
    rh = _num(cur.get("relative_humidity_2m"))
    observed = cur.get("time")
    if t is None or rh is None or observed is None:
        return None
    td = _num(cur.get("dew_point_2m"))
    if td is None:
        td = dew_point(t, rh)
    rain = _num(cur.get("precipitation"))
    return OutdoorReading(
        source="model",
        observed_at=int(observed),
        fetched_at=fetched_at,
        air_temperature=t,
        humidity=rh,
        dew_point=round(td, 1) if td is not None else None,
        wet=None if rain is None else (1 if rain > 0 else 0),
        detail=None,
    )


def _get_json(url: str, timeout: float = 20) -> Any:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT,
                                                   "Accept": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read()
    except urllib.error.HTTPError as exc:
        raise OutdoorError(f"{url.split('?')[0]} answered HTTP {exc.code}") from exc
    except urllib.error.URLError as exc:
        raise OutdoorError(f"{url.split('?')[0]} unreachable: {exc.reason}") from exc
    if not body.strip():
        # aviationweather.gov answers 204 with an empty body when the station
        # has nothing recent, which is normal overnight at Gibraltar.
        return []
    try:
        return json.loads(body)
    except ValueError as exc:
        raise OutdoorError(f"{url.split('?')[0]} sent something that is not JSON") from exc


def fetch(config: dict[str, Any], getter=_get_json,
          now: int | None = None) -> tuple[list[OutdoorReading], list[str]]:
    """Read both sources. Either can fail without stopping the other."""
    cfg = settings(config)
    now = int(now if now is not None else time.time())
    readings: list[OutdoorReading] = []
    problems: list[str] = []

    station = cfg.get("metar_station")
    if station:
        url = METAR_URL + "?" + urllib.parse.urlencode(
            {"ids": station, "format": "json", "hours": 3})
        try:
            r = parse_metar(getter(url), now)
            if r:
                readings.append(r)
        except OutdoorError as exc:
            problems.append(str(exc))

    url = FORECAST_URL + "?" + urllib.parse.urlencode({
        "latitude": cfg["latitude"],
        "longitude": cfg["longitude"],
        "current": "temperature_2m,relative_humidity_2m,dew_point_2m,precipitation",
        "timeformat": "unixtime",
        "timezone": "GMT",
    })
    try:
        r = parse_model(getter(url), now)
        if r:
            readings.append(r)
    except OutdoorError as exc:
        problems.append(str(exc))

    return readings, problems


def load(store, config: dict[str, Any], getter=_get_json) -> dict[str, Any]:
    cfg = settings(config)
    if not cfg.get("enabled"):
        return {"skipped": 1}
    readings, problems = fetch(config, getter)
    inserted = store.insert_outdoor(r.as_row() for r in readings)
    return {"read": len(readings), "inserted": inserted, "problems": problems}


# --------------------------------------------------------------------------
# The advice
# --------------------------------------------------------------------------

def pick_outdoor(rows: list[dict[str, Any]], cfg: dict[str, Any],
                 now: int) -> dict[str, Any] | None:
    """The outdoor reading to judge by: the newest METAR if it is fresh,
    otherwise the newest model reading if that is, otherwise nothing."""
    newest: dict[str, dict[str, Any]] = {}
    for r in rows:
        src = r.get("source")
        if src not in newest or int(r["reading_time"]) > int(newest[src]["reading_time"]):
            newest[src] = r
    limits = {"metar": cfg["metar_max_age_minutes"] * 60,
              "model": cfg["model_max_age_minutes"] * 60}
    for src in ("metar", "model"):
        r = newest.get(src)
        if r and now - int(r["reading_time"]) <= limits[src]:
            return r
    return None


def advise(inside: dict[str, Any] | None, outside: dict[str, Any] | None,
           coldest_sump: float | None, cfg: dict[str, Any]) -> dict[str, Any]:
    """Open, close, either, or unknown, with the reason.

    `inside` is {"air_temperature", "humidity"} from the nursery sensor;
    `outside` an outdoor row; `coldest_sump` the lowest current sump
    temperature, or None.

    The two margins make a dead band. Open needs the outside to be clearly
    drier, by `open_margin_gm3`, which is more than the METAR's own rounding.
    Close needs it to be no drier at all. In between the window makes little
    difference either way and the page says so, rather than flipping between
    open and close every half hour on a tenth of a gram.
    """
    out = {"action": "unknown", "reasons": []}
    if not inside or inside.get("air_temperature") is None or inside.get("humidity") is None:
        out["reasons"].append("No current reading from the nursery air sensor.")
        return out
    if not outside:
        out["reasons"].append("No recent outdoor reading.")
        return out

    t_in, rh_in = float(inside["air_temperature"]), float(inside["humidity"])
    t_out = _num(outside.get("air_temperature"))
    ah_in = absolute_humidity(t_in, rh=rh_in)
    ah_out = absolute_humidity(t_out, rh=_num(outside.get("humidity")),
                               dew_c=_num(outside.get("dew_point")))
    if ah_in is None or ah_out is None:
        out["reasons"].append("The outdoor reading is incomplete.")
        return out

    diff = ah_in - ah_out
    out.update({
        "inside_ah": round(ah_in, 1),
        "outside_ah": round(ah_out, 1),
        "inside_dew": _round1(dew_point(t_in, rh_in)),
        "outside_dew": _round1(_num(outside.get("dew_point"))),
        "difference": round(diff, 1),
    })

    # Guards first: each one is a reason to keep the window shut whatever the
    # moisture says.
    if outside.get("wet") == 1:
        out["action"] = "close"
        out["reasons"].append("It is raining outside.")
        return out
    floor = cfg.get("sump_floor_c")
    if (coldest_sump is not None and floor is not None and t_out is not None
            and coldest_sump < float(floor) and t_out < coldest_sump):
        out["action"] = "close"
        out["reasons"].append(
            f"The coldest sump is down to {coldest_sump:.1f} °C and the air outside "
            f"is colder still, so an open window would keep cooling the water."
        )
        return out

    if diff >= float(cfg["open_margin_gm3"]):
        out["action"] = "open"
        out["reasons"].append(
            f"The air outside holds {diff:.1f} g/m³ less water than the air inside, "
            "so letting it in will dry the nursery."
        )
    elif diff <= float(cfg["close_margin_gm3"]):
        out["action"] = "close"
        out["reasons"].append(
            "The air outside holds as much water as the air inside, or more, so an "
            "open window would add moisture, not remove it."
        )
    else:
        out["action"] = "either"
        out["reasons"].append(
            "Inside and outside hold about the same amount of water, so the window "
            "makes little difference right now."
        )
    return out


def _round1(v: float | None) -> float | None:
    return None if v is None else round(v, 1)
