import copy
import datetime
import io
import time
import unittest
from unittest import mock

from PIL import Image

import support
import service.ai_background_service as ai
from service.ai_image_cache import AIImageCache, moon_type, weather_category
from settings_store import DEFAULT_CONFIG

HOUR = 3600
DAY, NIGHT, DUSK = (-4 * HOUR, 4 * HOUR), (-20 * HOUR, -8 * HOUR), (-11 * HOUR, -600)


def png(shade):
    buffer = io.BytesIO()
    Image.new("RGB", (8, 8), (shade, 0, 0)).save(buffer, "PNG")
    return buffer.getvalue()


class AIBackgroundTest(unittest.TestCase):
    def setUp(self):
        self.dir = support.SCRATCH / self.id()
        self.weather_code, self.temperature, self.sun, self.fail = 800, 20, DAY, False
        self.prompts = []
        mock.patch.object(ai.requests, "get", self.fake_get).start()
        mock.patch.object(ai.requests, "post", self.fake_post).start()
        self.moon = mock.patch.object(ai, "moon_type", return_value="full").start()
        self.addCleanup(mock.patch.stopall)
        self.fallback = support.SCRATCH / "fallback.png"
        self.fallback.write_bytes(png(255))

    def fake_get(self, url, **_):
        response = mock.MagicMock(content=png(len(self.prompts)))
        now = int(time.time())
        response.json.return_value = {
            "name": "Melbourne",
            "main": {"temp": self.temperature},
            "weather": [{"id": self.weather_code, "description": "test"}],
            "sys": {"sunrise": now + self.sun[0], "sunset": now + self.sun[1]},
        }
        return response

    def fake_post(self, url, json, **_):
        self.prompts.append(json["prompt"])
        response = mock.MagicMock(status_code=500 if self.fail else 200, text="failed")
        response.json.return_value = {"output": "http://image"}
        return response

    def service(self, **overrides):
        config = copy.deepcopy(DEFAULT_CONFIG)
        config["weather"].update(openweathermap_api_key="k", geo_coordinates="-37.8,144.9")
        config["openai"].update(provider="pixazo", pixazo_api_key="k")
        for name in list(config["image"]):
            if name.startswith("fallback"):
                config["image"][name] = str(self.fallback)
        for path, value in overrides.items():
            section, key = path.split("__")
            config[section][key] = value
        service = ai.AIBackgroundService(config, str(self.dir / "background.png"))
        service._image_cache._dir = self.dir / "cache"
        return service

    def assert_generates(self, expected, service=None):
        service = service or self.service()
        before = len(self.prompts)
        service.refresh_background_if_needed()
        self.assertEqual(len(self.prompts) - before, int(expected))

    def test_repeated_conditions_reuse_the_image(self):
        self.assert_generates(True)
        self.weather_code = 801
        self.assert_generates(True)
        self.weather_code = 800
        self.assert_generates(False)
        self.assert_generates(True, self.service(openai__prompt_style="noir"))
        self.assert_generates(True, self.service(image__ai_cache_enabled=False))

    def test_twilight_and_moon_prompts(self):
        self.sun = DUSK
        self.assert_generates(True)
        self.assertIn("twilight lighting", self.prompts[-1])
        self.sun = NIGHT
        self.assert_generates(True)
        self.assertIn("full moon", self.prompts[-1])
        self.moon.return_value = "half"
        self.assert_generates(True)
        self.weather_code = 804
        self.assert_generates(True)
        self.assertIn("Do not show a moon", self.prompts[-1])
        self.moon.return_value = "full"
        self.assert_generates(False)

    def test_extreme_temperatures(self):
        for temperature in (39.4, 3.6):
            self.temperature = temperature
            prompt = self.prompt()
            self.assertIn("accurate local weather", prompt)
            self.assertNotIn("apocalypse", prompt)
        for temperature, expected in ((40, "heat apocalypse"), (39.6, "heat apocalypse"), (45, "heat apocalypse"),
                                      (3, "ice apocalypse"), (3.4, "ice apocalypse"), (-5, "ice apocalypse")):
            self.temperature = temperature
            prompt = self.prompt()
            self.assertIn(expected, prompt)
            self.assertNotIn("accurate local weather", prompt)

    def prompt(self):
        service = self.service()
        service._prepare_context()
        return service._build_dynamic_prompt()

    def test_extreme_images_are_separate_and_shared_across_weather(self):
        self.assert_generates(True)
        self.temperature = 43
        self.assert_generates(True)
        self.weather_code = 804
        self.assert_generates(False)
        self.sun = NIGHT
        self.assert_generates(True)
        self.assertIn("Do not show a moon", self.prompts[-1])
        self.temperature = 1
        self.assert_generates(True)
        self.sun, self.temperature, self.weather_code = DAY, 20, 800
        self.assert_generates(False)

    def test_failed_generation_uses_fallback_and_is_not_saved(self):
        self.fail = True
        self.assert_generates(True)
        self.assertEqual((self.dir / "background.png").read_bytes(), self.fallback.read_bytes())
        self.fail = False
        self.assert_generates(True)

    def test_failure_without_fallback_waits_before_retrying(self):
        self.fail = True
        self.fallback.unlink()
        service = self.service()
        self.assert_generates(True, service)
        self.assert_generates(False, service)
        service._last_attempt -= datetime.timedelta(seconds=301)
        self.assert_generates(True, service)

    def test_reports_whether_the_image_changed(self):
        service = self.service()
        self.assertTrue(service.refresh_background_if_needed())
        self.assertFalse(self.service().refresh_background_if_needed())

    def test_settings_change_only_restarts_schedule_when_picture_changes(self):
        old = self.service()
        old.refresh_background_if_needed()
        for overrides, due in (({"weather__background_refresh_seconds": 7200}, False), ({"openai__prompt_style": "noir"}, True)):
            new = self.service(**overrides)
            new.inherit_refresh_state(old)
            self.assertEqual(new.needs_refresh(), due)

    def test_least_recently_shown_image_is_dropped_first(self):
        cache = AIImageCache(mock.MagicMock(), max_images=2, cache_dir=self.dir / "small")
        source = self.fallback
        for key in ("a", "b"):
            cache.store(key, source)
            time.sleep(0.02)
        self.assertTrue(cache.restore("a", str(self.dir / "out.png")))
        time.sleep(0.02)
        cache.store("c", source)
        self.assertEqual(sorted(p.stem for p in (self.dir / "small").iterdir()), ["a", "c"])

    def test_known_moon_phases(self):
        for date, expected in (((2024, 1, 25, 18), "full"), ((2024, 4, 8, 18), "none"), ((2024, 1, 18, 4), "half")):
            self.assertEqual(moon_type(datetime.datetime(*date, tzinfo=datetime.timezone.utc)), expected)

    def test_weather_groups(self):
        for code, expected in ((211, "thunderstorm"), (500, "light-rain"), (501, "rain"), (511, "snow"), (741, "fog"), (804, "overcast")):
            self.assertEqual(weather_category({"weather": [{"id": code}]}), expected)
        self.assertIsNone(weather_category(None))


if __name__ == "__main__":
    unittest.main()
