import json
import threading
import unittest
import urllib.error
import urllib.request

import support  # noqa: F401
import config_web_interface as portal
from settings_store import SettingsStore

TOKEN = "correct-horse"


class PortalTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        portal.ConfigManagerHandler.log_message = lambda *args: None
        cls.server = portal.ThreadingHTTPServer(("127.0.0.1", 0), portal.ConfigManagerHandler)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        self.store = SettingsStore()
        config = self.store.load_config()
        config["web_interface"]["admin_token"] = ""
        config["openai"]["api_key"] = "sk-secret-value"
        self.store.save_config(config)

    def call(self, path, body=None, token=None, content_type="application/json"):
        headers = {"Content-Type": content_type}
        if token:
            headers["X-Admin-Token"] = token
        url = f"http://127.0.0.1:{self.server.server_port}{path}"
        request = urllib.request.Request(url, None if body is None else json.dumps(body).encode(), headers)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(request) as response:
                return response.status, json.loads(response.read())
        except urllib.error.HTTPError as error:
            return error.code, json.loads(error.read())

    def test_nothing_works_until_a_token_is_created(self):
        for path, body in (("/api/config", None), ("/api/config-options", None), ("/api/config-options", {}), ("/api/app/restart", {"confirm": True})):
            status, data = self.call(path, body)
            self.assertEqual((status, data["setup_required"]), (403, True))
        self.assertEqual(self.call("/api/setup-token", {"token": "short"})[0], 400)
        self.assertEqual(self.call("/api/setup-token", {"token": TOKEN}, content_type="text/plain")[0], 400)
        self.assertEqual(self.call("/api/setup-token", {"token": TOKEN})[0], 200)
        self.assertEqual(self.call("/api/setup-token", {"token": "attacker-token"})[0], 401)
        self.assertEqual(self.call("/api/setup-token", {"token": "attacker-token"}, TOKEN)[0], 409)
        self.assertEqual(self.call("/api/config")[0], 401)
        self.assertEqual(self.call("/api/config-options", token=TOKEN)[0], 200)

    def test_keys_are_never_sent_and_survive_a_round_trip(self):
        self.call("/api/setup-token", {"token": TOKEN})
        config = self.call("/api/config", token=TOKEN)[1]["config"]
        self.assertNotIn("sk-secret-value", json.dumps(config))
        self.assertNotIn(TOKEN, json.dumps(config))
        config["display"]["font_size_title"] = 50
        del config["web_interface"]["admin_token"]
        self.assertEqual(self.call("/api/config", {"config": config}, TOKEN)[0], 200)
        saved = self.store.load_config()
        self.assertEqual(saved["openai"]["api_key"], "sk-secret-value")
        self.assertEqual(saved["web_interface"]["admin_token"], TOKEN)
        self.assertEqual(saved["display"]["font_size_title"], 50)

    def test_options_save(self):
        self.call("/api/setup-token", {"token": TOKEN})
        self.assertEqual(self.call("/api/config-options", {"song_recheck_seconds": 40}, TOKEN)[0], 200)
        self.assertEqual(self.store.load_config()["audio"]["song_recheck_seconds"], 40)
        self.assertEqual(self.call("/api/config-options", {"web_admin_token": "short"}, TOKEN)[0], 400)
        self.assertEqual(self.call("/api/cache-stats", token=TOKEN)[0], 200)

    def test_extreme_weather_can_be_previewed(self):
        self.call("/api/setup-token", {"token": TOKEN})
        for choice, expected in (("extreme-heat", True), ("extreme-cold", True), ("", False), ("nonsense", False)):
            prompt = self.call("/api/preview-prompt", {"preview_weather": choice}, TOKEN)[1]["prompt"]
            self.assertEqual("apocalypse" in prompt, expected)


if __name__ == "__main__":
    unittest.main()
