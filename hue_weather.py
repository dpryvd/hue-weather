#!/usr/bin/env python3
"""hue_weather - turn a Philips Hue light into a morning weather indicator.

Standard library only (Python 3.9+). Talks to the Hue bridge over its local
CLIP v2 API and pulls the forecast from Open-Meteo (free, no API key).

Steady color  = today's temperature (see temp_bands in the config).
Effect        = precipitation expected later today: lightning strikes, ice flicker, or a pulse between the temp color and
                white (snow) / blue (rain) / gray (cloudy) / yellow (sunny).

Commands:
  discover      find Hue bridges on your LAN
  pair          create an application key (press the bridge's link button first)
  lights        list lights / rooms / zones so you can pick the target
  preview       fetch today's forecast and print what the light will show
  run           drive the light now until the window closes (cron/timer use)
  daemon        run forever, activating inside the window each enabled day
  test-legend   cycle the light through every legend color, then restore it
  set-zip ZIP   look up a zip code and save it as the forecast location

Location: `set-zip 12345`, the dashboard's Location card, or "location": {"zip": "12345"}
in config.json. Pass --zip 12345 before a command to try another place without saving it
(e.g.  hue_weather.py --zip 10001 preview).
"""
from __future__ import annotations

import argparse
import copy
import json
import logging
import random
import re
import signal
import socket
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta
from datetime import time as dtime
from pathlib import Path

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    ZoneInfo = None

log = logging.getLogger("hue_weather")
DEFAULT_CONFIG_PATH = Path(__file__).with_name("config.json")

DEFAULTS = {
    "bridge_ip": "",
    "app_key": "",
    "bridge_ca_file": None,          # optional: Hue root CA PEM to verify the bridge cert
    "target": {"type": "light", "name": "Entryway"},   # type: light | room | zone
    # Where the forecast is for. Easiest: just a zip code, e.g. {"zip": "90210"}.
    # The zip is looked up once (zippopotam.us for the place, Open-Meteo for its time zone)
    # and cached in location_cache.json next to the config, so later starts need no lookup.
    # Or skip the zip and give name/latitude/longitude (and timezone) directly.
    "location": {
        "zip": None,
        "country": "us",      # country code for the zip lookup
        "name": None,
        "latitude": None,
        "longitude": None,
        "timezone": None,     # IANA name; taken from the zip's location when not set
    },
    "window": {"start": "06:30", "end": "12:00",
               "days": ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]},
    "outlook": {"start_hour": 7, "end_hour": 19},   # forecast hours considered (local)
    "units": "fahrenheit",                          # thresholds below are in these units
    "temp_field": "temperature",                    # temperature | feels_like
    "temp_basis": "high",                           # high | low | mean | now
    "brightness": 60,
    "refresh_minutes": 30,
    "respect_manual_off": True,   # if someone switches it off, leave it off until tomorrow
    "end_action": "restore",      # restore | off | leave
    "precip": {"threshold_pct": 40},
    "sunny_max_cloud_pct": 40,   # dry day: mean cloud cover <= this is "sunny", else "cloudy"
    # Every day plays one effect, then holds the temp color, forever (until noon).
    # Step = [color | "off" | "base", brightness %, hold_ms, fade_ms(optional)].
    #   hold_ms counts from when the command is sent; fade_ms is the bulb's transition.
    # return_ms = fade back to the temp color; hold_s = time on the temp color after that.
    # jitter randomizes each hold by +/- that fraction so lightning never looks canned.
    # If an effect color is too close to the day's temp color to see (sun yellow on a
    # 60-74 yellow day), the temp color is dimmed so the pulse becomes bright/dim.
    "cycle_hold_s": 2.5,
    "effects": {
        "thunder": {"jitter": 0.4, "steps": [            # white strikes on black
            ["off", 0, 120], ["#ffffff", 100, 70], ["off", 0, 90], ["#ffffff", 100, 50],
            ["off", 0, 380], ["#ffffff", 100, 180], ["off", 0, 220]]},
        "freezing": {"steps": [                          # icy white/blue glitter
            ["#ffffff", 100, 110], ["#0030ff", 100, 110], ["#ffffff", 100, 110],
            ["#0030ff", 100, 110], ["#ffffff", 100, 110], ["#0030ff", 100, 110]]},
        "snow":   {"steps": [["#ffffff", 100, 1300, 700]], "return_ms": 700, "hold_s": 1.8},
        "rain":   {"steps": [["#0030ff", 100, 1300, 700]], "return_ms": 700, "hold_s": 1.8},
        "cloudy": {"steps": [["#d8e0ff", 15, 1300, 700]], "return_ms": 700, "hold_s": 1.8},
        "sunny":  {"steps": [["#ffc800", 100, 1300, 700]], "return_ms": 700, "hold_s": 1.8},
    },
    "contrast_min_xy": 0.06,     # closer than this = same color on the bulb
    "contrast_dim_brightness": 20,
    "temp_bands": [
        {"below": 10, "color": "#ff0080", "label": "brutal (single digits & below)"},
        {"below": 20, "color": "#c000ff", "label": "bitter (10-19)"},
        {"below": 32, "color": "#0030ff", "label": "freezing (20-31)"},
        {"below": 45, "color": "#00d0ff", "label": "cold (32-44)"},
        {"below": 60, "color": "#00ff30", "label": "cool (45-59)"},
        {"below": 75, "color": "#ffc800", "label": "mild (60-74)"},
        {"below": 85, "color": "#ff5000", "label": "warm (75-84)"},
        {"below": None, "color": "#ff0000", "label": "hot (85+)"},
    ],
    "no_data": {"color": "#ffb060", "brightness": 20},   # forecast unreachable
}

