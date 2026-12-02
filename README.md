# hue-weather (Hue Weather Lamping)

Turns the **Entry desk lamp** (Entryway room) into a glanceable weather report from **06:30 to 12:00** local time.
It's driven by the live Open-Meteo forecast for a **zip code** you choose (the example config uses `90210`; set yours on the dashboard or with `set-zip`), covering 07:00–19:00. Hours that have already passed drop out at each refresh.
It's a stdlib-only Python app that talks to your Hue bridge over the local CLIP v2 API. The bridge's IP and app key are in `config.json`.
It runs on the Raspberry Pi Zero W **`pi-cerro.home.arpa`**, so the PC doesn't need to be on. A dashboard, **Hue Weather Lamping**, at **http://pi-cerro.home.arpa/hue-weather/** lets you watch and control it from any device on your Wi-Fi.

**Contents:** [Files](#files-in-this-folder) · [Location](#setting-the-location) · [Reading the lamp](#reading-the-lamp) · [Dashboard](#the-dashboard) · [How the dashboard is built](#how-the-dashboard-is-built) · [Pi Zero W web server](#the-pi-zero-w-web-server) · [Commands](#commands) · [Updating the Pi](#updating-the-pi) · [Every morning](#every-morning) · [Tuning](#tuning-configjson) · [Tests](#tests)

## Files in this folder

| File | What it is | Where it lives on the Pi |
|---|---|---|
| `hue_weather.py` | The lamp app: forecast, colors, effects, `daemon` / `run` / `demo` / `preview` commands | `/opt/hue-weather/` |
| `config.json` | Bridge IP, app key, zip code, overrides. **Contains the app key: never share or commit it** | `/opt/hue-weather/` |
| `hue_control.py` | Small HTTP server: the dashboard page plus a JSON control API | `/opt/hue-weather/` |
| `hue-weather.html` | The dashboard page (one self-contained file) | `/opt/hue-weather/` |
| `pi-site/index.html` | The Pi's home page (`http://pi-cerro.home.arpa/`) | `/var/www/pi-cerro/index.html` |
| `setup_pi.sh` | Install step 1: the lamp app and its daily service | run from `~/hue-weather/` |
| `setup_control.sh` | Install step 2: the control API, dashboard and sudo rule. **Contains the control token: never share or commit it** | run from `~/hue-weather/` |
| `setup_nginx.sh` | Install step 3: nginx front web server and home page | run from `~/hue-weather/` |
| `config.example.json` | A `config.json` to start from, with no app key. `setup_pi.sh` copies it when there's no `config.json` yet | — |
| `test_hue_weather.py` | Offline unit tests | (not needed on the Pi) |
| `CLAUDE.md` | Notes for Claude Code | — |

The Pi keeps an install copy of everything in `~/hue-weather/` (the setup scripts read from there) and the live copy in `/opt/hue-weather/`. As of 2026-11-28, the PC, `~/hue-weather/` and `/opt/hue-weather/` are identical.

## Setting the location

Pick whichever is handiest:

- **Dashboard:** type the zip in the **Location** card and press **Save**.
- **Install:** `setup_pi.sh` asks for it (press Enter to keep the current one).
- **Command line:** `python3 hue_weather.py set-zip 90210`
- **By hand:** put `"location": {"zip": "90210"}` in `config.json`, then restart the service.

The dashboard and `set-zip` look the zip up before saving, so a typo is refused and the old location stays. Either one replaces the whole `location` block with just the new zip, so the old place's coordinates and time zone don't linger. The previous config is kept as `config.json.bak`. The dashboard then restarts the morning service so it uses the new place.

The app looks up the place, its coordinates and its time zone once (zippopotam.us and Open-Meteo, both free with no key), then caches the result in `location_cache.json`. Later starts don't need the lookup. The daily window and the forecast both follow that place's time zone.

- In `config.json`, quote the zip (`"02108"`) so a leading zero is kept.
- For another country, add `"country": "ca"` (or another country code) to `location` in `config.json`. The dashboard and `set-zip` keep it.
- To try a different place without changing the config, put `--zip` before the command: `python3 hue_weather.py --zip 10001 preview`.
- You can still give `name`, `latitude`, `longitude` and `timezone` directly instead of a zip.

## Reading the lamp

**Steady color = today's high**

| Color | °F |
|---|---|
| Magenta | single digits and below (< 10) |
| Purple | 10–19 |
| Blue | 20–31 |
| Cyan | 32–44 |
| Green | 45–59 |
| Yellow | 60–74 |
| Orange | 75–84 |
| Red | 85+ |

**Effect = the sky.** Something is always moving, and it repeats until the run ends.

| Effect | Meaning |
|---|---|
| Lightning: hard white strikes on black, randomized each pass, then 2.5 s on the temp color | Thunderstorm |
| Fast white/blue flicker (~0.7 s), then 2.5 s on the temp color | Freezing rain / ice |
| Pulses white ↔ temp color (3.1 s cycle) | Snow |
| Pulses blue ↔ temp color | Rain / showers / drizzle |
| Pulses dim gray ↔ temp color | Cloudy (mean cloud cover > 40 %, no precip) |
| Pulses yellow ↔ temp color | Sunny (mean cloud cover ≤ 40 %, no precip) |

Precipitation counts when any remaining hour is ≥ 40 %. The worst type wins: storm > ice > snow > rain > cloudy > sunny.
When the pulse color matches the temperature color (sun on a 60–74 yellow day, rain on a 20–31 blue day), the temperature color drops to 20 % brightness, so the pulse reads as bright/dim of the same color.
**Dim amber** means the forecast couldn't be fetched; it retries every 5 minutes.
When the window ends, the lamp returns to how it was before. If someone switches it off by hand, the app leaves it off until the next day.

## The dashboard

Open **http://pi-cerro.home.arpa/hue-weather/** in Safari or any browser on your home Wi-Fi. It's also a tile on the Pi's home page, **http://pi-cerro.home.arpa/**. On an iPad or iPhone, use Share, then "Add to Home Screen" for a one-tap icon.

**Sign in once per device.** The first time, the page asks for the control token. To see it, run this from the PC:
```powershell
ssh tcolarusso@pi-cerro.home.arpa "cat /opt/hue-weather/control.token"
```
The browser remembers it for that address. Don't share the token.

**Status (left column)**
- **Lamp model:** an animated bulb that replays exactly what the real lamp does. The **Live** badge means the real lamp is doing what the model shows. During a run, the model copies the lamp's own last 30-minute decision, and it mirrors demos too. **Preview** means the lamp is idle, and the model shows what it would do today. If the page's forecast is newer than the lamp's, a note says what will change at the lamp's next refresh.
- **Status line:** what's driving the lamp right now, refreshed every 15 s: a run from the page, a run started over `ssh` (with its end time), the morning run, a demo, or nothing.
- **Today's forecast:** high, low, rain/snow chance and clouds, plus an hourly strip. Hours at or above the 40 % threshold are outlined.
- **Schedule:** the daily window, whether the morning service is on, and what's happening now.

**Controls (right column)**
- **Show the forecast until [time] → Run:** live weather for your zip, refreshed every 30 minutes, then the lamp is restored at that time. **Until midnight** is a shortcut.
- **Stop:** ends any run or demo, including ones started over `ssh`, and restores the lamp.
- **Try an effect:** plays one effect over the color for a chosen temperature for 20 s.
- **Refresh forecast now.** The page also refreshes the forecast every 10 minutes on its own.
- **Location:** the zip code the forecast is for. **Save** looks it up, saves it and restarts the morning service. If no location is set, the card is outlined in red and the page asks for a zip.
- **Technical details:** the raw API reply.

The page won't start a second run while another is active, wherever that one was started; press **Stop** first. During 06:30–12:00 the morning service drives the lamp, so the page refuses runs then.

## How the dashboard is built

**One file, no frameworks.** `hue-weather.html` is plain HTML, CSS and JavaScript, about 20 KB, with no libraries and no build step. Nothing loads from the internet, so it works on the home network alone.

**Served by `hue_control.py`.** The server reads the page from disk on every request, so updating it is just copying the file. No restart is needed:
```powershell
scp hue-weather.html tcolarusso@pi-cerro.home.arpa:/opt/hue-weather/
```
All API calls use **relative** URLs (`api/status`, not `/api/status`), so the same page works directly (`:8088/hue-weather.html`) or behind nginx (`/hue-weather/`).

**Data it uses** (every call sends the token in an `X-Token` header):

| Call | Used for |
|---|---|
| `GET api/status` (every 15 s) | Status line, Live/Preview badge (`live`: `run` / `window` / `demo` / none), schedule, `live_recipe`, `demo_recipe` |
| `GET api/preview` (on load, every 10 min, Refresh button) | Place, high/low, clouds, rain chance, `hours` (hourly strip), `precip_threshold_pct`, `recipe` |
| `POST api/run` `{"until":"19:00"}` or `{"minutes":N}` | Run button / Until midnight |
| `POST api/demo` `{"effect":"rain","temp":40}` | Try an effect |
| `POST api/stop` | Stop |

**How the lamp model stays exact.** The server never describes the effect in words for the model. It sends a **recipe**: the same data `hue_weather.py` uses to drive the bulb, built by `lamp_recipe()` from the same code.
- `steps`: a list of `[color | "off" | "base", brightness %, hold_ms, fade_ms]`.
- `jitter`: lightning randomness (± that fraction on each hold).
- `return_ms` and `hold_s`: the fade back to the temperature color and how long it holds.
- `base`: the temperature color and brightness, after the same-color dimming rule.

The page plays the steps in a loop exactly like `Runner.play()`, using CSS transitions of `fade_ms` for each change.

**Which recipe it plays:**
1. **A demo is playing:** `demo_recipe`.
2. **A run is live:** `live_recipe`. The server reads it from the running loop's own last log line (for example `-> temp #00ff30 [cool (45-59)], effect cloudy`), so the model matches the bulb, not a newer forecast the lamp hasn't fetched yet.
3. **Otherwise:** today's forecast `recipe`, labeled **Preview**.

**Look and layout.**
- **Always dark,** with a near-black background so the glow reads well.
- **Two columns,** Status and Controls, on screens 820 px and wider. They stack on phones.
- **The bulb** is inline SVG with a blurred glow layer behind it. Its brightness maps to fill strength and glow opacity, and "off" shows dark glass.
- **Reduced motion:** the badge blink respects the device's reduced-motion setting. The lamp model always animates, because animation is its job.

## The Pi Zero W web server

```
 iPad / phone / PC  ──http──▶  nginx :80  (pi-cerro.home.arpa)
                                 ├── /               → /var/www/pi-cerro/index.html   (home page)
                                 ├── /<name>/        → /var/www/pi-cerro/<name>/       (static sites)
                                 └── /hue-weather/   → 127.0.0.1:8088  hue-control    (dashboard + API)
                                                                  │ starts/stops runs and demos
                                                                  ▼
                                               hue_weather.py  ──https──▶  Hue bridge ──▶ Entry desk lamp
                                               (hue-weather service: daily 06:30–12:00)
```

**Services**

| Service | What | Listens on |
|---|---|---|
| `nginx` | Front web server for everything on the Pi | `:80` (LAN) |
| `hue-control` | Dashboard page + control API (`hue_control.py`) | `127.0.0.1:8088` only, via the drop-in `/etc/systemd/system/hue-control.service.d/bind.conf` |
| `hue-weather` | The daily lamp loop (`hue_weather.py daemon`) | nothing (it only calls out to the bridge and Open-Meteo) |

**Files on the Pi**

| Path | What |
|---|---|
| `/etc/nginx/sites-available/pi-cerro` (linked in `sites-enabled`) | The nginx site: home page, static sites, `/hue-weather/` proxy. The default site is disabled |
| `/var/www/pi-cerro/` | Web root, **owned by `tcolarusso`**, so you can add and edit pages without a password |
| `/opt/hue-weather/` | Live app: `hue_weather.py`, `hue_control.py`, `hue-weather.html`, `config.json`, `control.token`, `location_cache.json` |
| `~/hue-weather/` | Install copy the setup scripts read from |
| `/etc/sudoers.d/hue-weather` | Lets you start/stop/restart `hue-weather` and restart `hue-control` without a password, and nothing else |

**Building it from scratch** on a fresh Pi (Raspberry Pi OS Lite, user `tcolarusso`, your SSH key installed). Git leaves out three files: `config.json` and its backups (bridge key) and `setup_control.sh` (dashboard token). Keep your own copies of them; there's also one in `~/hue-weather/` on the Pi. Starting from a clone, copy `config.example.json` to `config.json`, then run `hue_weather.py pair --ip hue-bridge.home.arpa` to fill in the key.
1. Copy this folder over: `ssh tcolarusso@pi-cerro.home.arpa 'mkdir -p ~/hue-weather'`, then `scp -r hue_weather.py hue_control.py hue-weather.html config.json setup_*.sh pi-site tcolarusso@pi-cerro.home.arpa:hue-weather/`
2. **Step 1, lamp app:** `ssh -t tcolarusso@pi-cerro.home.arpa 'bash ~/hue-weather/setup_pi.sh'`. This installs `/opt/hue-weather` and the `hue-weather` service.
3. **Step 2, dashboard + API:** `ssh -t tcolarusso@pi-cerro.home.arpa 'bash ~/hue-weather/setup_control.sh'`. This installs the `hue-control` service and the sudo rule. The dashboard is now at `:8088/hue-weather.html`.
4. **Step 3, web server:** `ssh -t tcolarusso@pi-cerro.home.arpa 'bash ~/hue-weather/setup_nginx.sh'`. This installs nginx and the home page, moves the dashboard to `/hue-weather/`, and closes `:8088` to the LAN. It prints its own checks at the end.

Each step asks for your Pi password once (`-t` lets you type it). The scripts are safe to re-run. **Careful:** `setup_pi.sh` copies `config.json` over the live one.

**Adding another site** (for example your grail build):
```powershell
scp -r grail tcolarusso@pi-cerro.home.arpa:/var/www/pi-cerro/
```
It's live at **http://pi-cerro.home.arpa/grail/** right away, with no password and no restart. Its folder needs an `index.html` (nginx serves `index.html` or `index.htm`). To give it a tile, copy an `<a class="app">` block in `pi-site/index.html`, edit it, and push it:
```powershell
scp pi-site/index.html tcolarusso@pi-cerro.home.arpa:/var/www/pi-cerro/index.html
```
Apps that run their own server, like hue-control, also need a `location` block in the nginx site file (needs sudo), followed by `sudo nginx -t && sudo systemctl reload nginx`.

**Troubleshooting**
- **"502 Bad Gateway"** at `/hue-weather/` means `hue-control` is down. Run `ssh tcolarusso@pi-cerro.home.arpa 'systemctl status hue-control'`, then restart it with `ssh tcolarusso@pi-cerro.home.arpa 'sudo systemctl restart hue-control'` (no password).
- **Page won't load:** `pi-cerro.home.arpa` is a Local DNS Record on the UniFi gateway, so the device must use the gateway (192.168.10.1) for DNS. The Pi's fixed IP is `192.168.10.147` as a fallback. The old mDNS name `pi-cerro.local` still works too.
- **Undo nginx:** the steps are at the top of `setup_nginx.sh`. That puts the dashboard back on `:8088`.

## Commands

Run these on the Pi, where the live config is. From WSL or PowerShell, put `ssh tcolarusso@pi-cerro.home.arpa` in front:

```bash
ssh tcolarusso@pi-cerro.home.arpa 'python3 /opt/hue-weather/hue_weather.py preview'                  # today's forecast and what the lamp will do
ssh tcolarusso@pi-cerro.home.arpa 'python3 /opt/hue-weather/hue_weather.py --zip 10001 preview'      # same, for another zip (not saved)
ssh tcolarusso@pi-cerro.home.arpa 'python3 /opt/hue-weather/hue_weather.py set-zip 10001 && sudo systemctl restart hue-weather'  # change the saved zip
ssh tcolarusso@pi-cerro.home.arpa 'python3 /opt/hue-weather/hue_weather.py demo thunder --temp 5 --seconds 20'  # any effect over any temp color
ssh tcolarusso@pi-cerro.home.arpa 'python3 /opt/hue-weather/hue_weather.py test-legend'              # every band, then every effect
ssh tcolarusso@pi-cerro.home.arpa 'python3 /opt/hue-weather/hue_weather.py run --force 2'            # the real loop for 2 min, then restore
```

**Only run `demo`, `test-legend` or `run --force` outside 06:30–12:00, and not while another run is going.** Otherwise two copies fight over the lamp. The dashboard checks this for you; the command line doesn't. `preview` is always safe, because it only reads the forecast.

## Updating the Pi

Run the tests first (see below). Then copy the changed file, from this folder. No password is needed for any of these:

| Changed | Command (PowerShell; from WSL drop `tcolarusso@`) |
|---|---|
| `hue_weather.py` | `scp hue_weather.py tcolarusso@pi-cerro.home.arpa:/opt/hue-weather/; ssh tcolarusso@pi-cerro.home.arpa 'sudo systemctl restart hue-weather'` |
| `hue_control.py` | `scp hue_control.py tcolarusso@pi-cerro.home.arpa:/opt/hue-weather/; ssh tcolarusso@pi-cerro.home.arpa 'sudo systemctl restart hue-control'` |
| `hue-weather.html` | `scp hue-weather.html tcolarusso@pi-cerro.home.arpa:/opt/hue-weather/` (no restart) |
| `pi-site/index.html` | `scp pi-site/index.html tcolarusso@pi-cerro.home.arpa:/var/www/pi-cerro/index.html` (no restart) |

Restarting `hue-control` doesn't stop a lamp run that's going. Also copy changed files to `~/hue-weather/` on the Pi so the install copy stays in sync.

## Every morning

The Pi handles this on its own. The `hue-weather` service starts on boot, wakes at 06:30 every day (in the location's time zone), drives the lamp until 12:00, then restores it. The PC doesn't need to be on.

- Is it running: `ssh tcolarusso@pi-cerro.home.arpa 'systemctl status hue-weather'`
- Today's log: `ssh tcolarusso@pi-cerro.home.arpa 'journalctl -u hue-weather --since 06:00'`
- Change the window or days: edit `window` in `/opt/hue-weather/config.json` on the Pi, then run `sudo systemctl restart hue-weather`.

Don't also schedule the app on the PC (the old `install_task.cmd` approach, now removed). With both running, the PC and the Pi would fight over the lamp.

## Tuning (config.json)

`config.json` overrides the defaults in `hue_weather.py`.

- `location.zip`: where the forecast is for (see "Setting the location").
- `temp_bands`: thresholds and hex colors.
- `effects`: each effect is a list of steps `[color | "off" | "base", brightness %, hold_ms, fade_ms]`, plus `jitter` for randomness. The dashboard model picks up changes automatically.
- `cycle_hold_s`: how long the temperature color holds between effects.
- `brightness`, `precip.threshold_pct`, `temp_basis` (`high` / `now` / `mean` / `low`) and `temp_field` (`temperature` / `feels_like`) can also be set.

Hue's REST API delivers commands roughly 10 per second, with tens of ms of jitter. Strikes under about 60 ms may get stretched or merged on the real bulb; the dashboard model plays them exactly.

## Tests

`python3 -m unittest -v test_hue_weather` runs offline, using a fake clock, a fake forecast and a dry-run bridge.
