#!/usr/bin/env python3
"""hue_control - HTTP control API + dashboard page for hue_weather on the Pi (stdlib only).

Serves the dashboard hue-weather.html (read from disk on every request, so it can be updated
without a restart) and a small JSON API. Behind nginx (setup_nginx.sh) it listens on
127.0.0.1:8088 only and is reached as http://pi-cerro.home.arpa/hue-weather/ ; without nginx it
listens on 0.0.0.0:8088 (env HUE_CONTROL_HOST / HUE_CONTROL_PORT).

Pages
  GET  /hue-weather.html   the dashboard ( "/" redirects here; nginx maps /hue-weather/ to it )

API: every /api/* call needs the token from control.token, as header X-Token or ?token=.
  GET  /api/ping                      liveness, hostname, uptime (no side effects)
  GET  /api/status                    lamp line, daemon state, window, current job, other_runs,
                                      live (run|window|demo|null), live_recipe, demo_recipe
  GET  /api/preview                   today's forecast: high/low/clouds/precip, hourly rows,
                                      and recipe = exactly what the lamp plays for it
  GET  /api/log?n=40                  tail of the hue-weather service journal
  GET  /api/config                    config.json (app_key redacted)
  POST /api/run     {"until":"19:00"} or {"minutes":N}, "dry_run":false   forecast loop from now
  POST /api/demo    {"effect":"thunder","temp":40,"seconds":20,"light":[..]|"room":".."}
  POST /api/stop                      stop every run/demo, incl. ones started over ssh (lamp restored)
  POST /api/config  {"set":{...}}     merge keys into config.json, then restart the daemon
  POST /api/location {"zip":"90210"}  look the zip up, save it as the location, restart the daemon
  POST /api/service {"action":"start|stop|restart"}         the hue-weather daemon
  POST /api/deploy  {"file":"hue_weather.py|hue_control.py","content":"..."}

Runs started outside this API (e.g. `run --force` over ssh) are found by scanning /proc, shown
in /api/status, block new runs (so two loops never fight over the lamp) and are stopped by /api/stop.

A "recipe" is the effect exactly as Runner.play() sends it to the bulb (steps of
[color | "off" | "base", brightness %, hold_ms, fade_ms], jitter, return_ms, hold_s, and the base
color/brightness after same-color dimming). The dashboard's lamp model replays it. live_recipe is
parsed from the running loop's own last decision line, so the model matches the bulb, not a newer
forecast the loop hasn't fetched yet.
"""
from __future__ import annotations

import collections
import json
import re
import os
import py_compile
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timedelta
from datetime import time as dtime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

HERE = Path(__file__).resolve().parent
APP = HERE / "hue_weather.py"
CFG = HERE / "config.json"
TOKEN = (HERE / "control.token").read_text().strip()
PORT = int(os.environ.get("HUE_CONTROL_PORT", "8088"))
# 0.0.0.0 = reachable on the LAN directly. setup_nginx.sh sets 127.0.0.1 so only nginx
# (http://pi-cerro.home.arpa/hue-weather/) can reach it.
HOST = os.environ.get("HUE_CONTROL_HOST", "0.0.0.0")
DEPLOYABLE = {"hue_weather.py": "hue-weather", "hue_control.py": "hue-control"}
STARTED = time.time()

sys.path.insert(0, str(HERE))
import hue_weather as hw  # noqa: E402


def sh(*argv, timeout=20) -> tuple[int, str]:
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
        return p.returncode, (p.stdout + p.stderr).strip()
    except Exception as e:  # missing binary, timeout ...
        return 1, str(e)


def service(action: str, unit: str = "hue-weather") -> tuple[int, str]:
    # sudoers (installed by setup_control.sh) allows exactly these without a password
    return sh("sudo", "-n", "/usr/bin/systemctl", action, unit)