WMO = {
    0: "clear", 1: "mainly clear", 2: "partly cloudy", 3: "overcast",
    45: "fog", 48: "rime fog",
    51: "light drizzle", 53: "drizzle", 55: "heavy drizzle",
    56: "light freezing drizzle", 57: "freezing drizzle",
    61: "light rain", 63: "rain", 65: "heavy rain",
    66: "light freezing rain", 67: "freezing rain",
    71: "light snow", 73: "snow", 75: "heavy snow", 77: "snow grains",
    80: "light showers", 81: "showers", 82: "violent showers",
    85: "snow showers", 86: "heavy snow showers",
    95: "thunderstorm", 96: "thunderstorm w/ hail", 99: "thunderstorm w/ heavy hail",
}
SEVERITY = {None: 0, "rain": 1, "snow": 2, "freezing": 3, "thunder": 4}
SKY_CODES_SUNNY = (0, 1)   # fallback if cloud_cover is missing
DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]


def precip_kind(code: int | None) -> str | None:
    if code is None:
        return None
    if code in (95, 96, 99):
        return "thunder"
    if code in (56, 57, 66, 67):
        return "freezing"
    if code in (71, 73, 75, 77, 85, 86):
        return "snow"
    if 51 <= code <= 65 or code in (80, 81, 82):
        return "rain"
    return None


# --------------------------------------------------------------------------- config
def deep_merge(base: dict, over: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def load_config(path: Path, zip_code: str | None = None) -> dict:
    """Read the config over the defaults and resolve its location.

    zip_code (the --zip option) overrides whatever location the file sets.
    """
    raw = json.loads(path.read_text()) if path.exists() else {}
    cfg = deep_merge(DEFAULTS, raw)
    if zip_code:
        cfg["location"].update(zip=zip_code, name=None, latitude=None, longitude=None, timezone=None)
    try:
        resolve_location(cfg, path.with_name("location_cache.json"))
    except (OSError, RuntimeError, ValueError, KeyError, IndexError) as e:
        raise SystemExit(f"location lookup failed: {e}")
    return cfg


def normalize_zip(zip_code, country: str) -> str:
    z = str(zip_code).strip()
    if country == "us" and z.isdigit() and len(z) < 5:   # 501 written as a number in JSON
        z = z.zfill(5)
    return z


def lookup_zip(zip_code: str, country: str, http=None) -> dict:
    """Zip code -> {zip, name, latitude, longitude, timezone}. Free APIs, no key."""
    http = http or http_json
    url = (f"https://api.zippopotam.us/{urllib.parse.quote(country)}/"
           f"{urllib.parse.quote(zip_code)}")
    try:
        z = http("GET", url, timeout=15)
    except RuntimeError as e:
        if "HTTP 404" in str(e):
            raise SystemExit(f"zip code {zip_code!r} not found (country {country!r})")
        raise
    p = z["places"][0]
    lat, lon = float(p["latitude"]), float(p["longitude"])
    state = p.get("state abbreviation") or p.get("state") or ""
    name = ", ".join(s for s in (p.get("place name", ""), state) if s) or zip_code
    tz = None
    try:   # Open-Meteo reports the IANA zone for any point
        q = urllib.parse.urlencode({"latitude": lat, "longitude": lon, "timezone": "auto",
                                    "forecast_days": 1, "current": "temperature_2m"})
        tz = http("GET", "https://api.open-meteo.com/v1/forecast?" + q, timeout=15).get("timezone")
    except Exception as e:
        log.warning("could not look up the time zone for %s: %s", name, e)
    return {"zip": zip_code, "name": name, "latitude": lat, "longitude": lon, "timezone": tz}


def resolve_location(cfg: dict, cache_path: Path | None = None, http=None) -> dict:
    """Fill cfg["location"] name/latitude/longitude/timezone from its zip (cached)."""
    loc = cfg["location"]
    if loc.get("zip"):
        country = (loc.get("country") or "us").lower()
        zip_code = normalize_zip(loc["zip"], country)
        key = f"{country}/{zip_code}"
        cache = {}
        if cache_path and cache_path.exists():
            try:
                cache = json.loads(cache_path.read_text())
            except ValueError:
                cache = {}
        hit = cache.get(key)
        if not hit:
            hit = lookup_zip(zip_code, country, http)
            log.info("zip %s -> %s (%.4f, %.4f) %s", zip_code, hit["name"],
                     hit["latitude"], hit["longitude"], hit["timezone"])
            if cache_path and hit.get("timezone"):   # don't cache a half answer
                cache[key] = hit
                try:
                    cache_path.write_text(json.dumps(cache, indent=2) + "\n")
                except OSError as e:
                    log.warning("could not write %s: %s", cache_path, e)
        loc.update(zip=zip_code, name=hit["name"], latitude=hit["latitude"],
                   longitude=hit["longitude"])
        if not loc.get("timezone"):
            loc["timezone"] = hit.get("timezone")
    if loc.get("latitude") is None or loc.get("longitude") is None:
        raise SystemExit('no location set: add "location": {"zip": "12345"} to config.json '
                         "or pass --zip")
    if not loc.get("name"):
        loc["name"] = f"{float(loc['latitude']):.3f}, {float(loc['longitude']):.3f}"
    return cfg


def save_config_keys(path: Path, **keys) -> None:
    raw = json.loads(path.read_text()) if path.exists() else {}
    raw.update(keys)
    path.write_text(json.dumps(raw, indent=2) + "\n")


def save_location_zip(path: Path, zip_code, http=None) -> dict:
    """Make zip_code the forecast location in config.json and return the resolved location.

    The zip is looked up first, so a typo or an unknown zip is refused (SystemExit with a
    readable message) before anything is written. The saved "location" is just the zip (plus
    its country, if the config named one): the old place's name, point and time zone are
    dropped so they can't linger. The previous config is kept as config.json.bak.
    """
    raw = json.loads(path.read_text()) if path.exists() else {}
    old = raw.get("location") if isinstance(raw.get("location"), dict) else {}
    country = (old.get("country") or "us").lower()
    z = normalize_zip(zip_code, country)
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 -]{1,9}", z):
        raise SystemExit(f"{str(zip_code).strip()!r} doesn't look like a zip code")
    probe = deep_merge(DEFAULTS, {"location": {"zip": z, "country": country}})
    try:
        resolve_location(probe, path.with_name("location_cache.json"), http)
    except (OSError, RuntimeError, ValueError, KeyError, IndexError) as e:
        raise SystemExit(f"couldn't look up zip code {z}: {e}")
    raw["location"] = {"zip": z, **({"country": old["country"]} if old.get("country") else {})}
    if path.exists():
        path.with_suffix(".json.bak").write_text(path.read_text())
    path.write_text(json.dumps(raw, indent=2) + "\n")
    return probe["location"]


