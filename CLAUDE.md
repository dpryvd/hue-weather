# hue-weather: context for Claude Code

The app drives the Hue **Entry desk lamp** (Entryway room) as a weather indicator for a configurable zip code. Set it on the dashboard's Location card (`POST /api/location`), with `hue_weather.py set-zip ZIP`, or as `"location": {"zip": "..."}` in config.json; `--zip` tries one without saving. A zip is resolved once via zippopotam.us and Open-Meteo, then cached in `location_cache.json` next to the config. The GitHub repo is public, so committed files use the generic example `90210`. The user's real zip lives only in the gitignored config.json (local and on the Pi): never put it in a committed file.
The lamp app is `hue_weather.py`. The dashboard "Hue Weather Lamping" is `hue-weather.html`, served by `hue_control.py`. README.md is the user-facing guide, including how the dashboard and the Pi web server are built.
The Hue Timer (`http://pi-cerro.home.arpa/hue-timer/`) is a **separate project** (`C:\Users\user\Documents\hue-timer`, `/opt/hue-timer`, service `hue-timer`) and is kept completely apart from this app: no shared code, config, token or service. Don't add timer code here. The only touch point is the Pi's nginx site file: that project's `setup.sh` adds a marked `/hue-timer/` block, and re-running `setup_nginx.sh` here drops it (then re-run the timer's setup.sh).

## Where it runs
- **Pi:** Raspberry Pi Zero W "Pi-Cerro", user `tcolarusso`, host `pi-cerro.home.arpa`, Raspberry Pi OS Lite 32-bit (Debian 13 trixie). Use the name, not the IP. Since 2026-12-01 it has a fixed IP, `192.168.10.147`, and a Local DNS Record on the UniFi Cloud Gateway Fiber (192.168.10.1). The other LAN names work the same way: `hue-bridge.home.arpa`, `pi4-cs.home.arpa`. UniFi only takes dotted names, and the search domain is `localdomain`, so always use the full `.home.arpa` name. The old mDNS name `pi-cerro.local` still works.
- **SSH:** key auth works from Windows and from WSL (`ssh tcolarusso@pi-cerro.home.arpa`). WSL has a copy of the Windows key as of 2026-11-28. WSL resolves `.home.arpa` names by itself, so `ssh`, `scp`, `ping` and `curl` all work there. Its old `~/.ssh/config` workaround applies only to `pi-cerro.local`.
- **Live install:** `/opt/hue-weather/` (owned by tcolarusso) holds `hue_weather.py`, `hue_control.py`, `hue-weather.html`, `config.json` (bridge IP + app key), `control.token` and `location_cache.json`.
- **Install copy:** `~/hue-weather/` on the Pi. The setup scripts read from here. Keep it in sync with this folder and with `/opt` (its `config.json` should be a copy of the live one).
- **Services:**
  - `hue-weather` runs `hue_weather.py daemon`, with a daily window of 06:30–12:00 America/New_York and a forecast refresh every 30 min.
  - `hue-control` runs `hue_control.py`: the dashboard plus a JSON API. It listens on `127.0.0.1:8088` only, set by the drop-in `/etc/systemd/system/hue-control.service.d/bind.conf`.
  - `nginx` on `:80` is the way in.
- **nginx layout** (site file `/etc/nginx/sites-available/pi-cerro`, written by `setup_nginx.sh`; editing it needs a sudo password):
  - `/` is the home page, `/var/www/pi-cerro/index.html`, owned by tcolarusso so it's editable without sudo. The source is `pi-site/index.html`.
  - `/hue-weather/` is proxied to `127.0.0.1:8088/hue-weather.html`. `/hue-weather/api/...` goes to `/api/...`.
  - `/<name>/` is a static site in `/var/www/pi-cerro/<name>/`. Add one with a plain `scp -r`.
- **sudo:** a NOPASSWD rule (`/etc/sudoers.d/hue-weather`) covers only `systemctl start|stop|restart hue-weather` and `systemctl restart hue-control`.
- **Hue bridge:** BSB002, over the CLIP v2 API. Addressed as `hue-bridge.home.arpa` (`bridge_ip` in config.json since 2026-12-01). The name is a Local DNS Record on the UniFi Cloud Gateway Fiber (192.168.10.1), set on the bridge's client entry next to its fixed IP `192.168.10.231` (it used to be .142). UniFi requires a dotted name, and the LAN search domain is `localdomain`, so a bare `hue-bridge` does *not* resolve. Use the full name. TLS hostname checking is off for the bridge, so a name works there.
- **GitHub:** `git@github.com:dpryvd/hue-weather.git` (**public**). This repo commits as the GitHub noreply address (repo-level `user.email`). Never commit secrets or the user's real zip. Commit and push from WSL: git there has the user's name and email, and GitHub accepts its SSH key. There's no GitHub CLI (`gh`), so the user creates new repos on github.com.