class Job:
    """One run or demo at a time, as a child process whose output we keep."""

    def __init__(self, kind: str, args: list[str]):
        self.kind, self.args = kind, args
        self.started = datetime.now().isoformat(timespec="seconds")
        self.log: collections.deque[str] = collections.deque(maxlen=300)
        self.proc = subprocess.Popen([sys.executable, str(APP), *args], cwd=HERE,
                                     stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                     text=True, bufsize=1,
                                     env={**os.environ, "PYTHONUNBUFFERED": "1"})
        threading.Thread(target=self._pump, daemon=True).start()

    def _pump(self):
        for line in self.proc.stdout:
            self.log.append(line.rstrip())

    def running(self) -> bool:
        return self.proc.poll() is None

    def info(self) -> dict:
        end = run_end(self.args, datetime.fromisoformat(self.started).astimezone())
        return {"kind": self.kind, "args": self.args, "started": self.started,
                "until": end.strftime("%H:%M") if end else None,
                "running": self.running(), "exit_code": self.proc.poll(),
                "log_tail": list(self.log)[-25:]}

    def stop(self):
        if self.running():
            self.proc.send_signal(signal.SIGTERM)   # hue_weather restores the lamp on SIGTERM
            try:
                self.proc.wait(15)
            except subprocess.TimeoutExpired:
                self.proc.kill()


JOB: Job | None = None
LOCK = threading.Lock()
LAMP_CMDS = ("run", "demo", "test-legend")   # hue_weather commands that drive the lamp (not daemon)


def _boot_time() -> float:
    for line in Path("/proc/stat").read_text().splitlines():
        if line.startswith("btime "):
            return float(line.split()[1])
    raise RuntimeError("no btime in /proc/stat")


def run_end(args: list[str], started: datetime) -> datetime | None:
    """When a `run --force N` / `demo --seconds S` started at `started` will finish."""
    try:
        if "--force" in args:
            end = started + timedelta(minutes=int(args[args.index("--force") + 1]))
            return min(end, started.replace(hour=23, minute=59, second=0, microsecond=0))
        if "--seconds" in args:
            return started + timedelta(seconds=float(args[args.index("--seconds") + 1]))
    except (ValueError, IndexError):
        pass
    return None


def other_runs() -> list[dict]:
    """hue_weather lamp runs not started by this API (e.g. over ssh), found via /proc."""
    proc = Path("/proc")
    if not proc.is_dir():
        return []
    mine = {os.getpid()} | ({JOB.proc.pid} if JOB and JOB.running() else set())
    try:
        btime, tick = _boot_time(), os.sysconf("SC_CLK_TCK")
    except (OSError, RuntimeError, ValueError):
        btime = tick = None
    found = []
    for d in proc.iterdir():
        if not d.name.isdigit() or int(d.name) in mine:
            continue
        try:
            argv = (d / "cmdline").read_bytes().decode(errors="replace").split("\0")
        except OSError:
            continue
        if not any(a for a in argv):   # zombies have an empty cmdline
            continue
        argv = [a for a in argv if a]
        app = next((i for i, a in enumerate(argv) if a.endswith("hue_weather.py")), None)
        if app is None:
            continue
        # skip global options (-c FILE, -v, --log FILE, --zip ZIP) to find the command
        rest, cmd, i = argv[app + 1:], None, 0
        while i < len(rest):
            if rest[i] in ("-c", "--config", "--log", "--zip"):
                i += 2
            elif rest[i].startswith("-"):
                i += 1
            else:
                cmd = rest[i]
                break
        if cmd not in LAMP_CMDS:
            continue
        info = {"pid": int(d.name), "args": rest[i:]}
        log_file = _arg(rest[:i], "--log")
        if log_file:
            info["log"] = log_file
        if btime and tick:
            try:
                start_ticks = int((d / "stat").read_text().rsplit(")", 1)[1].split()[19])
                started = datetime.fromtimestamp(btime + start_ticks / tick).astimezone()
                info["started"] = started.isoformat(timespec="seconds")
                end = run_end(info["args"], started)
                if end:
                    info["until"] = end.strftime("%H:%M")
            except (OSError, ValueError, IndexError):
                pass
        found.append(info)
    return found


def t12(hhmm: str) -> str:
    """'18:59' -> '6:59 pm'."""
    h, m = (int(x) for x in hhmm.split(":")[:2])
    return f"{(h % 12) or 12}:{m:02d} {'am' if h < 12 else 'pm'}"