def tz_of(cfg: dict):
    name = cfg["location"].get("timezone")
    if name and ZoneInfo:
        try:
            return ZoneInfo(name)
        except Exception:
            # Windows ships no tz database; guessing local time could shift the window.
            raise SystemExit(f"timezone {name!r} not found - run: python -m pip install tzdata")
    return datetime.now().astimezone().tzinfo


# --------------------------------------------------------------------------- http
def http_json(method: str, url: str, body=None, headers=None, ctx=None, timeout=10):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Accept", "application/json")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as r:
            raw = r.read()
    except urllib.error.HTTPError as e:
        detail = e.read().decode(errors="replace")[:300]
        raise RuntimeError(f"{method} {url} -> HTTP {e.code}: {detail}") from None
    return json.loads(raw) if raw else None


def bridge_ssl_context(ca_file: str | None = None) -> ssl.SSLContext:
    # The bridge presents a cert signed by Signify's own CA with CN = bridge id,
    # so hostname checks never pass on an IP. Verify against the CA if supplied.
    ctx = ssl.create_default_context(cafile=ca_file) if ca_file else ssl.create_default_context()
    ctx.check_hostname = False
    if not ca_file:
        ctx.verify_mode = ssl.CERT_NONE
    return ctx


# --------------------------------------------------------------------------- color
def hex_to_rgb(h: str) -> tuple[int, int, int]:
    h = h.lstrip("#")
    return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))  # type: ignore[return-value]


def rgb_to_xy(rgb) -> tuple[float, float]:
    """sRGB -> CIE 1931 xy. The bridge clips to each bulb's gamut itself."""
    def lin(c):
        c /= 255.0
        return ((c + 0.055) / 1.055) ** 2.4 if c > 0.04045 else c / 12.92
    r, g, b = (lin(c) for c in rgb)
    X = r * 0.4124 + g * 0.3576 + b * 0.1805
    Y = r * 0.2126 + g * 0.7152 + b * 0.0722
    Z = r * 0.0193 + g * 0.1192 + b * 0.9505
    s = X + Y + Z
    if s == 0:
        return (0.3127, 0.3290)
    return (round(X / s, 4), round(Y / s, 4))


def hex_to_xy(h: str) -> tuple[float, float]:
    return rgb_to_xy(hex_to_rgb(h))


def band_for(temp: float, bands: list[dict]) -> dict:
    for b in bands:
        if b.get("below") is None or temp < b["below"]:
            return b
    return bands[-1]


