import json
from pathlib import Path
import tempfile
import unittest

from rtsp_viewer_common import ConfigError, load_config, safe_url


class ConfigTests(unittest.TestCase):
    def write_config(self, data):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / "config.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        return path

    def test_loads_defaults(self):
        path = self.write_config(
            {"feeds": [{"name": "Front", "url": "rtsp://camera.invalid/live"}]}
        )
        _, config = load_config(path)
        self.assertEqual(config["settings"]["render_fps"], 20)
        self.assertFalse(config["settings"]["auto_start"])
        self.assertFalse(config["settings"]["fullscreen"])
        self.assertTrue(config["settings"]["vlc_disable_audio"])
        self.assertEqual(config["settings"]["reconnect_max_seconds"], 10)

    def test_loads_fullscreen_setting(self):
        path = self.write_config(
            {"settings": {"fullscreen": True}, "feeds": []}
        )
        _, config = load_config(path)
        self.assertTrue(config["settings"]["fullscreen"])

    def test_rejects_non_boolean_fullscreen_setting(self):
        path = self.write_config(
            {"settings": {"fullscreen": "yes"}, "feeds": []}
        )
        with self.assertRaisesRegex(ConfigError, "fullscreen must be true or false"):
            load_config(path)

    def test_rejects_duplicate_hotkeys(self):
        path = self.write_config(
            {
                "feeds": [
                    {"name": "One", "url": "rtsp://one.invalid", "hotkey": "F1"},
                    {"name": "Two", "url": "rtsp://two.invalid", "hotkey": "F1"},
                ]
            }
        )
        with self.assertRaisesRegex(ConfigError, "Duplicate hotkey"):
            load_config(path)

    def test_rejects_invalid_transport(self):
        path = self.write_config(
            {"settings": {"rtsp_transport": "serial"}, "feeds": []}
        )
        with self.assertRaisesRegex(ConfigError, "rtsp_transport"):
            load_config(path)

    def test_clamps_reconnect_backoff(self):
        path = self.write_config(
            {"settings": {"reconnect_max_seconds": 999}, "feeds": []}
        )
        _, config = load_config(path)
        self.assertEqual(config["settings"]["reconnect_max_seconds"], 60)

    def test_rejects_missing_url(self):
        path = self.write_config({"feeds": [{"name": "Broken"}]})
        with self.assertRaisesRegex(ConfigError, "missing a URL"):
            load_config(path)

    def test_rejects_non_rtsp_url(self):
        path = self.write_config(
            {"feeds": [{"name": "Web page", "url": "https://example.invalid"}]}
        )
        with self.assertRaisesRegex(ConfigError, "must use rtsp"):
            load_config(path)

    def test_normalizes_function_hotkey(self):
        path = self.write_config(
            {
                "feeds": [
                    {"name": "Front", "url": "rtsp://camera.invalid", "hotkey": "f1"}
                ]
            }
        )
        _, config = load_config(path)
        self.assertEqual(config["feeds"][0]["hotkey"], "F1")

    def test_redacts_credentials_and_query(self):
        self.assertEqual(
            safe_url("rtsp://user:secret@camera.invalid:554/live?token=secret"),
            "rtsp://camera.invalid:554/live",
        )


if __name__ == "__main__":
    unittest.main()