def lamp_summary(job: dict | None, others: list[dict], state: dict) -> str:
    """One plain-English line for the page: what is driving the lamp right now."""
    if job and job.get("running"):
        what = "a demo" if job["kind"] == "demo" else "today's forecast"
        until = f" until {t12(job['until'])}" if job.get("until") else ""
        return f"Showing {what}{until} (started from this page). Press Stop to end it now."
    if others:
        o = others[0]
        what = "a demo" if o["args"][:1] in (["demo"], ["test-legend"]) else "today's forecast"
        until = f" until {t12(o['until'])}" if o.get("until") else ""
        return f"Showing {what}{until} (started from the PC). Press Stop to end it now."
    start, end = state["window"].split()[0].split("-")
    if state.get("daemon") != "active":
        return "Off. The morning service is stopped, so the lamp won't run tomorrow."
    if state.get("in_window"):
        return f"Showing the morning forecast until {t12(end)} (the daily run)."
    return f"Idle. The morning forecast runs every day from {t12(start)} to {t12(end)}."


DECISION = re.compile(r"high (-?[\d.]+)\S* .*-> temp (#[0-9a-fA-F]{6}) \[[^\]]*\], effect (\w+)")


def _tail(path: Path, nbytes: int = 8192) -> list[str]:
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - nbytes))
            return f.read().decode(errors="replace").splitlines()
    except OSError:
        return []


def live_decision(job: dict | None, others: list[dict], live: str | None) -> dict | None:
    """The real lamp's latest forecast decision, read from the running loop's own log.

    hue_weather logs one line per refresh (every 30 min), e.g.
      '... high 46°F / low 42°F ... -> temp #00ff30 [cool (45-59)], effect cloudy'
    so the page can show exactly what the bulb is doing, not a fresher forecast it hasn't fetched yet.
    """
    if live == "run" and job and job.get("running") and job.get("kind") == "run":
        lines = JOB.log if JOB else []
    elif live == "run" and others:
        lines = _tail(Path(others[0]["log"])) if others[0].get("log") else []
    elif live == "window":
        _, out = sh("journalctl", "-u", "hue-weather", "-n", "60", "--no-pager", "-o", "cat")
        lines = out.splitlines()
    else:
        return None
    for line in reversed(list(lines)):
        m = DECISION.search(line)
        if m:
            return {"high": float(m.group(1)), "color": m.group(2).lower(), "kind": m.group(3)}
    return None


def lamp_recipe(cfg: dict, kind: str | None, temp: float, band: dict | None = None) -> dict:
    """Exactly what Runner.play() sends the bulb for this effect over this temperature.

    The page replays it: each step is [color | "off" | "base", brightness %, hold_ms, fade_ms?],
    hold is jittered by +/- jitter, then the base color comes back over return_ms and holds hold_s.
    The base brightness already includes the same-color dimming (Runner.effect_base).
    """
    band = band or hw.band_for(temp, cfg["temp_bands"])
    base = (hw.hex_to_xy(band["color"]), cfg["brightness"])
    eff = cfg["effects"].get(kind) if kind else None
    if eff:
        base = hw.Runner(cfg, None).effect_base(eff, base)
    return {"kind": kind, "temp": temp, "band": band,
            "base": {"color": band["color"], "brightness": base[1]},
            "brightness": cfg["brightness"],   # normal base brightness, before same-color dimming
            "steps": eff["steps"] if eff else [],
            "jitter": eff.get("jitter", 0.0) if eff else 0.0,
            "return_ms": eff.get("return_ms", 150) if eff else 0,
            "hold_s": eff.get("hold_s", cfg["cycle_hold_s"]) if eff else 0}


def hourly_rows(fc: dict, cfg: dict, now: datetime, window: tuple[int, int]) -> list[dict]:
    h = fc["hourly"]
    field = "apparent_temperature" if cfg["temp_field"] == "feels_like" else "temperature_2m"
    rows = []
    for i, t in enumerate(h["time"]):
        dt = datetime.fromisoformat(t)
        if dt.date() == now.date() and window[0] <= dt.hour < window[1]:
            code = h["weather_code"][i]
            rows.append({"hour": dt.hour, "temp": h[field][i],
                         "pop": h["precipitation_probability"][i] or 0,
                         "cloud": (h.get("cloud_cover") or [None] * len(h["time"]))[i],
                         "code": code, "desc": hw.WMO.get(code, f"code {code}")})
    return rows


def _arg(args: list[str], flag: str, default=None):
    try:
        return args[args.index(flag) + 1]
    except (ValueError, IndexError):
        return default