# --------------------------------------------------------------------------- weather
def fetch_forecast(cfg: dict) -> dict:
    loc = cfg["location"]
    unit = "celsius" if cfg["units"].lower().startswith("c") else "fahrenheit"
    q = urllib.parse.urlencode({
        "latitude": loc["latitude"],
        "longitude": loc["longitude"],
        "hourly": "temperature_2m,apparent_temperature,precipitation_probability,"
                  "weather_code,cloud_cover,wind_speed_10m",
        "temperature_unit": unit,
        "wind_speed_unit": "mph" if unit == "fahrenheit" else "kmh",
        "timezone": loc.get("timezone", "auto"),
        "forecast_days": 2,
    })
    return http_json("GET", "https://api.open-meteo.com/v1/forecast?" + q, timeout=15)


@dataclass
class Outlook:
    window: tuple[int, int]
    temp: float          # temperature driving the color
    high: float
    low: float
    pop_max: int
    kind: str            # thunder | freezing | snow | rain | cloudy | sunny
    cloud_mean: int
    first_wet: datetime | None
    worst_code: int
    band: dict

    def describe(self, cfg: dict) -> str:
        u = "°C" if cfg["units"].lower().startswith("c") else "°F"
        s = (f"{cfg['location']['name']} {self.window[0]:02d}-{self.window[1]:02d}h: "
             f"high {self.high:.0f}{u} / low {self.low:.0f}{u}, "
             f"{WMO.get(self.worst_code, f'code {self.worst_code}')}, clouds {self.cloud_mean}%, "
             f"precip max {self.pop_max}% -> temp {self.band['color']} "
             f"[{self.band.get('label', '')}], effect {self.kind}")
        if self.first_wet:
            s += f" (precip from {self.first_wet:%H:%M})"
        return s


def summarize(fc: dict, cfg: dict, now: datetime) -> Outlook:
    h = fc["hourly"]
    field = "apparent_temperature" if cfg["temp_field"] == "feels_like" else "temperature_2m"
    o = cfg["outlook"]
    start, end = max(o["start_hour"], now.hour), o["end_hour"]
    if start >= end:
        start = end - 1
    rows = []
    for i, t in enumerate(h["time"]):
        dt = datetime.fromisoformat(t)
        if dt.date() == now.date() and start <= dt.hour < end:
            rows.append({
                "t": dt,
                "temp": h[field][i],
                "pop": h["precipitation_probability"][i] or 0,
                "code": h["weather_code"][i],
                "cloud": (h.get("cloud_cover") or [None] * len(h["time"]))[i],
            })
    rows = [r for r in rows if r["temp"] is not None]
    if not rows:
        raise RuntimeError("forecast has no usable hours in the outlook window")

    temps = [r["temp"] for r in rows]
    basis = cfg["temp_basis"]
    temp = {"high": max(temps), "low": min(temps), "mean": sum(temps) / len(temps),
            "now": temps[0]}.get(basis, max(temps))

    thr = cfg["precip"]["threshold_pct"]
    wet = [r for r in rows if r["pop"] >= thr]
    kind = None
    for r in wet:
        k = precip_kind(r["code"])
        if SEVERITY[k] > SEVERITY[kind]:
            kind = k
    if wet and kind is None:   # likely precip but the hourly code says cloudy: guess by temp
        cold = 1 if cfg["units"].lower().startswith("c") else 34
        kind = "snow" if min(r["temp"] for r in wet) <= cold else "rain"

    clouds = [r["cloud"] for r in rows if r["cloud"] is not None]
    if clouds:
        cloud_mean = sum(clouds) / len(clouds)
    else:   # no cloud_cover in the response: estimate from the sky codes
        cloud_mean = 100.0 * sum(r["code"] not in SKY_CODES_SUNNY for r in rows) / len(rows)
    if kind is None:
        kind = "sunny" if cloud_mean <= cfg["sunny_max_cloud_pct"] else "cloudy"

    worst = max(rows, key=lambda r: (SEVERITY[precip_kind(r["code"])], r["code"]))["code"]
    return Outlook(
        window=(start, end), temp=temp, high=max(temps), low=min(temps),
        pop_max=max(r["pop"] for r in rows), kind=kind, cloud_mean=round(cloud_mean),
        first_wet=wet[0]["t"] if wet else None, worst_code=worst,
        band=band_for(temp, cfg["temp_bands"]),
    )


