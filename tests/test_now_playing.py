import threading
import time
import unittest
from unittest import mock

import support  # noqa: F401
import now_playing
from now_playing import NowPlaying
from service.audio_recording_service import RecordingError
from service.song_identify_service import SongInfo
from settings_store import SettingsStore
from state_manager import DisplayState

SONG = SongInfo("Title", "Artist", "Album", "http://art")
OTHER = SongInfo("Other", "Artist", "Album", "http://art2")


class AppTest(unittest.TestCase):
    def setUp(self):
        for name in ("AudioRecordingService", "MusicDetectionService", "SongIdentifyService", "WeatherService",
                     "DisplayService", "AIBackgroundService"):
            patcher = mock.patch.object(now_playing, name)
            patcher.start()
            self.addCleanup(patcher.stop)
        for name in ("_setup_buttons", "_start_button_listener", "_start_toggle_state_watcher",
                     "_start_config_watcher", "_bootstrap_preview_frame_if_missing"):
            patcher = mock.patch.object(NowPlaying, name)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.app = NowPlaying()
        self.app._ai_bg.needs_refresh.return_value = False
        self.identify = mock.patch.object(self.app, "_trigger_song_identify", return_value=SONG).start()
        self.addCleanup(mock.patch.stopall)
        self.display = self.app._display_service

    def state(self):
        return self.app._state_manager.get_state().current

    def hear(self, song, check_now=True):
        self.identify.return_value = song
        if check_now:
            self.app._next_song_check = 0
        self.app._handle_music_detected(None)

    def test_song_stays_until_third_miss_in_a_row(self):
        self.hear(SONG)
        self.hear(None)
        self.hear(None)
        self.assertEqual(self.state(), DisplayState.PLAYING)
        self.hear(SONG)  # a match resets the count
        self.hear(None)
        self.hear(None)
        self.assertEqual(self.state(), DisplayState.PLAYING)
        self.assertEqual(self.display.update_display_to_playing.call_count, 1)
        self.hear(None)
        self.assertEqual(self.state(), DisplayState.SCREENSAVER)

    def test_matched_song_is_not_looked_up_again_straight_away(self):
        self.hear(SONG)
        self.hear(OTHER, check_now=False)
        self.assertEqual(self.identify.call_count, 1)
        self.hear(OTHER)
        self.display.update_display_to_playing.assert_called_with(OTHER)

    def test_redraw_keeps_album_art(self):
        self.hear(SONG)
        self.app._redraw_current_display()
        self.display.update_display_to_playing.assert_called_with(SONG)

    def test_unavailable_microphone_backs_off_and_reconnects(self):
        waits = []

        def sleep(seconds):
            waits.append(seconds)
            if len(waits) == 6:
                raise KeyboardInterrupt

        self.app._audio_recording_service.record.side_effect = RecordingError("gone")
        with mock.patch.object(now_playing.time, "sleep", sleep), self.assertRaises(KeyboardInterrupt):
            self.app.run()
        self.assertEqual(waits, [5, 10, 20, 40, 60, 60])
        self.assertEqual(self.app._audio_recording_service.reconnect.call_count, 5)
        self.assertEqual(self.state(), DisplayState.SCREENSAVER)

    def test_image_generation_does_not_block_listening_and_is_shown_when_ready(self):
        release = threading.Event()
        self.app._ai_bg.needs_refresh.return_value = True

        def generate():
            release.wait(5)
            self.app._ai_bg.needs_refresh.return_value = False
            return True

        self.app._ai_bg.refresh_background_if_needed.side_effect = generate
        started = time.monotonic()
        self.app._handle_no_music_detected()
        self.app._handle_no_music_detected()
        self.assertLess(time.monotonic() - started, 1)
        self.assertEqual(self.display.update_display_to_screensaver.call_count, 1)
        release.set()
        self.app._bg_refresh_queue.join()
        self.assertEqual(self.display.update_display_to_screensaver.call_count, 2)
        self.assertEqual(self.app._ai_bg.refresh_background_if_needed.call_count, 1)

    def test_finished_image_does_not_replace_a_song(self):
        self.hear(SONG)
        self.app._ai_bg.refresh_background_if_needed.return_value = True
        self.app._refresh_background_and_redraw()
        self.display.update_display_to_screensaver.assert_not_called()

    def test_settings_apply_without_restart(self):
        store = SettingsStore()
        original = store.load_config()
        self.addCleanup(store.save_config, original)
        old = self.app._ai_bg
        now_playing.AIBackgroundService.return_value = replacement = mock.MagicMock()
        replacement.needs_refresh.return_value = False

        changed = store.load_config()
        changed["audio"]["song_recheck_seconds"] = 40
        store.save_config(changed)
        self.app._apply_runtime_config_updates()
        self.assertEqual(self.app._song_recheck_seconds, 40)
        self.assertIs(self.app._ai_bg, old)

        changed["openai"]["prompt_style"] = "noir"
        store.save_config(changed)
        self.app._apply_runtime_config_updates()
        self.assertIs(self.app._ai_bg, replacement)
        replacement.inherit_refresh_state.assert_called_once_with(old)
        self.app._weather_service.reload_settings.assert_not_called()

        changed["weather"]["geo_coordinates"] = "1,2"
        store.save_config(changed)
        self.app._apply_runtime_config_updates()
        self.app._weather_service.reload_settings.assert_called_once()


if __name__ == "__main__":
    unittest.main()