def active_demo(job: dict | None, others: list[dict]) -> tuple[str, float] | None:
    """(effect, temp) of a demo that is playing right now, from this page or over ssh."""
    runs = ([job["args"]] if job and job.get("running") else []) + [o["args"] for o in others]
    for a in runs:
        if a[:1] == ["demo"] and len(a) > 1:
            try:
                return a[1], float(_arg(a, "--temp", 40))
            except ValueError:
                return a[1], 40.0
    return None


def live_mode(job: dict | None, others: list[dict], st: dict) -> str | None:
    """What is driving the real lamp: 'demo', 'run' (forecast), 'window' (daily run) or None."""
    if active_demo(job, others):
        return "demo"
    if (job and job.get("running")) or others:
        return "run"
    if st.get("in_window") and st.get("daemon") == "active":
        return "window"
    return None


def stop_others(timeout: float = 15.0) -> list[int]:
    """SIGTERM runs started outside the API (hue_weather restores the lamp) and wait for them."""
    pids = [o["pid"] for o in other_runs()]
    for pid in pids:
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
    def alive(pid: int) -> bool:   # an exited-but-unreaped (zombie) process counts as gone
        try:
            return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] != "Z"
        except (OSError, IndexError):
            return False
    deadline = time.time() + timeout
    while time.time() < deadline and any(alive(p) for p in pids):
        time.sleep(0.3)
    return pids


