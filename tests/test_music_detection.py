import unittest
from unittest import mock

import numpy as np

import support
import service.audio_recording_service as recording
from service.music_detection_service import MusicDetectionService


class MusicDetectionTest(unittest.TestCase):
    def setUp(self):
        path = str(support.ROOT / MusicDetectionService.CLASS_MAP_PATH)
        with mock.patch.object(MusicDetectionService, "CLASS_MAP_PATH", path):
            self.service = MusicDetectionService(audio_duration_in_seconds=5)
        self.interpreter = self.service._interpreter = mock.MagicMock()

    def detects(self, seconds=5, **scores):
        output = np.zeros((3, len(self.service._class_names)))
        for name, score in scores.items():
            output[:, self.service._class_names.index(name.replace("_", " "))] = score
        self.interpreter.get_tensor.return_value = output
        return self.service.is_music_detected(np.zeros(seconds * 16000, dtype=np.float32))

    def test_what_counts_as_music(self):
        self.assertTrue(self.detects(Music=0.5))
        self.assertTrue(self.detects(Heavy_metal=0.5, Music=0.4))
        self.assertTrue(self.detects(Punk_rock=0.4))
        self.assertTrue(self.detects(Screaming=0.6, Music=0.4))
        self.assertFalse(self.detects(Screaming=0.6))
        self.assertFalse(self.detects(Speech=0.6, Music=0.4))
        self.assertFalse(self.detects(Bicycle_bell=0.6, Music=0.3))
        self.assertFalse(self.detects(Music=0.1))

    def test_recording_length_can_change(self):
        self.detects(seconds=5)
        self.interpreter.resize_tensor_input.assert_not_called()
        self.detects(seconds=8)
        self.assertEqual(self.interpreter.resize_tensor_input.call_args[0][1], [128000])


class RecordingTest(unittest.TestCase):
    def setUp(self):
        self.sd = mock.patch.object(recording, "sd").start()
        self.addCleanup(mock.patch.stopall)
        self.sd.query_devices.return_value = [{"name": "USB Mic"}]
        self.service = recording.AudioRecordingService(44100, 1)

    def test_unplugged_microphone_is_reported_and_found_again(self):
        self.sd.query_devices.return_value = [{"name": "HDMI"}]
        with self.assertRaises(recording.RecordingError):
            self.service.record(1)
        self.sd.rec.assert_not_called()
        self.sd._terminate.side_effect = RuntimeError("already stopped")
        self.sd.query_devices.return_value = [{"name": "HDMI"}, {"name": "USB Mic"}]
        self.service.reconnect()
        self.sd._initialize.assert_called_once()
        self.assertEqual(self.sd.default.device, (1, None))

    def test_stalled_microphone_does_not_hang(self):
        self.sd.get_stream.return_value.active = True
        with mock.patch.object(recording.time, "monotonic", side_effect=[0, 3, 7]), \
                mock.patch.object(recording.time, "sleep"), self.assertRaises(recording.RecordingError):
            self.service.record(1)
        self.sd.stop.assert_called_once()


if __name__ == "__main__":
    unittest.main()
