"""Offline tests: fake clock, fake forecast, dry-run bridge.  python3 -m unittest -v"""
import unittest
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import hue_weather as hw

TZ = ZoneInfo("America/New_York")


def forecast(temps, pops, codes, day="2026-11-23", clouds=None):
    times = [f"{day}T{h:02d}:00" for h in range(24)]
    hourly = {"time": times, "temperature_2m": temps, "apparent_temperature": [t - 5 for t in temps],
              "precipitation_probability": pops, "weather_code": codes, "wind_speed_10m": [5] * 24}
    if clouds is not None:
        hourly["cloud_cover"] = clouds
    return {"hourly": hourly}


class FakeClock:
    def __init__(self, start):
        self.t = start

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += timedelta(seconds=s)


def cfg():
    return hw.deep_merge(hw.DEFAULTS, {"location": {"name": "Testville", "latitude": 43.0,
                                                    "longitude": -71.0,
                                                    "timezone": "America/New_York"}})


class FakeHttp:
    """Stands in for http_json: canned zippopotam + Open-Meteo answers, records calls."""
    def __init__(self, zips=None, tz="America/Los_Angeles"):
        self.zips = zips if zips is not None else {
            "90210": ("Beverly Hills", "CA", "34.0901", "-118.4065"),
            "00501": ("Holtsville", "NY", "40.8154", "-73.0451")}
        self.tz, self.calls = tz, []

    def __call__(self, method, url, timeout=10, **kw):
        self.calls.append(url)
        if "zippopotam" in url:
            z = url.rsplit("/", 1)[1]
            if z not in self.zips:
                raise RuntimeError(f"GET {url} -> HTTP 404: {{}}")
            place, st, lat, lon = self.zips[z]
            return {"places": [{"place name": place, "state abbreviation": st,
                                "latitude": lat, "longitude": lon}]}
        if self.tz is None:
            raise RuntimeError("open-meteo down")
        return {"timezone": self.tz}