def minutes_until(hhmm: str, cfg: dict) -> int:
    """Minutes from now until HH:MM today, in the configured location's time zone."""
    tz = hw.tz_of(cfg)
    now = datetime.now(tz)
    target = datetime.combine(now.date(), dtime.fromisoformat(hhmm), tz)
    if target <= now:
        raise ValueError(f"{t12(hhmm)} has already passed today (it's {t12(now.strftime('%H:%M'))}). "
                         "Pick a later time.")
    return max(1, -int(-(target - now).total_seconds() // 60))   # round up: "until 19:00" ends at 19:00


def daemon_state() -> dict:
    cfg = hw.load_config(CFG)
    r = hw.Runner(cfg, None)
    now = r.clock()
    _, active = sh("systemctl", "is-active", "hue-weather")
    return {"daemon": active, "in_window": r.in_window(now),
            "window": f"{cfg['window']['start']}-{cfg['window']['end']} {cfg['location']['timezone']}",
            "now": now.isoformat(timespec="seconds")}


def start_job(kind: str, args: list[str]) -> tuple[int, dict]:
    global JOB
    with LOCK:
        if JOB and JOB.running():
            info = JOB.info()
            return 409, {"error": "something started from this page is already running"
                                  + (f" until {t12(info['until'])}" if info.get("until") else "")
                                  + ". Press Stop first, then try again.", "job": info}
        others = other_runs()
        if others and "--dry-run" not in args:
            o = others[0]
            return 409, {"error": "the lamp is already showing the forecast"
                                  + (f" until {t12(o['until'])}" if o.get("until") else "")
                                  + " (started from the PC). Press Stop first, then try again.",
                         "other_runs": others}
        st = daemon_state()
        if st["in_window"] and st["daemon"] == "active" and "--dry-run" not in args:
            end = st["window"].split()[0].split("-")[1]
            return 409, {"error": f"the morning forecast is driving the lamp right now. "
                                  f"Try again after {t12(end)}.", **st}
        JOB = Job(kind, args)
    time.sleep(2.5)   # let it resolve the light and log its first line
    return 200, {"started": JOB.info()}


def redacted_config() -> dict:
    raw = json.loads(CFG.read_text())
    if raw.get("app_key"):
        raw["app_key"] = "<redacted>"
    return raw


class Handler(BaseHTTPRequestHandler):
    server_version = "hue_control/1"

    def log_message(self, fmt, *a):
        sys.stderr.write("%s %s\n" % (self.address_string(), fmt % a))

    def _send(self, code: int, body, ctype="application/json"):
        data = body.encode() if isinstance(body, str) else json.dumps(body, indent=2, default=str).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _authed(self, q) -> bool:
        tok = (self.headers.get("X-Token") or (q.get("token") or [""])[0]).strip()
        if secrets.compare_digest(tok, TOKEN):
            return True
        self._send(401, {"error": "missing or wrong token"})
        return False

    def _body(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        if not n:
            return {}
        return json.loads(self.rfile.read(n) or b"{}")

    def do_GET(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        if u.path in ("/hue-weather.html", "/hue-weather"):
            try:   # read per request, so editing the page needs no restart
                page = PAGE_FILE.read_text(encoding="utf-8")
            except OSError:
                page = MISSING_PAGE
            return self._send(200, page, "text/html; charset=utf-8")
        if u.path in ("/", "/index.html"):
            # relative, so it still lands right if a front web server mounts us under /hue-weather/
            self.send_response(302)
            self.send_header("Location", "hue-weather.html")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return None
        if not u.path.startswith("/api/") or not self._authed(q):
            return None if u.path.startswith("/api/") else self._send(404, {"error": "not found"})
        try:
            if u.path == "/api/ping":
                return self._send(200, {"pong": True, "host": socket.gethostname(),
                                        "api_uptime_s": int(time.time() - STARTED),
                                        "time": datetime.now().astimezone().isoformat(timespec="seconds")})
            if u.path == "/api/status":
                st, job, others = daemon_state(), (JOB.info() if JOB else None), other_runs()
                body = {"lamp": lamp_summary(job, others, st), **st, "job": job, "other_runs": others,
                        "live": live_mode(job, others, st)}
                demo = active_demo(job, others)
                if demo:   # so the page's lamp model mirrors the demo the real lamp is playing
                    body["demo_recipe"] = lamp_recipe(hw.load_config(CFG), *demo)
                dec = live_decision(job, others, body["live"])
                if dec:    # what the running loop last told the bulb (refreshes every 30 min)
                    cfg = hw.load_config(CFG)
                    band = next((b for b in cfg["temp_bands"] if b["color"].lower() == dec["color"]),
                                None) or hw.band_for(dec["high"], cfg["temp_bands"])
                    body["live_recipe"] = lamp_recipe(cfg, dec["kind"], dec["high"], band)
                return self._send(200, body)
            if u.path == "/api/preview":
                cfg = hw.load_config(CFG)
                now = datetime.now(hw.tz_of(cfg))
                fc = hw.fetch_forecast(cfg)
                o = hw.summarize(fc, cfg, now)
                return self._send(200, {"place": cfg["location"]["name"],
                                        "zip": cfg["location"].get("zip"),
                                        "summary": o.describe(cfg), "temp_color": o.band,
                                        "effect": o.kind, "high": o.high, "low": o.low, "temp": o.temp,
                                        "temp_basis": cfg["temp_basis"],
                                        "precip_max_pct": o.pop_max, "cloud_mean_pct": o.cloud_mean,
                                        "precip_threshold_pct": cfg["precip"]["threshold_pct"],
                                        "window_hours": list(o.window),
                                        "hours": hourly_rows(fc, cfg, now, o.window),
                                        "updated": now.isoformat(timespec="minutes"),
                                        "recipe": lamp_recipe(cfg, o.kind, o.temp)})
            if u.path == "/api/log":
                n = max(1, min(500, int((q.get("n") or ["40"])[0])))
                code, out = sh("journalctl", "-u", "hue-weather", "-n", str(n), "--no-pager", "-o", "short-iso")
                return self._send(200 if code == 0 else 500, {"lines": out.splitlines()})
            if u.path == "/api/config":
                return self._send(200, redacted_config())
            return self._send(404, {"error": "unknown endpoint"})
        except SystemExit as e:   # hue_weather's readable errors, e.g. "no location set: ..."
            return self._send(500, {"error": str(e), "need_zip": "no location set" in str(e)})
        except Exception as e:
            return self._send(500, {"error": f"{type(e).__name__}: {e}"})

    def do_POST(self):
        global JOB
        u = urlparse(self.path)
        q = parse_qs(u.query)
        if not self._authed(q):
            return
        try:
            b = self._body()
            if u.path == "/api/run":
                if b.get("until"):
                    try:
                        minutes = minutes_until(str(b["until"]), hw.load_config(CFG))
                    except ValueError as e:
                        return self._send(400, {"error": str(e)})
                else:
                    minutes = int(b.get("minutes", 60))
                if not 1 <= minutes <= 1439:
                    return self._send(400, {"error": "minutes must be 1-1439"})
                args = ["run", "--force", str(minutes)] + (["--dry-run"] if b.get("dry_run") else [])
                return self._send(*start_job("run", args))
            if u.path == "/api/demo":
                effect = b.get("effect", "")
                if effect not in ("thunder", "freezing", "snow", "rain", "cloudy", "sunny", "none"):
                    return self._send(400, {"error": "effect must be thunder|freezing|snow|rain|cloudy|sunny|none"})
                args = ["demo", effect, "--temp", str(float(b.get("temp", 40))),
                        "--seconds", str(max(1.0, min(600.0, float(b.get("seconds", 20)))))]
                if b.get("room"):
                    args += ["--room", str(b["room"])]
                for name in b.get("light") or []:
                    args += ["--light", str(name)]
                if b.get("dry_run"):
                    args.append("--dry-run")
                return self._send(*start_job("demo", args))
            if u.path == "/api/stop":
                with LOCK:
                    had_job = bool(JOB and JOB.running())
                    if had_job:
                        JOB.stop()
                    killed = stop_others()
                    if not had_job and not killed:
                        return self._send(200, {"stopped": False, "note": "nothing was running"})
                    return self._send(200, {"stopped": True, "lamp": "restored",
                                            "job": JOB.info() if had_job else None,
                                            "stopped_other_pids": killed})
            if u.path == "/api/service":
                action = b.get("action")
                if action not in ("start", "stop", "restart"):
                    return self._send(400, {"error": "action must be start|stop|restart"})
                code, out = service(action)
                return self._send(200 if code == 0 else 500, {"ok": code == 0, "output": out, **daemon_state()})
            if u.path == "/api/config":
                changes = b.get("set") or {}
                if "app_key" in changes or "bridge_ip" in changes:
                    return self._send(400, {"error": "bridge_ip/app_key can't be changed over the API"})
                raw = json.loads(CFG.read_text())
                merged = hw.deep_merge(raw, changes)
                hw.deep_merge(hw.DEFAULTS, merged)          # must still merge cleanly
                shutil.copy2(CFG, CFG.with_suffix(".json.bak"))
                CFG.write_text(json.dumps(merged, indent=2) + "\n")
                code, out = service("restart")
                return self._send(200, {"saved": True, "daemon_restart_ok": code == 0,
                                        "output": out, "config": redacted_config()})
            if u.path == "/api/location":
                try:
                    loc = hw.save_location_zip(CFG, b.get("zip", ""))
                except SystemExit as e:   # unknown zip, bad format, or the lookup failed
                    return self._send(400, {"error": str(e)})
                code, out = service("restart")   # the daemon reads the location at start
                return self._send(200, {"saved": True,
                                        "location": {k: loc.get(k) for k in ("zip", "name", "timezone")},
                                        "daemon_restart_ok": code == 0, "output": out})
            if u.path == "/api/deploy":
                name, content = b.get("file"), b.get("content", "")
                if name not in DEPLOYABLE or not content:
                    return self._send(400, {"error": f"file must be one of {sorted(DEPLOYABLE)}, content required"})
                with tempfile.NamedTemporaryFile("w", suffix=".py", dir=HERE, delete=False) as f:
                    f.write(content)
                    tmp = Path(f.name)
                try:
                    py_compile.compile(str(tmp), doraise=True)
                except py_compile.PyCompileError as e:
                    tmp.unlink()
                    return self._send(400, {"error": "syntax error, not deployed", "detail": str(e)})
                target = HERE / name
                shutil.copy2(target, target.with_suffix(".py.bak"))
                tmp.replace(target)
                unit = DEPLOYABLE[name]
                if unit == "hue-control":   # restart ourselves after the reply goes out
                    threading.Timer(1.0, lambda: service("restart", "hue-control")).start()
                    return self._send(200, {"deployed": name, "restarting": unit})
                code, out = service("restart", unit)
                return self._send(200, {"deployed": name, "restart_ok": code == 0, "output": out})
            return self._send(404, {"error": "unknown endpoint"})
        except SystemExit as e:
            return self._send(500, {"error": str(e), "need_zip": "no location set" in str(e)})
        except Exception as e:
            return self._send(500, {"error": f"{type(e).__name__}: {e}"})


PAGE_FILE = HERE / "hue-weather.html"
MISSING_PAGE = ("<!doctype html><meta charset=utf-8><title>Entry Lamp</title>"
                "<p>hue-weather.html is missing from /opt/hue-weather. Copy it there from the dev folder.</p>")


def main():
    srv = ThreadingHTTPServer((HOST, PORT), Handler)
    signal.signal(signal.SIGTERM, lambda *_: (JOB and JOB.stop(), sys.exit(0)))
    print(f"hue_control listening on {HOST}:{PORT}", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