# --------------------------------------------------------------------------- hue
class Hue:
    def __init__(self, ip: str, key: str, ca_file: str | None = None):
        if not ip or not key:
            raise SystemExit("bridge_ip / app_key missing - run `discover` and `pair` first")
        self.base = f"https://{ip}/clip/v2/resource"
        self.key = key
        self.ctx = bridge_ssl_context(ca_file)

    def _req(self, method, path, body=None):
        r = http_json(method, f"{self.base}/{path}", body,
                      {"hue-application-key": self.key}, self.ctx)
        if r and r.get("errors"):
            raise RuntimeError(f"bridge error: {r['errors']}")
        return (r or {}).get("data", [])

    def get(self, rtype, rid=None):
        return self._req("GET", rtype if rid is None else f"{rtype}/{rid}")

    def put(self, rtype, rid, body):
        return self._req("PUT", f"{rtype}/{rid}", body)

    def resolve_target(self, t: dict) -> tuple[str, str]:
        kind = t.get("type", "light")
        if t.get("id"):
            return ("light" if kind == "light" else "grouped_light", t["id"])
        name = t["name"].casefold()
        if kind == "light":
            for item in self.get("light"):
                if item["metadata"]["name"].casefold() == name:
                    return ("light", item["id"])
        else:
            for item in self.get(kind):
                if item["metadata"]["name"].casefold() == name:
                    for s in item.get("services", []):
                        if s["rtype"] == "grouped_light":
                            return ("grouped_light", s["rid"])
        raise SystemExit(f"No {kind} named {t['name']!r} on the bridge - run `lights`")

    # A target is one ("light"|"grouped_light", id) tuple or a list of them; every
    # call fans out over the list, so demos can run on several lamps at once.
    @staticmethod
    def _each(tgt):
        return tgt if isinstance(tgt, list) else [tgt]

    def resolve_lights(self, names: list[str]) -> list[tuple[str, str]]:
        by_name = {l["metadata"]["name"].casefold(): l["id"] for l in self.get("light")}
        missing = [n for n in names if n.casefold() not in by_name]
        if missing:
            raise SystemExit(f"No light named {missing}; run `lights` to list names")
        return [("light", by_name[n.casefold()]) for n in names]

    def resolve_room_lights(self, name: str) -> list[tuple[str, str]]:
        for kind in ("room", "zone"):
            for g in self.get(kind):
                if g["metadata"]["name"].casefold() != name.casefold():
                    continue
                ids = []
                for child in g.get("children", []):
                    if child["rtype"] == "light":
                        ids.append(child["rid"])
                    elif child["rtype"] == "device":
                        dev = self.get("device", child["rid"])[0]
                        ids += [s["rid"] for s in dev.get("services", []) if s["rtype"] == "light"]
                if not ids:
                    raise SystemExit(f"{kind} {name!r} has no lights")
                return [("light", i) for i in ids]
        raise SystemExit(f"No room or zone named {name!r}; run `lights`")

    def _snapshot1(self, tgt) -> dict:
        d = self.get(*tgt)[0]
        s: dict = {"on": {"on": d["on"]["on"]}}
        if "dimming" in d:
            s["dimming"] = {"brightness": d["dimming"]["brightness"]}
        ct = d.get("color_temperature") or {}
        if ct.get("mirek_valid") and ct.get("mirek"):
            s["color_temperature"] = {"mirek": ct["mirek"]}
        elif "color" in d:
            s["color"] = {"xy": d["color"]["xy"]}
        return s

    def snapshot(self, tgt):
        snaps = [self._snapshot1(t) for t in self._each(tgt)]
        return snaps if isinstance(tgt, list) else snaps[0]

    def restore(self, tgt, snap) -> None:
        pairs = list(zip(tgt, snap)) if isinstance(tgt, list) else [(tgt, snap)]
        relight_off = []
        for t, s in pairs:
            attrs = {k: v for k, v in s.items() if k != "on"}
            if s["on"]["on"]:
                self.put(*t, {**attrs, "on": {"on": True}, "dynamics": {"duration": 2000}})
            else:
                # A bulb can't take color while off, so set it back, then switch off.
                if attrs:
                    self.put(*t, {**attrs, "on": {"on": True}, "dynamics": {"duration": 0}})
                relight_off.append(t)
        if relight_off:
            time.sleep(0.6)
            for t in relight_off:
                self.put(*t, {"on": {"on": False}})

    def set(self, tgt, xy, brightness, ms=400) -> None:
        body = {
            "on": {"on": True},
            "dimming": {"brightness": float(brightness)},
            "color": {"xy": {"x": xy[0], "y": xy[1]}},
            "dynamics": {"duration": int(ms)},
        }
        for t in self._each(tgt):
            self.put(*t, body)

    def is_on(self, tgt) -> bool:
        return any(bool(self.get(*t)[0]["on"]["on"]) for t in self._each(tgt))

    def off(self, tgt, ms=None) -> None:
        body: dict = {"on": {"on": False}}
        if ms is not None:
            body["dynamics"] = {"duration": int(ms)}
        for t in self._each(tgt):
            self.put(*t, body)


class DryHue(Hue):
    """Logs every command instead of sending it. No bridge needed."""
    def __init__(self, *a, **k):
        self.sent: list = []
        self._on = False

    def resolve_target(self, t):
        return ("light", "dry-run")

    def resolve_lights(self, names):
        return [("light", n) for n in names]

    def resolve_room_lights(self, name):
        return [("light", f"{name}-1"), ("light", f"{name}-2")]

    def _snapshot1(self, tgt):
        return {"on": {"on": False}}

    def is_on(self, tgt):
        return self._on

    def put(self, rtype, rid, body):
        self.sent.append(body)
        if "on" in body:
            self._on = body["on"]["on"]
        log.info("DRY %s/%s %s", rtype, rid, json.dumps(body))
        return []

    def restore(self, tgt, snap):
        for t in self._each(tgt):
            self.put(*t, {"on": {"on": False}})