class TestLocation(unittest.TestCase):
    def setUp(self):
        import tempfile
        from pathlib import Path
        self.dir = tempfile.TemporaryDirectory()
        self.cache = Path(self.dir.name) / "location_cache.json"

    def tearDown(self):
        self.dir.cleanup()

    def zcfg(self, **loc):
        return hw.deep_merge(hw.DEFAULTS, {"location": loc})

    def test_zip_fills_name_point_and_timezone(self):
        c = hw.resolve_location(self.zcfg(zip="90210"), self.cache, http=FakeHttp())
        loc = c["location"]
        self.assertEqual(loc["name"], "Beverly Hills, CA")
        self.assertEqual((loc["latitude"], loc["longitude"]), (34.0901, -118.4065))
        self.assertEqual(loc["timezone"], "America/Los_Angeles")
        self.assertIsNotNone(hw.tz_of(c))

    def test_zip_is_cached_and_reused_without_network(self):
        hw.resolve_location(self.zcfg(zip="90210"), self.cache, http=FakeHttp())
        offline = FakeHttp(zips={}, tz=None)
        c = hw.resolve_location(self.zcfg(zip="90210"), self.cache, http=offline)
        self.assertEqual(offline.calls, [])
        self.assertEqual(c["location"]["name"], "Beverly Hills, CA")

    def test_numeric_zip_keeps_leading_zero(self):
        c = hw.resolve_location(self.zcfg(zip=501), self.cache, http=FakeHttp())
        self.assertEqual(c["location"]["zip"], "00501")

    def test_explicit_timezone_wins(self):
        c = hw.resolve_location(self.zcfg(zip="90210", timezone="America/Chicago"), self.cache,
                                http=FakeHttp())
        self.assertEqual(c["location"]["timezone"], "America/Chicago")

    def test_unknown_zip_is_a_clear_error(self):
        with self.assertRaises(SystemExit) as e:
            hw.resolve_location(self.zcfg(zip="00000"), self.cache, http=FakeHttp())
        self.assertIn("00000", str(e.exception))

    def test_missing_timezone_is_not_cached(self):
        hw.resolve_location(self.zcfg(zip="90210"), self.cache, http=FakeHttp(tz=None))
        self.assertFalse(self.cache.exists())

    def test_lat_lon_without_zip_still_works(self):
        c = hw.resolve_location(self.zcfg(latitude=40.0, longitude=-75.0), self.cache,
                                http=FakeHttp(zips={}))
        self.assertEqual(c["location"]["name"], "40.000, -75.000")

    def test_no_location_at_all_is_an_error(self):
        with self.assertRaises(SystemExit):
            hw.resolve_location(self.zcfg(), self.cache, http=FakeHttp())

    def test_load_config_zip_override_replaces_file_location(self):
        import json
        from unittest import mock
        path = self.cache.with_name("config.json")
        path.write_text(json.dumps({"location": {"name": "Old", "latitude": 1, "longitude": 2,
                                                 "timezone": "America/Chicago"}}))
        with mock.patch.object(hw, "http_json", FakeHttp()):
            c = hw.load_config(path, zip_code="90210")
        self.assertEqual(c["location"]["name"], "Beverly Hills, CA")
        self.assertEqual(c["location"]["timezone"], "America/Los_Angeles")

    # ---- set-zip / the dashboard's Location card
    def _cfgfile(self, data):
        import json
        path = self.cache.with_name("config.json")
        path.write_text(json.dumps(data))
        return path

    def test_save_zip_replaces_location_and_keeps_the_rest(self):
        import json
        path = self._cfgfile({"bridge_ip": "b", "app_key": "k", "window": {"start": "07:00"},
                              "location": {"zip": "00501", "name": "Old", "latitude": 1,
                                           "longitude": 2, "timezone": "America/New_York"}})
        loc = hw.save_location_zip(path, " 90210 ", http=FakeHttp())
        self.assertEqual((loc["name"], loc["timezone"]), ("Beverly Hills, CA", "America/Los_Angeles"))
        saved = json.loads(path.read_text())
        self.assertEqual(saved["location"], {"zip": "90210"})   # old name/point/time zone gone
        self.assertEqual((saved["bridge_ip"], saved["app_key"], saved["window"]),
                         ("b", "k", {"start": "07:00"}))
        self.assertEqual(json.loads(path.with_suffix(".json.bak").read_text())["location"]["zip"],
                         "00501")

    def test_save_zip_keeps_leading_zero_and_country(self):
        import json
        path = self._cfgfile({"location": {"zip": "90210", "country": "us"}})
        hw.save_location_zip(path, 501, http=FakeHttp())
        self.assertEqual(json.loads(path.read_text())["location"], {"zip": "00501", "country": "us"})

    def test_save_unknown_zip_is_refused_and_config_untouched(self):
        path = self._cfgfile({"location": {"zip": "90210"}})
        before = path.read_text()
        with self.assertRaises(SystemExit) as e:
            hw.save_location_zip(path, "00000", http=FakeHttp())
        self.assertIn("00000", str(e.exception))
        self.assertEqual(path.read_text(), before)

    def test_save_junk_zip_is_refused_without_a_lookup(self):
        path = self._cfgfile({"location": {"zip": "90210"}})
        http = FakeHttp()
        for junk in ("", "x", "90210/../x", "<script>", "1234567890123"):
            with self.assertRaises(SystemExit):
                hw.save_location_zip(path, junk, http=http)
        self.assertEqual(http.calls, [])

    def test_save_zip_works_when_no_location_was_set(self):
        import json
        path = self._cfgfile({"bridge_ip": "b"})
        hw.save_location_zip(path, "90210", http=FakeHttp())
        self.assertEqual(json.loads(path.read_text()), {"bridge_ip": "b", "location": {"zip": "90210"}})

    def test_save_zip_when_lookup_service_is_down_is_a_clear_error(self):
        class Down(FakeHttp):
            def __call__(self, method, url, timeout=10, **kw):
                raise RuntimeError("GET x -> HTTP 503")
        path = self._cfgfile({"location": {"zip": "90210"}})
        with self.assertRaises(SystemExit) as e:
            hw.save_location_zip(path, "00501", http=Down())
        self.assertIn("couldn't look up zip code 00501", str(e.exception))