## Dashboard internals
- **One self-contained file,** `hue-weather.html`: no libraries and no build step. It's read from disk per request, so deploying it is just an `scp` with no restart. API URLs are relative (`api/...`). It's always dark.
- **Lamp model:** it replays a server-built recipe (`lamp_recipe()` in hue_control.py) that mirrors `Runner.play()`: steps `[color | "off" | "base", bri %, hold_ms, fade_ms]`, plus `jitter`, `return_ms`, `hold_s`, and a base that includes the same-color dimming.
- **Recipe priority:** `demo_recipe` > `live_recipe` > preview `recipe`. `live_recipe` is parsed from the running loop's last `-> temp #xxxxxx [...], effect kind` log line: JOB.log, the ssh run's `--log` file found via /proc, or the journal for the daily window.
- **Other runs:** hue_control scans /proc for `hue_weather.py run|demo|test-legend` processes, shows them in status, refuses new runs while one is active, and `/api/stop` SIGTERMs them (the lamp is restored).
- **Testing UI changes:** run a throwaway copy in WSL with a test token, **no bridge_ip** in its config and `HUE_CONTROL_PORT=18088`, so the real lamp can't be touched. Then open `http://localhost:18088/hue-weather.html`.

## Common jobs (run on the Pi over ssh)
- Status: `systemctl status hue-weather hue-control nginx` and `journalctl -u hue-weather -n 20`
- Today's forecast and what the lamp will do: `python3 /opt/hue-weather/hue_weather.py preview`
- Extra run outside the window: prefer the dashboard (Run until [time]). Over ssh, lingering is *not* enabled, so detach with `setsid` (no sudo needed):
  `setsid nohup python3 /opt/hue-weather/hue_weather.py --log ~/hue-today.log run --force <minutes> >/dev/null 2>&1 </dev/null &`
  Watch it with `tail -f ~/hue-today.log`. Stop it with the dashboard's Stop, or `pkill -f 'hue_weather.py.*run --force'`; either restores the lamp.
- Demo one effect: `python3 /opt/hue-weather/hue_weather.py demo <thunder|freezing|snow|rain|cloudy|sunny> --temp <F> [--light NAME | --room NAME]`
- After editing `/opt/hue-weather/config.json`: `sudo systemctl restart hue-weather`
- **Deploying** (run the tests first: `python3 -m unittest -v test_hue_weather`). No password is needed. Also copy to `~/hue-weather/`:
  - `hue_weather.py`: `scp` to `/opt/hue-weather/`, then `sudo systemctl restart hue-weather`
  - `hue_control.py`: `scp` to `/opt/hue-weather/`, then `sudo systemctl restart hue-control` (doesn't stop a running lamp loop)
  - `hue-weather.html`: `scp` to `/opt/hue-weather/` (no restart)
  - `pi-site/index.html`: `scp` to `/var/www/pi-cerro/index.html`- **Fresh Pi:** copy the files to `~/hue-weather/`, then run, in order, `ssh -t tcolarusso@pi-cerro.home.arpa 'bash ~/hue-weather/setup_pi.sh'`, `... setup_control.sh` and `... setup_nginx.sh`. Each needs the user's sudo password, so the user runs them. `setup_pi.sh` overwrites the live config.json.

## Rules
- Don't run demos or forced runs while the daily window (06:30–12:00) or another run is active, or two loops will fight over the lamp. The dashboard API enforces this; the CLI doesn't.
- The Pi has 512 MB of RAM and an ARMv6 CPU. Use only the Python standard library; don't install heavy packages.
- Any `sudo` outside the NOPASSWD rule asks for a password. Ask the user to run that command themselves, using `ssh -t`.
- Never print or commit `app_key`, `control.token`, or `setup_control.sh` (the token is hardcoded in it).
- Back up a file on the Pi (`.bak-YYYYMMDD`) before overwriting it.