# --------------------------------------------------------------------------- runner
class Runner:
    def __init__(self, cfg, hue, fetch=fetch_forecast, clock=None, sleep=time.sleep):
        self.cfg, self.hue, self.fetch, self.sleep = cfg, hue, fetch, sleep
        self.tz = tz_of(cfg)
        self.clock = clock or (lambda: datetime.now(self.tz))

    def bounds(self, day: datetime):
        w = self.cfg["window"]
        start = datetime.combine(day.date(), dtime.fromisoformat(w["start"]), self.tz)
        end = datetime.combine(day.date(), dtime.fromisoformat(w["end"]), self.tz)
        return start, end

    def enabled(self, day: datetime) -> bool:
        return DAYS[day.weekday()] in [d.lower()[:3] for d in self.cfg["window"]["days"]]

    def in_window(self, now: datetime) -> bool:
        s, e = self.bounds(now)
        return self.enabled(now) and s <= now < e

    def next_start(self, now: datetime) -> datetime:
        for i in range(8):
            day = now + timedelta(days=i)
            s, _ = self.bounds(day)
            if self.enabled(day) and s > now:
                return s
        raise SystemExit("window.days is empty - nothing to schedule")

    def run_window(self) -> bool:
        now = self.clock()
        if not self.in_window(now):
            log.info("outside the %s-%s window; nothing to do",
                     self.cfg["window"]["start"], self.cfg["window"]["end"])
            return False
        _, end = self.bounds(now)
        cfg = self.cfg
        tgt = self.hue.resolve_target(cfg["target"])
        prior = self.hue.snapshot(tgt) if cfg["end_action"] == "restore" else None
        log.info("window open until %s; target %s/%s", end.strftime("%H:%M"), *tgt)

        outlook, base, next_refresh, stood_down = None, None, now, False
        try:
            while True:
                now = self.clock()
                if now >= end:
                    break
                try:
                    if base and cfg["respect_manual_off"] and not self.hue.is_on(tgt):
                        log.info("light was switched off by hand; leaving it off until tomorrow")
                        stood_down = True
                        break
                    if now >= next_refresh:
                        try:
                            outlook = summarize(self.fetch(cfg), cfg, now)
                            log.info(outlook.describe(cfg))
                            next_refresh = now + timedelta(minutes=cfg["refresh_minutes"])
                        except Exception as e:
                            log.warning("forecast fetch failed: %s (retry in 5 min)", e)
                            next_refresh = now + timedelta(minutes=5)
                        if outlook:
                            base = (hex_to_xy(outlook.band["color"]), cfg["brightness"])
                        else:
                            base = (hex_to_xy(cfg["no_data"]["color"]), cfg["no_data"]["brightness"])
                        self.hue.set(tgt, *base, ms=2000)

                    if outlook and outlook.kind:
                        # effect first, then hold, so the manual-off check above always
                        # runs against a settled base color rather than mid-strobe
                        self.play(tgt, cfg["effects"][outlook.kind], base)
                    else:
                        left = min((end - now).total_seconds(),
                                   (next_refresh - now).total_seconds(), 30)
                        self.sleep(max(1.0, left))
                except Exception as e:  # bridge hiccup, Wi-Fi drop, 429 ...
                    log.warning("bridge error: %s (retrying in 30 s)", e)
                    self.sleep(30)
        finally:
            if not stood_down:
                self.finish(tgt, prior)
        return True

    def effect_base(self, effect: dict, base):
        """Dim the temp color if an effect color would be invisible against it."""
        bx, by = base[0]
        for step in effect["steps"]:
            if step[0] in ("off", "base"):
                continue
            x, y = hex_to_xy(step[0])
            if ((x - bx) ** 2 + (y - by) ** 2) ** 0.5 < self.cfg["contrast_min_xy"]:
                return (base[0], self.cfg["contrast_dim_brightness"])
        return base

    def play(self, tgt, effect: dict, base) -> None:
        """Run one pass of an effect, ending back on the base (temperature) color."""
        base = self.effect_base(effect, base)
        jitter = effect.get("jitter", 0.0)
        for step in effect["steps"]:
            color, bri, hold = step[0], step[1], step[2]
            fade = step[3] if len(step) > 3 else 0
            if color == "off":
                self.hue.off(tgt, ms=fade)
            elif color == "base":
                self.hue.set(tgt, base[0], base[1], ms=fade)
            else:
                self.hue.set(tgt, hex_to_xy(color), bri, ms=fade)
            self.sleep(hold * (1 + random.uniform(-jitter, jitter)) / 1000.0)
        self.hue.set(tgt, *base, ms=effect.get("return_ms", 150))
        self.sleep(effect.get("hold_s", self.cfg["cycle_hold_s"]))

    def finish(self, tgt, prior) -> None:
        action = self.cfg["end_action"]
        try:
            if action == "off":
                self.hue.off(tgt)
            elif action == "restore" and prior:
                self.hue.restore(tgt, prior)
            log.info("window closed (%s)", action)
        except Exception as e:
            log.warning("could not %s the light at window end: %s", action, e)

    def daemon(self) -> None:
        while True:
            if self.in_window(self.clock()):
                self.run_window()
            nxt = self.next_start(self.clock())
            log.info("next window opens %s", nxt.strftime("%a %Y-%m-%d %H:%M %Z"))
            while (now := self.clock()) < nxt:   # short naps survive sleep/clock changes
                self.sleep(min(300.0, (nxt - now).total_seconds()))


