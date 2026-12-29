import contextlib
import logging
import time

import sounddevice as sd
import numpy as np
from config import Config
from typing import Optional, Tuple

from logger import Logger


class RecordingError(RuntimeError):
    """The microphone could not be read."""


class AudioRecordingService:
    def __init__(self, sampling_rate: int, channels: int) -> None:
        self._logger: logging.Logger = Logger().get_logger()
        self._sampling_rate: int = sampling_rate
        self._channels: int = channels
        self._has_seen_usb_device: bool = False
        self._setup_device()

    def _setup_device(self) -> None:
        try:
            sd.default.samplerate = self._sampling_rate
            sd.default.channels = self._channels
            device_information = self._get_device_information()
            if device_information:
                device_index, device_name = device_information
                sd.default.device = (device_index, None)
                self._has_seen_usb_device = True
                self._logger.debug(f"Using audio device: {device_name}")
            else:
                self._logger.error("No audio device found.")
        except Exception as e:
            self._logger.error(f"Audio device setup failed: {e}")
            raise RuntimeError("Audio device setup failed.") from e

    def reconnect(self) -> None:
        """Look for the microphone again. Failures are left for the next recording to report."""
        try:
            # PortAudio only lists devices when it starts, so restart it to notice a replugged one
            with contextlib.suppress(Exception):
                sd._terminate()
            sd._initialize()
            self._setup_device()
        except Exception as e:
            self._logger.debug(f"Microphone reconnect failed: {e}")

    def _wait_for_recording(self, duration: float) -> None:
        """Like sd.wait(), but gives up if the device stops delivering audio."""
        stream = sd.get_stream()
        started = time.monotonic()
        while stream.active:
            if time.monotonic() - started > duration + 5:
                sd.stop()
                raise RecordingError("Microphone stopped responding.")
            time.sleep(0.05)
        elapsed = time.monotonic() - started
        sd.stop()
        if elapsed < duration * 0.5:
            raise RecordingError("Recording ended early.")

    def _get_device_information(self) -> Optional[Tuple[int, str]]:
        try:
            devices = sd.query_devices()
            for idx, device in enumerate(devices):
                if 'usb' in device['name'].lower():
                    return idx, device['name']
            return None
        except Exception as e:
            self._logger.error(f"Device query failed: {e}")
            return None

    def record(self, duration: float) -> np.ndarray:
        if duration <= 0:
            raise ValueError("Duration must be positive.")

        # Don't silently record from some other input when the USB microphone is unplugged
        if self._has_seen_usb_device and self._get_device_information() is None:
            raise RecordingError("USB microphone not found.")

        try:
            self._logger.debug(f"Recording for {duration} seconds at {self._sampling_rate} Hz.")
            audio = sd.rec(int(duration * self._sampling_rate), dtype=np.float32)
            self._wait_for_recording(duration)
            audio = np.squeeze(audio)

            # Apply optional gain (in dB) from config
            try:
                cfg = Config().get_config()
                audio_cfg = cfg.get('audio', {}) if isinstance(cfg, dict) else {}
                gain_db = float(audio_cfg.get('gain_db', 0.0) or 0.0)
                if gain_db != 0.0:
                    multiplier = 10 ** (gain_db / 20.0)
                    self._logger.debug(f"Applying gain {gain_db} dB -> multiplier {multiplier:.3f}")
                    audio = audio * multiplier
                    # Clip to float32 audio range to avoid overflow
                    audio = np.clip(audio, -1.0, 1.0)
            except Exception as e:
                self._logger.warning(f"Failed to apply gain from config: {e}")

            return audio
        except RecordingError:
            raise
        except Exception as e:
            raise RecordingError(f"Recording failed: {e}") from e