class TestColor(unittest.TestCase):
    def test_xy_primaries(self):
        self.assertEqual(hw.hex_to_xy("#ffffff"), (0.3127, 0.329))
        x, y = hw.hex_to_xy("#ff0000")
        self.assertAlmostEqual(x, 0.64, places=2); self.assertAlmostEqual(y, 0.33, places=2)
        x, y = hw.hex_to_xy("#0000ff")
        self.assertAlmostEqual(x, 0.15, places=2); self.assertAlmostEqual(y, 0.06, places=2)

    def test_bands(self):
        b = cfg()["temp_bands"]
        self.assertIn("brutal", hw.band_for(9.9, b)["label"])
        self.assertIn("brutal", hw.band_for(-12, b)["label"])
        self.assertIn("bitter", hw.band_for(10, b)["label"])
        self.assertIn("freezing", hw.band_for(31.9, b)["label"])
        self.assertIn("cold", hw.band_for(32, b)["label"])
        self.assertIn("hot", hw.band_for(101, b)["label"])


class TestSummarize(unittest.TestCase):
    def test_dry_mild_day(self):
        fc = forecast([50 + h // 2 for h in range(24)], [0] * 24, [1] * 24)
        o = hw.summarize(fc, cfg(), datetime(2026, 11, 23, 6, 30, tzinfo=TZ))
        self.assertEqual(o.window, (7, 19))
        self.assertEqual(o.high, 59)           # 18h -> 50+9
        self.assertEqual(o.kind, "sunny")      # codes 1 -> sunny when cloud_cover absent
        self.assertIn("cool", o.band["label"])

    def test_snow_beats_rain_and_window_slides(self):
        pops = [0] * 24; codes = [3] * 24
        pops[8], codes[8] = 80, 61           # rain at 8
        pops[15], codes[15] = 60, 73         # snow at 15
        fc = forecast([30] * 24, pops, codes)
        o = hw.summarize(fc, cfg(), datetime(2026, 11, 23, 7, 0, tzinfo=TZ))
        self.assertEqual(o.kind, "snow"); self.assertEqual(o.first_wet.hour, 8)
        # by 10:00 the 8am rain is behind us, snow still ahead
        o = hw.summarize(fc, cfg(), datetime(2026, 11, 23, 10, 0, tzinfo=TZ))
        self.assertEqual(o.window, (10, 19)); self.assertEqual(o.first_wet.hour, 15)

    def test_high_pop_without_precip_code_guesses_by_temp(self):
        pops = [0] * 24; pops[12] = 70
        o = hw.summarize(forecast([28] * 24, pops, [3] * 24), cfg(), datetime(2026, 11, 23, 7, tzinfo=TZ))
        self.assertEqual(o.kind, "snow")
        o = hw.summarize(forecast([45] * 24, pops, [3] * 24), cfg(), datetime(2026, 11, 23, 7, tzinfo=TZ))
        self.assertEqual(o.kind, "rain")

    def test_below_threshold_no_flash(self):
        pops = [30] * 24
        o = hw.summarize(forecast([45] * 24, pops, [61] * 24, clouds=[90] * 24), cfg(),
                         datetime(2026, 11, 23, 7, tzinfo=TZ))
        self.assertEqual(o.kind, "cloudy")     # 30% rain chance < threshold: just a gray day

    def test_sunny_vs_cloudy_by_cloud_cover(self):
        now = datetime(2026, 11, 23, 7, tzinfo=TZ)
        o = hw.summarize(forecast([20] * 24, [0] * 24, [3] * 24, clouds=[35] * 24), cfg(), now)
        self.assertEqual(o.kind, "sunny")
        o = hw.summarize(forecast([20] * 24, [0] * 24, [1] * 24, clouds=[55] * 24), cfg(), now)
        self.assertEqual(o.kind, "cloudy")

    def test_feels_like(self):
        c = cfg(); c["temp_field"] = "feels_like"
        o = hw.summarize(forecast([34] * 24, [0] * 24, [0] * 24), c, datetime(2026, 11, 23, 7, tzinfo=TZ))
        self.assertEqual(o.temp, 29); self.assertIn("freezing", o.band["label"])


class TestRunner(unittest.TestCase):
    def make(self, start, fc, fetch=None):
        clock = FakeClock(start)
        hue = hw.DryHue()
        r = hw.Runner(cfg(), hue, fetch=fetch or (lambda c: fc), clock=clock, sleep=clock.sleep)
        return r, hue, clock

    def test_outside_window_noop(self):
        r, hue, _ = self.make(datetime(2026, 11, 23, 12, 0, tzinfo=TZ), None)
        self.assertFalse(r.run_window()); self.assertEqual(hue.sent, [])

    def test_sunny_cold_morning_pulses_yellow_cyan_all_window_then_restores(self):
        fc = forecast([40] * 24, [0] * 24, [0] * 24, clouds=[10] * 24)
        r, hue, clock = self.make(datetime(2026, 11, 23, 6, 30, tzinfo=TZ), fc)
        r.run_window()
        self.assertGreaterEqual(clock.t.strftime("%H:%M"), "12:00")
        sun_x, cyan_x = hw.hex_to_xy("#ffc800")[0], hw.hex_to_xy("#00d0ff")[0]
        xs = [b["color"]["xy"]["x"] for b in hue.sent if "color" in b]
        suns = xs.count(sun_x)
        self.assertGreater(suns, 6000)         # 5.5 h / 3.1 s per pulse ~ 6400
        self.assertGreater(xs.count(cyan_x), suns)
        fades = {b["dynamics"]["duration"] for b in hue.sent if "color" in b}
        self.assertIn(700, fades)              # smooth pulse, not a blink
        self.assertEqual(hue.sent[-1], {"on": {"on": False}})   # prior state was off

    def test_sun_on_a_yellow_day_becomes_bright_dim(self):
        fc = forecast([65] * 24, [0] * 24, [0] * 24, clouds=[0] * 24)   # 60-74 band is yellow
        r, hue, clock = self.make(datetime(2026, 11, 23, 11, 59, tzinfo=TZ), fc)
        r.run_window()
        sun = [b for b in hue.sent if "color" in b and b["color"]["xy"]["x"] == hw.hex_to_xy("#ffc800")[0]]
        bris = {b["dimming"]["brightness"] for b in sun}
        self.assertEqual(bris, {100.0, 60.0, 20.0})   # refresh at 60, then pulse 100 <-> 20

    def test_cloudy_pulses_dim_gray(self):
        fc = forecast([25] * 24, [0] * 24, [3] * 24, clouds=[95] * 24)
        r, hue, clock = self.make(datetime(2026, 11, 23, 11, 59, tzinfo=TZ), fc)
        r.run_window()
        gray = [b for b in hue.sent if "color" in b and b["color"]["xy"]["x"] == hw.hex_to_xy("#d8e0ff")[0]]
        self.assertTrue(gray and all(b["dimming"]["brightness"] == 15 for b in gray))

    def _effect_run(self, code, temp=50):
        pops = [0] * 24; codes = [3] * 24
        for h in range(13, 17):
            pops[h], codes[h] = 90, code
        r, hue, clock = self.make(datetime(2026, 11, 23, 11, 59, tzinfo=TZ),
                                  forecast([temp] * 24, pops, codes))
        r.run_window()
        return r, hue

    def test_thunder_is_white_strikes_on_black_then_holds_temp(self):
        r, hue = self._effect_run(95)
        white_x = hw.hex_to_xy("#ffffff")[0]
        base_x = hw.hex_to_xy("#00ff30")[0]           # 50F -> cool/green
        strikes = [b for b in hue.sent if "color" in b and b["color"]["xy"]["x"] == white_x]
        offs = [b for b in hue.sent if b.get("on") == {"on": False}]
        self.assertTrue(all(b["dimming"]["brightness"] == 100 for b in strikes))
        self.assertGreater(len(offs), len(strikes))   # black gaps around each strike
        cycles = len(strikes) // 3
        self.assertGreaterEqual(cycles, 12)            # ~3.6 s per cycle in 60 s
        self.assertLessEqual(cycles, 20)
        # every pass ends back on the temp color at base brightness
        i = max(i for i, b in enumerate(hue.sent[:-1]) if "color" in b and b["color"]["xy"]["x"] == white_x)
        after = next(b for b in hue.sent[i + 1:] if "color" in b)
        self.assertEqual((after["color"]["xy"]["x"], after["dimming"]["brightness"]), (base_x, 60.0))

    def test_each_kind_picks_its_effect(self):
        for code, kind in ((63, "rain"), (73, "snow"), (67, "freezing"), (96, "thunder")):
            o = hw.summarize(forecast([30] * 24, [90] * 24, [code] * 24), cfg(),
                             datetime(2026, 11, 23, 7, tzinfo=TZ))
            self.assertEqual(o.kind, kind)
            self.assertIn(kind, cfg()["effects"])

    def test_ice_flickers_white_blue(self):
        r, hue = self._effect_run(67, temp=50)
        xs = [b["color"]["xy"]["x"] for b in hue.sent if "color" in b]
        w, b = hw.hex_to_xy("#ffffff")[0], hw.hex_to_xy("#0030ff")[0]
        self.assertGreater(xs.count(w), 30)
        self.assertEqual(xs.count(w), xs.count(b))
        self.assertTrue(all(d.get("dynamics", {}).get("duration") == 0
                            for d in hue.sent if "color" in d and d["color"]["xy"]["x"] in (w, b)))

    def test_snow_swells_without_going_dark(self):
        r, hue = self._effect_run(73, temp=5)
        self.assertFalse(any(b.get("on") == {"on": False} for b in hue.sent[:-1]))
        self.assertTrue(any(b.get("dynamics", {}).get("duration") == 700 for b in hue.sent))

    def test_manual_off_stands_down(self):
        fc = forecast([40] * 24, [0] * 24, [2] * 24)
        r, hue, clock = self.make(datetime(2026, 11, 23, 7, 0, tzinfo=TZ), fc)
        orig_sleep = r.sleep
        def sleep(s):
            orig_sleep(s)
            if clock.t.hour == 8:
                hue._on = False                # someone hits the switch
        r.sleep = sleep
        r.run_window()
        self.assertLess(clock.t.hour, 9)
        self.assertNotEqual(hue.sent[-1], {"on": {"on": True}})

    def test_forecast_failure_uses_no_data_color_and_retries(self):
        calls = []
        def fetch(c):
            calls.append(1)
            raise RuntimeError("network down")
        r, hue, clock = self.make(datetime(2026, 11, 23, 11, 0, tzinfo=TZ), None, fetch=fetch)
        r.run_window()
        self.assertEqual(len(calls), 12)       # every 5 min for an hour
        self.assertEqual(hue.sent[0]["dimming"]["brightness"], 20.0)

    def test_next_start_skips_disabled_days(self):
        r, _, _ = self.make(datetime(2026, 11, 27, 13, 0, tzinfo=TZ), None)   # Friday
        r.cfg["window"]["days"] = ["mon", "tue", "wed", "thu", "fri"]
        self.assertEqual(r.next_start(r.clock()), datetime(2026, 11, 30, 6, 30, tzinfo=TZ))


if __name__ == "__main__":
    unittest.main()