# --------------------------------------------------------------------------- commands
def cmd_discover(cfg, args):
    try:
        found = http_json("GET", "https://discovery.meethue.com/")
    except Exception as e:
        raise SystemExit(f"discovery failed ({e}). Check your router's DHCP table instead.")
    if not found:
        print("No bridges reported. Is the bridge online and linked to your Hue account?")
    for b in found or []:
        print(f"bridge {b['id']}  ip {b['internalipaddress']}")


def cmd_pair(cfg, args):
    ip = args.ip or cfg["bridge_ip"]
    if not ip:
        raise SystemExit("give the bridge IP: pair --ip 192.168.x.y")
    ctx = bridge_ssl_context()
    devicetype = f"hue_weather#{socket.gethostname()[:19]}"
    print("Press the round link button on the bridge now (waiting up to 60 s)...")
    for _ in range(30):
        item = http_json("POST", f"https://{ip}/api",
                         {"devicetype": devicetype}, ctx=ctx)[0]
        if "success" in item:
            key = item["success"]["username"]
            save_config_keys(args.config, bridge_ip=ip, app_key=key)
            print(f"Paired. Key saved to {args.config}")
            return
        if item.get("error", {}).get("type") != 101:   # 101 = link button not pressed
            raise SystemExit(f"bridge said: {item}")
        time.sleep(2)
    raise SystemExit("Timed out - link button wasn't pressed.")


def cmd_lights(cfg, args):
    hue = Hue(cfg["bridge_ip"], cfg["app_key"], cfg["bridge_ca_file"])
    print("LIGHTS")
    for l in sorted(hue.get("light"), key=lambda x: x["metadata"]["name"]):
        color = "color" if "color" in l else "white-only"
        print(f"  {l['metadata']['name']:<28} {color:<10} id={l['id']}")
    for kind in ("room", "zone"):
        print(kind.upper() + "S")
        for g in sorted(hue.get(kind), key=lambda x: x["metadata"]["name"]):
            gl = [s["rid"] for s in g.get("services", []) if s["rtype"] == "grouped_light"]
            print(f"  {g['metadata']['name']:<28} grouped_light={gl[0] if gl else '-'}")


def cmd_preview(cfg, args):
    tz = tz_of(cfg)
    now = datetime.now(tz)
    fc = fetch_forecast(cfg)
    o = summarize(fc, cfg, now)
    print(o.describe(cfg))
    h = fc["hourly"]
    thr = cfg["precip"]["threshold_pct"]
    print("\n hour  temp  feels  precip  conditions")
    for i, t in enumerate(h["time"]):
        dt = datetime.fromisoformat(t)
        if dt.date() == now.date() and o.window[0] <= dt.hour < o.window[1]:
            pop = h["precipitation_probability"][i] or 0
            mark = " *" if pop >= thr else ""
            print(f" {dt:%H}:00 {h['temperature_2m'][i]:5.0f} {h['apparent_temperature'][i]:6.0f}"
                  f"  {pop:5d}%  {WMO.get(h['weather_code'][i], h['weather_code'][i])}{mark}")


def cmd_run(cfg, args):
    hue = DryHue() if args.dry_run else Hue(cfg["bridge_ip"], cfg["app_key"], cfg["bridge_ca_file"])
    r = Runner(cfg, hue)
    if args.force:   # ignore the clock: run for N minutes starting now
        now = r.clock()
        cfg["window"]["start"] = (now - timedelta(minutes=1)).strftime("%H:%M")
        cfg["window"]["end"] = min(now + timedelta(minutes=args.force),
                                   now.replace(hour=23, minute=59)).strftime("%H:%M")
        cfg["window"]["days"] = DAYS
    elif args.wait:   # started a little early by a scheduler: wait for today's start
        start, _ = r.bounds(r.clock())
        while (now := r.clock()) < start:
            r.sleep(min(60.0, (start - now).total_seconds()))
    r.run_window()


def cmd_daemon(cfg, args):
    hue = DryHue() if args.dry_run else Hue(cfg["bridge_ip"], cfg["app_key"], cfg["bridge_ca_file"])
    Runner(cfg, hue).daemon()


def _bench(cfg, args):
    hue = DryHue() if getattr(args, "dry_run", False) else \
        Hue(cfg["bridge_ip"], cfg["app_key"], cfg["bridge_ca_file"])
    if getattr(args, "room", None):
        tgt = hue.resolve_room_lights(args.room)
    elif getattr(args, "light", None):
        tgt = hue.resolve_lights(args.light)
    else:
        tgt = hue.resolve_target(cfg["target"])
    if isinstance(tgt, list) and len(tgt) > 1:
        print(f"driving {len(tgt)} lights - lightning/flicker steps fan out per light, "
              "so they lag a little on the bridge")
    return hue, tgt, hue.snapshot(tgt), Runner(cfg, hue)


def _cycles(cfg, r, tgt, kind, base, seconds):
    stop = time.monotonic() + seconds
    while time.monotonic() < stop:
        r.play(tgt, cfg["effects"][kind], base)


def cmd_test_legend(cfg, args):
    hue, tgt, prior, r = _bench(cfg, args)
    try:
        for b in cfg["temp_bands"]:
            print(f"steady  {b['color']}  {b.get('label', '')}")
            hue.set(tgt, hex_to_xy(b["color"]), cfg["brightness"], ms=300)
            time.sleep(args.hold)
        demo_base = (hex_to_xy(band_for(40, cfg["temp_bands"])["color"]), cfg["brightness"])
        for kind in cfg["effects"]:
            print(f"effect  {kind}  (over the 32-44 color)")
            _cycles(cfg, r, tgt, kind, demo_base, args.hold * 3)
    finally:
        hue.restore(tgt, prior)


def cmd_demo(cfg, args):
    hue, tgt, prior, r = _bench(cfg, args)
    band = band_for(args.temp, cfg["temp_bands"])
    base = (hex_to_xy(band["color"]), cfg["brightness"])
    print(f"{args.effect} over {band['color']} [{band.get('label', '')}] for {args.seconds:.0f} s  (Ctrl-C stops)")
    try:
        hue.set(tgt, *base, ms=400)
        time.sleep(1)
        if args.effect == "none":
            time.sleep(args.seconds)
        else:
            _cycles(cfg, r, tgt, args.effect, base, args.seconds)
    finally:
        hue.restore(tgt, prior)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("-c", "--config", type=Path, default=DEFAULT_CONFIG_PATH)
    ap.add_argument("-v", "--verbose", action="store_true")
    ap.add_argument("--log", type=Path, help="append log to this file (needed under pythonw/pyw)")
    ap.add_argument("--zip", metavar="ZIP", help="forecast for this zip code instead of the config's location")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("discover")
    sp = sub.add_parser("pair"); sp.add_argument("--ip")
    sub.add_parser("lights")
    sub.add_parser("preview")
    sp = sub.add_parser("run")
    sp.add_argument("--dry-run", action="store_true", help="log commands, don't touch the bridge")
    sp.add_argument("--force", type=int, metavar="MIN", help="ignore the clock and run MIN minutes now")
    sp.add_argument("--wait", action="store_true", help="if started before the window, wait for it")
    sp = sub.add_parser("daemon"); sp.add_argument("--dry-run", action="store_true")
    def where(sp):
        g = sp.add_mutually_exclusive_group()
        g.add_argument("--light", action="append", metavar="NAME",
                       help="light to use instead of the configured target (repeatable)")
        g.add_argument("--room", metavar="NAME", help="every light in this room or zone")
    sp = sub.add_parser("test-legend"); sp.add_argument("--hold", type=float, default=3.0)
    sp.add_argument("--dry-run", action="store_true"); where(sp)
    sp = sub.add_parser("demo", help="play one effect over a temperature color")
    sp.add_argument("effect", choices=["thunder", "freezing", "snow", "rain", "cloudy", "sunny", "none"])
    sp.add_argument("--temp", type=float, default=40, help="temperature for the base color")
    sp.add_argument("--seconds", type=float, default=20)
    sp.add_argument("--dry-run", action="store_true"); where(sp)
    sp = sub.add_parser("set-zip", help="look up a zip code and save it as the forecast location")
    sp.add_argument("zip_code", metavar="ZIP")
    args = ap.parse_args(argv)

    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        filename=args.log,
                        format="%(asctime)s %(levelname)s %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))   # so `finally` restores the light
    if args.cmd == "set-zip":   # before load_config, so it works when no location is set yet
        loc = save_location_zip(args.config, args.zip_code)
        print(f"Forecast location: {loc['name']} ({loc['zip']}), "
              f"time zone {loc.get('timezone') or 'unknown'}. Saved to {args.config}")
        return
    cfg = load_config(args.config, zip_code=args.zip)
    {"discover": cmd_discover, "pair": cmd_pair, "lights": cmd_lights, "preview": cmd_preview,
     "run": cmd_run, "daemon": cmd_daemon, "test-legend": cmd_test_legend,
     "demo": cmd_demo}[args.cmd](cfg, args)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
