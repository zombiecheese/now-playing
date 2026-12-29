
import logging
import sys
import os
import queue
import numpy as np
import traceback
import signal
import time
from typing import Tuple, Final, Optional
import gpiod
import gpiodevice
from gpiod.line import Bias, Direction, Edge
import threading
import copy

# Local imports
from logger import Logger
from config import Config
from settings_store import SettingsStore
from state_manager import StateManager, DisplayState
from service.song_identify_service import SongIdentifyService, SongInfo
from audio_processing_utils import AudioProcessingUtils  # <-- fixed typo
from service.audio_recording_service import AudioRecordingService, RecordingError
from service.music_detection_service import MusicDetectionService
from service.weather_service import WeatherService, WeatherInfo
from service.display_service import DisplayService
from service.ai_background_service import AIBackgroundService

class NowPlaying:
    # Audio & model settings
    AUDIO_DEVICE_SAMPLING_RATE: Final[int] = 44100
    AUDIO_DEVICE_NUMBER_OF_CHANNELS: Final[int] = 1

    # Default recording duration (used if YAML value missing/invalid)
    DEFAULT_AUDIO_RECORDING_DURATION_IN_SECONDS: Final[int] = 6

    # Once a song is matched, wait this long before looking it up again
    DEFAULT_SONG_RECHECK_SECONDS: Final[int] = 25
    # Failed lookups in a row before a playing song is replaced by the screensaver
    MAX_IDENTIFY_MISSES: Final[int] = 3
    # Pause between retries when the microphone is unavailable (doubles each time)
    MIN_MICROPHONE_RETRY_SECONDS: Final[int] = 5
    MAX_MICROPHONE_RETRY_SECONDS: Final[int] = 60
    # Pause after an unexpected error so a persistent fault can't spin the main loop
    ERROR_PAUSE_SECONDS: Final[int] = 5

    SUPPORTED_SAMPLING_RATE_BY_MUSIC_DETECTION_MODEL: Final[int] = 16000

    # Physical buttons
    BUTTONS = [5, 6, 16, 24]
    LABELS = ["A", "B", "C", "D"]
    INPUT = gpiod.LineSettings(direction=Direction.INPUT, bias=Bias.PULL_UP, edge_detection=Edge.FALLING)

    def __init__(self) -> None:
        # Handle clean exit signals
        signal.signal(signal.SIGTERM, self._handle_exit)  # System/process termination
        signal.signal(signal.SIGINT, self._handle_exit)   # Ctrl+C

        # Config & logging
        self._config: dict = Config().get_config()
        self._logger: logging.Logger = Logger().get_logger()

        # ----- Read audio recording duration from YAML with fallback -----
        cfg_audio = self._config.get("audio", {})
        try:
            self._audio_recording_duration: int = int(
                cfg_audio.get(
                    "recording_duration_seconds",
                    NowPlaying.DEFAULT_AUDIO_RECORDING_DURATION_IN_SECONDS,
                )
            )
        except (ValueError, TypeError):
            self._audio_recording_duration = NowPlaying.DEFAULT_AUDIO_RECORDING_DURATION_IN_SECONDS

        # Defensive bounds check (adjust max to taste)
        if self._audio_recording_duration <= 0 or self._audio_recording_duration > 30:
            self._logger.warning(
                f"Invalid audio.recording_duration_seconds={self._audio_recording_duration}; "
                f"falling back to {NowPlaying.DEFAULT_AUDIO_RECORDING_DURATION_IN_SECONDS}s"
            )
            self._audio_recording_duration = NowPlaying.DEFAULT_AUDIO_RECORDING_DURATION_IN_SECONDS

        self._song_recheck_seconds: int = self._read_song_recheck_seconds()
        self._next_song_check: float = 0.0  # time.monotonic() value
        self._identify_misses: int = 0
        self._current_song: Optional[SongInfo] = None
        self._microphone_retry_seconds: int = 0

        # The main loop, buttons, watchers and image worker all draw to the display
        self._display_lock = threading.RLock()
        self._config_lock = threading.Lock()

        # Core services
        self._audio_recording_service: AudioRecordingService = AudioRecordingService(
            sampling_rate=NowPlaying.AUDIO_DEVICE_SAMPLING_RATE,
            channels=NowPlaying.AUDIO_DEVICE_NUMBER_OF_CHANNELS
        )
        self._music_detection_service: MusicDetectionService = MusicDetectionService(
            audio_duration_in_seconds=self._audio_recording_duration
        )
        self._song_identify_service: SongIdentifyService = SongIdentifyService()
        self._weather_service: WeatherService = WeatherService()  # 15-min cache TTL by default
        self._display_service: DisplayService = DisplayService()
        self._state_manager: StateManager = StateManager()

        self._ai_bg: AIBackgroundService = AIBackgroundService()
        self._settings_store: SettingsStore = SettingsStore()
        self._openai_enabled: bool = True
        # When True: force using AI background fallback images (no generation)
        self._ai_bg_fallback_mode: bool = False
        self._music_detection_enabled: bool = True
        self._toggle_state_version: Optional[str] = None
        # Display orientation (portrait or landscape) defaults; toggle state overrides
        self._orientation: str = "portrait"
        self._portrait_rotate_degrees: int = 90
        self._landscape_rotate_degrees: int = 0
        # Ensure toggle state exists with defaults, then load persisted values
        self._ensure_toggle_state_exists()
        try:
            self._load_toggle_state_from_store()
        except Exception:
            pass
        self._toggle_state_version = self._get_toggle_state_version()
        self._config_version: Optional[str] = self._get_config_version()

        # Initial housekeeping
        self._bg_refresh_queue: queue.Queue[str] = queue.Queue(maxsize=1)
        self._start_background_refresh_worker()
        self._clean_display_and_set_clean_state()
        self._setup_buttons()
        self._start_button_listener()
        self._start_toggle_state_watcher()
        self._start_config_watcher()
        self._bootstrap_preview_frame_if_missing()

    def _start_background_refresh_worker(self) -> None:
        def worker() -> None:
            while True:
                reason = self._bg_refresh_queue.get()
                try:
                    self._logger.debug("Processing queued AI background refresh (%s)", reason)
                    self._refresh_background_and_redraw()
                except Exception as e:
                    self._logger.warning(f"Background refresh worker failed ({reason}): {e}")
                finally:
                    self._bg_refresh_queue.task_done()

        threading.Thread(target=worker, daemon=True).start()

    def _refresh_background_and_redraw(self) -> None:
        if self._ai_bg_fallback_mode:
            return
        if not self._ai_bg.refresh_background_if_needed():
            return
        weather_info = self._weather_service.get_weather_info()
        with self._display_lock:
            # Music may have started, or AI images been turned off, while we were generating
            if self._ai_bg_fallback_mode or self._state_manager.get_state().current != DisplayState.SCREENSAVER:
                return
            self._set_screensaver_state_and_update_display(weather_info, show_ai_dot=self._should_show_ai_dot())

    def _background_refresh_in_progress(self) -> bool:
        return self._bg_refresh_queue.unfinished_tasks > 0

    def _queue_background_refresh(self, reason: str) -> None:
        try:
            self._bg_refresh_queue.put_nowait(reason)
        except queue.Full:
            self._logger.debug("Skipped queueing AI background refresh (%s): request already pending", reason)

    def _bootstrap_preview_frame_if_missing(self) -> None:
        web_cfg = self._config.get("web_interface", {}) if isinstance(self._config.get("web_interface", {}), dict) else {}
        preview_path = web_cfg.get("preview_image_path") or os.path.join(os.path.dirname(__file__), "..", "config", "current_display_preview.png")
        preview_path = os.path.abspath(preview_path)

        if os.path.exists(preview_path):
            return

        try:
            weather_info = self._weather_service.get_weather_info()
            fallback_path = None
            show_dot = self._should_show_ai_dot()
            if self._ai_bg_fallback_mode:
                try:
                    fallback_path = self._ai_bg.get_fallback_path()
                except Exception:
                    fallback_path = None
            self._set_screensaver_state_and_update_display(
                weather_info,
                show_ai_dot=show_dot,
                fallback_image_path=fallback_path,
            )
            self._logger.info("Bootstrapped initial rendered preview frame at %s", preview_path)
        except Exception as e:
            self._logger.warning(f"Failed to bootstrap rendered preview frame: {e}")

    def run(self) -> None:
        while True:
            try:
                # Always pick up external toggle-state changes promptly
                self._refresh_toggle_state_if_changed()
                self._refresh_config_if_changed()
                if not self._music_detection_enabled:
                    self._handle_no_music_detected()
                    time.sleep(max(1, int(self._audio_recording_duration)))
                    continue
                audio, is_music_detected = self._record_audio_and_detect_music()
                self._microphone_retry_seconds = 0
                if is_music_detected:
                    self._handle_music_detected(audio)
                else:
                    self._next_song_check = 0.0  # a gap often means a new song, so check straight away
                    self._handle_no_music_detected()
            except RecordingError as e:
                self._handle_microphone_unavailable(e)
            except Exception as e:
                self._logger.error(f"Error occurred: {e}")
                self._logger.error(traceback.format_exc())
                time.sleep(NowPlaying.ERROR_PAUSE_SECONDS)

    def _handle_microphone_unavailable(self, error: Exception) -> None:
        """Keep the weather screen going while we wait for the microphone to come back."""
        self._microphone_retry_seconds = min(
            NowPlaying.MAX_MICROPHONE_RETRY_SECONDS,
            max(NowPlaying.MIN_MICROPHONE_RETRY_SECONDS, self._microphone_retry_seconds * 2),
        )
        self._logger.warning("Microphone unavailable, retrying in %ss: %s", self._microphone_retry_seconds, error)
        self._next_song_check = 0.0
        try:
            self._handle_no_music_detected()
        except Exception as e:
            self._logger.warning(f"Screensaver update failed while microphone is unavailable: {e}")
        time.sleep(self._microphone_retry_seconds)
        self._audio_recording_service.reconnect()

    # --- Audio pipeline ---
    def _record_audio_and_detect_music(self) -> Tuple[np.ndarray, bool]:
        audio = self._audio_recording_service.record(
            duration=self._audio_recording_duration
        )
        resampled_audio = AudioProcessingUtils.resample(
            audio,
            source_sampling_rate=NowPlaying.AUDIO_DEVICE_SAMPLING_RATE,
            target_sampling_rate=NowPlaying.SUPPORTED_SAMPLING_RATE_BY_MUSIC_DETECTION_MODEL
        )
        is_music_detected = self._music_detection_service.is_music_detected(resampled_audio)
        return audio, is_music_detected

    def _handle_music_detected(self, audio: np.ndarray) -> None:
        self._state_manager.update_last_music_detected_time()
        is_playing = self._state_manager.get_state().current == DisplayState.PLAYING
        if is_playing and time.monotonic() < self._next_song_check:
            return

        song_info = self._trigger_song_identify(audio)
        if song_info:
            self._identify_misses = 0
            self._next_song_check = time.monotonic() + self._song_recheck_seconds
            if not is_playing or self._state_manager.music_still_playing_but_different_song_identified(song_info.title):
                self._set_playing_state_and_update_display(song_info)
            return

        self._identify_misses += 1
        if is_playing and self._identify_misses < NowPlaying.MAX_IDENTIFY_MISSES:
            self._logger.info(
                "Song lookup missed (%s of %s); keeping the current song on screen.",
                self._identify_misses,
                NowPlaying.MAX_IDENTIFY_MISSES,
            )
        else:
            # Music is present but no match; show weather/screensaver immediately instead of staying blank
            try:
                fallback_path = None
                show_dot = self._should_show_ai_dot()
                if self._ai_bg_fallback_mode:
                    try:
                        fallback_path = self._ai_bg.get_fallback_path()
                    except Exception as e:
                        self._logger.warning(f"Failed to get AI fallback path: {e}")
                        fallback_path = None

                # Avoid re-rendering every loop once we're already in screensaver
                if self._state_manager.get_state().current != DisplayState.SCREENSAVER:
                    weather_info = self._weather_service.get_weather_info()
                    self._set_screensaver_state_and_update_display(
                        weather_info,
                        show_ai_dot=show_dot,
                        fallback_image_path=fallback_path,
                    )
            except Exception as e:
                self._logger.warning(f"Screensaver fallback after identify miss failed: {e}")

    def _trigger_song_identify(self, audio: np.ndarray) -> SongInfo:
        int16_audio = AudioProcessingUtils.float32_to_int16(audio)
        wav_audio = AudioProcessingUtils.to_wav(
            int16_audio,
            sampling_rate=NowPlaying.AUDIO_DEVICE_SAMPLING_RATE
        )
        # Use the synchronous wrapper to call the async identify implementation
        return self._song_identify_service.identify_sync(wav_audio)

    def _set_playing_state_and_update_display(self, song_info: SongInfo) -> None:
        self._refresh_toggle_state_if_changed()
        with self._display_lock:
            if self._state_manager.should_clean_display():
                self._clean_display_and_set_clean_state()
            self._current_song = song_info
            self._state_manager.set_playing_state(song_info.title, song_info.artist)
            self._display_service.update_display_to_playing(song_info)
            self._state_manager.increase_image_counter()

    def _should_show_ai_dot(self) -> bool:
        # Only show the red indicator when AI generation is disabled in admin settings.
        return not self._openai_enabled

    # --- No music -> screensaver/weather ---
    def _handle_no_music_detected(self) -> None:
        """
        When no music is detected:
        1) If the AI background image is due for a refresh, queue it. It is generated in the
           background, so listening continues, and shown when ready.
        2) If screensaver should be shown/updated (first time or stale), fetch weather and render.
        """
        # (1) Optionally generate a fresh AI background image (if not forcing fallback).
        if not self._ai_bg_fallback_mode:
            if self._ai_bg.needs_refresh() and not self._background_refresh_in_progress():
                self._queue_background_refresh("no_music")
        else:
            self._logger.info("AI background generation is currently forced off; using fallbacks.")

        # (2) Decide whether to (re)render screensaver with up-to-date weather info
        if (
            self._state_manager.get_state().current != DisplayState.SCREENSAVER
            and self._state_manager.no_music_detected_for_more_than_a_minute()
        ) or (
            # If a new image is on its way, let that redraw update the weather too
            not self._background_refresh_in_progress()
            and self._state_manager.screensaver_still_up_but_weather_info_outdated()
        ):
            weather_info = self._weather_service.get_weather_info()
            # Determine whether to force a time-relevant fallback image and show the indicator dot
            fallback_path = None
            show_dot = self._should_show_ai_dot()
            self._logger.info(
                "AI fallback mode=%s, openai_enabled=%s, show_dot=%s",
                self._ai_bg_fallback_mode,
                self._openai_enabled,
                show_dot,
            )
            try:
                if self._ai_bg_fallback_mode:
                    fallback_path = self._ai_bg.get_fallback_path()
                    self._logger.info(f"AI fallback path: {fallback_path}")
            except Exception as e:
                self._logger.warning(f"Failed to get AI fallback path: {e}")
                fallback_path = None
            self._set_screensaver_state_and_update_display(weather_info, show_ai_dot=show_dot, fallback_image_path=fallback_path)

    def _set_screensaver_state_and_update_display(self, weather_info: WeatherInfo, show_ai_dot: bool = False, fallback_image_path: Optional[str] = None) -> None:
        self._refresh_toggle_state_if_changed()
        with self._display_lock:
            if self._state_manager.should_clean_display():
                self._clean_display_and_set_clean_state()
            self._state_manager.set_screensaver_state(weather_info)
            # Pass through whether to render the small red dot and an optional fallback image override
            self._logger.info(f"Updating screensaver display: show_ai_dot={show_ai_dot}, fallback_image_path={fallback_image_path}")
            self._display_service.update_display_to_screensaver(weather_info, show_ai_dot=show_ai_dot, fallback_image_path=fallback_image_path)
            self._state_manager.increase_image_counter()

    def _redraw_current_display(self) -> None:
        with self._display_lock:
            self._redraw_current_display_locked()

    def _redraw_current_display_locked(self) -> None:
        try:
            current_state = self._state_manager.get_state().current
            if current_state == DisplayState.PLAYING and self._current_song:
                self._display_service.update_display_to_playing(self._current_song)
            elif current_state == DisplayState.SCREENSAVER:
                weather_info = self._weather_service.get_weather_info()
                fallback_path = None
                show_dot = self._should_show_ai_dot()
                try:
                    if self._ai_bg_fallback_mode:
                        fallback_path = self._ai_bg.get_fallback_path()
                except Exception:
                    fallback_path = None
                self._display_service.update_display_to_screensaver(
                    weather_info, show_ai_dot=show_dot, fallback_image_path=fallback_path
                )
        except Exception as e:
            self._logger.warning(f"Redraw after toggle_state change failed: {e}")

    # --- Buttons & housekeeping ---
    @staticmethod
    def _handle_exit(_sig, _frame):
        sys.exit(0)

    def _clean_display_and_set_clean_state(self) -> None:
        with self._display_lock:
            self._display_service.clean_display()
            self._state_manager.set_clean_state()

    def _setup_buttons(self) -> None:
        chip = gpiodevice.find_chip_by_platform()
        self.OFFSETS = [chip.line_offset_from_id(id) for id in NowPlaying.BUTTONS]
        line_config = dict.fromkeys(self.OFFSETS, NowPlaying.INPUT)
        self.request = chip.request_lines(consumer="inky7-buttons", config=line_config)

    def _start_button_listener(self) -> None:
        def listen():
            while True:
                for event in self.request.read_edge_events():
                    index = self.OFFSETS.index(event.line_offset)
                    button_label = NowPlaying.LABELS[index]
                    self._logger.debug(f"Button {button_label} pressed")
                    if button_label == "A":
                        self._handle_button_a()
                    elif button_label == "B":
                        self._handle_button_b()
                    elif button_label == "C":
                        self._handle_button_c()

        threading.Thread(target=listen, daemon=True).start()

    def _start_toggle_state_watcher(self) -> None:
        def watch():
            last = self._toggle_state_version
            while True:
                time.sleep(0.5)
                try:
                    current = self._get_toggle_state_version()
                    if current is not None and current != last:
                        self._logger.info("Toggle state change detected; applying immediately")
                        self._load_toggle_state_from_store()
                        last = current
                        self._toggle_state_version = current
                        if not self._ai_bg_fallback_mode:
                            self._queue_background_refresh("toggle_watcher")
                        self._redraw_current_display()
                except Exception as e:
                    self._logger.warning(f"Toggle state watcher error: {e}")

        threading.Thread(target=watch, daemon=True).start()

    def _start_config_watcher(self) -> None:
        def watch():
            last = self._config_version
            while True:
                time.sleep(0.5)
                try:
                    current = self._get_config_version()
                    if current is not None and current != last:
                        self._logger.info("Config change detected; applying display updates")
                        self._apply_runtime_config_updates()
                        last = current
                        self._config_version = current
                        self._redraw_current_display()
                except Exception as e:
                    self._logger.warning(f"Config watcher error: {e}")

        threading.Thread(target=watch, daemon=True).start()

    def _handle_button_a(self) -> None:
        """Toggle music detection/lookup pipeline on or off."""
        try:
            prev = bool(self._music_detection_enabled)
            self._music_detection_enabled = not prev
            try:
                self._save_toggle_state_to_store()
            except Exception as e:
                self._logger.warning(f"Failed to persist music detection toggle: {e}")

            self._logger.info(
                "Music detection/lookup changed: %s -> %s",
                prev,
                self._music_detection_enabled,
            )

            if not self._music_detection_enabled:
                self._handle_no_music_detected()
        except Exception as e:
            self._logger.error(f"Error toggling music detection/lookup mode: {e}")
            self._logger.error(traceback.format_exc())

    def _handle_button_b(self) -> None:
        """Toggle AI background generation fallback mode (force using time-relevant fallbacks).

        When enabled we skip generation and use the configured time-relevant fallback image.
        A small red dot will be shown on the screensaver when the fallback image is available.
        """
        try:
            if not self._openai_enabled:
                self._ai_bg_fallback_mode = True
                try:
                    self._save_toggle_state_to_store()
                except Exception as e:
                    self._logger.warning(f"Failed to persist toggle state: {e}")

                self._logger.info(
                    "AI background generation is disabled via admin portal; forcing fallback mode on."
                )

                if (
                    self._state_manager.get_state().current == DisplayState.SCREENSAVER
                    or self._state_manager.no_music_detected_for_more_than_a_minute()
                ):
                    weather_info = self._weather_service.get_weather_info()
                    fallback_path = None
                    show_dot = self._should_show_ai_dot()
                    try:
                        fallback_path = self._ai_bg.get_fallback_path()
                    except Exception:
                        fallback_path = None
                    self._set_screensaver_state_and_update_display(
                        weather_info,
                        show_ai_dot=show_dot,
                        fallback_image_path=fallback_path,
                    )
                return

            prev = bool(self._ai_bg_fallback_mode)
            self._ai_bg_fallback_mode = not prev
            try:
                self._save_toggle_state_to_store()
            except Exception as e:
                self._logger.warning(f"Failed to persist toggle state: {e}")

            self._logger.info(f"AI background fallback mode changed: {prev} -> {self._ai_bg_fallback_mode}")

            # If generation was re-enabled (toggle turned OFF), attempt an immediate background refresh in worker thread
            if not self._ai_bg_fallback_mode:
                self._queue_background_refresh("button_b_toggle")

            # Immediately update screensaver to reflect the new mode (if screensaver active or eligible)
            if (
                self._state_manager.get_state().current == DisplayState.SCREENSAVER
                or self._state_manager.no_music_detected_for_more_than_a_minute()
            ):
                weather_info = self._weather_service.get_weather_info()
                # Decide fallback path and dot visibility
                fallback_path = None
                show_dot = self._should_show_ai_dot()
                try:
                    if self._ai_bg_fallback_mode:
                        fallback_path = self._ai_bg.get_fallback_path()
                except Exception:
                    fallback_path = None

                # Update display immediately
                self._set_screensaver_state_and_update_display(weather_info, show_ai_dot=show_dot, fallback_image_path=fallback_path)
        except Exception as e:
            self._logger.error(f"Error toggling AI background fallback mode: {e}")
            self._logger.error(traceback.format_exc())

    def _handle_button_c(self) -> None:
        """Cycle through all combinations of orientation (portrait/landscape) and rotation (true/false)."""
        try:
            # Determine current rotation state
            current_rotation = (
                (self._portrait_rotate_degrees == 270) if self._orientation == "portrait"
                else (self._landscape_rotate_degrees == 180)
            )
            
            # Cycle through states: portrait/false -> portrait/true -> landscape/false -> landscape/true -> back to start
            if self._orientation == "portrait" and not current_rotation:
                # State 1 -> 2: Portrait rotation False (90°) to True (270°)
                self._portrait_rotate_degrees = 270
                next_state = "portrait (rotated 270°)"
            elif self._orientation == "portrait" and current_rotation:
                # State 2 -> 3: Portrait rotation True to Landscape rotation False (0°)
                self._orientation = "landscape"
                self._landscape_rotate_degrees = 0
                next_state = "landscape (rotated 0°)"
            elif self._orientation == "landscape" and not current_rotation:
                # State 3 -> 4: Landscape rotation False to True (180°)
                self._landscape_rotate_degrees = 180
                next_state = "landscape (rotated 180°)"
            else:
                # State 4 -> 1: Landscape rotation True to Portrait rotation False (90°)
                self._orientation = "portrait"
                self._portrait_rotate_degrees = 90
                next_state = "portrait (rotated 90°)"

            # Update the display service with the new orientation and rotation settings
            self._display_service.set_orientation(
                self._orientation,
                portrait_rotate_degrees=self._portrait_rotate_degrees,
                landscape_rotate_degrees=self._landscape_rotate_degrees,
            )
            
            # Persist the new orientation and rotation
            try:
                self._save_toggle_state_to_store()
            except Exception as e:
                self._logger.warning(f"Failed to persist orientation change: {e}")
            
            self._logger.info(f"Display orientation/rotation changed to: {next_state}")
            
            # Redraw the current display with the new orientation
            self._redraw_current_display()
        except Exception as e:
            self._logger.error(f"Error toggling orientation: {e}")
            self._logger.error(traceback.format_exc())

    def _ensure_toggle_state_exists(self) -> None:
        """Create toggle state defaults in the database if the row does not exist yet."""
        try:
            self._settings_store.load_toggle_state()
        except Exception as e:
            self._logger.warning(f"Failed to initialize default toggle state: {e}")

    def _get_toggle_state_version(self) -> Optional[str]:
        try:
            return self._settings_store.toggle_state_version()
        except Exception:
            return None

    def _get_config_version(self) -> Optional[str]:
        try:
            return self._settings_store.config_version()
        except Exception:
            return None

    def _refresh_toggle_state_if_changed(self) -> None:
        """Reload toggle state if it changed since last load/save."""
        try:
            current_version = self._get_toggle_state_version()
            if current_version is not None and current_version != self._toggle_state_version:
                self._logger.info("Toggle state changed; reloading")
                self._load_toggle_state_from_store()
                self._toggle_state_version = current_version
        except Exception as e:
            self._logger.warning(f"Toggle state refresh error: {e}")

    def _refresh_config_if_changed(self) -> None:
        try:
            current_version = self._get_config_version()
            if current_version is not None and current_version != self._config_version:
                self._logger.info("Config changed; reloading display settings")
                self._apply_runtime_config_updates()
                self._config_version = current_version
        except Exception as e:
            self._logger.warning(f"Config refresh error: {e}")

    def _read_song_recheck_seconds(self) -> int:
        cfg_audio = self._config.get("audio", {}) if isinstance(self._config.get("audio", {}), dict) else {}
        try:
            return max(0, int(cfg_audio.get("song_recheck_seconds", NowPlaying.DEFAULT_SONG_RECHECK_SECONDS)))
        except (ValueError, TypeError):
            return NowPlaying.DEFAULT_SONG_RECHECK_SECONDS

    def _apply_ai_and_weather_settings(self, previous_config: dict) -> None:
        if self._config.get("weather") != previous_config.get("weather"):
            self._weather_service.reload_settings()

        ai_sections = ("openai", "weather", "image", "lighting", "display")
        if all(self._config.get(name) == previous_config.get(name) for name in ai_sections):
            return
        updated = AIBackgroundService()
        updated.inherit_refresh_state(self._ai_bg)
        self._ai_bg = updated
        self._logger.info("Applied updated AI image and weather settings")
        if not self._ai_bg_fallback_mode and updated.needs_refresh():
            self._queue_background_refresh("settings_changed")

    def _apply_runtime_config_updates(self) -> None:
        # Called by both the main loop and the config watcher
        with self._config_lock:
            self._apply_runtime_config_updates_locked()

    def _apply_runtime_config_updates_locked(self) -> None:
        try:
            previous_config = copy.deepcopy(self._config)
            self._config = Config().get_config()
            self._display_service.reload_display_settings()

            cfg_audio = self._config.get("audio", {}) if isinstance(self._config.get("audio", {}), dict) else {}
            try:
                updated_duration = int(
                    cfg_audio.get(
                        "recording_duration_seconds",
                        NowPlaying.DEFAULT_AUDIO_RECORDING_DURATION_IN_SECONDS,
                    )
                )
            except (ValueError, TypeError):
                updated_duration = NowPlaying.DEFAULT_AUDIO_RECORDING_DURATION_IN_SECONDS

            if 0 < updated_duration <= 30 and updated_duration != self._audio_recording_duration:
                self._logger.info(
                    "Applied updated audio recording duration: %s -> %s",
                    self._audio_recording_duration,
                    updated_duration,
                )
                self._audio_recording_duration = updated_duration

            self._song_recheck_seconds = self._read_song_recheck_seconds()
            self._apply_ai_and_weather_settings(previous_config)

            self._logger.info("Applied runtime display settings update from config store")
        except Exception as e:
            self._logger.warning(f"Failed applying runtime config updates: {e}")

    def _decode_rotation_value(self, raw_value: object, orientation: str, default_degrees: int) -> int:
        if isinstance(raw_value, bool):
            return 270 if (raw_value and orientation == "portrait") else (
                90 if orientation == "portrait" else (180 if raw_value else 0)
            )
        try:
            return int(raw_value)
        except Exception:
            return default_degrees

    def _load_toggle_state_from_store(self) -> None:
        try:
            data = self._settings_store.load_toggle_state()
            self._openai_enabled = bool(data.get('openai_enabled', True))
            manual_fallback_mode = bool(data.get('ai_bg_fallback_mode', False))
            # Admin openai_enabled=False must always force runtime fallback behavior.
            self._ai_bg_fallback_mode = (not self._openai_enabled) or manual_fallback_mode
            self._music_detection_enabled = bool(data.get('music_detection_enabled', True))
            self._orientation = (data.get('orientation') or self._orientation).lower()

            # Consolidated rotation structure: a single bool or legacy per-orientation values.
            # Booleans: portrait True/False -> 90/270; landscape True/False -> 0/180.
            rotation_raw = data.get('rotation')

            if isinstance(rotation_raw, bool):
                self._portrait_rotate_degrees = self._decode_rotation_value(rotation_raw, 'portrait', self._portrait_rotate_degrees)
                self._landscape_rotate_degrees = self._decode_rotation_value(rotation_raw, 'landscape', self._landscape_rotate_degrees)
            else:
                portrait_raw = rotation_raw.get('portrait') if isinstance(rotation_raw, dict) else rotation_raw
                landscape_raw = rotation_raw.get('landscape') if isinstance(rotation_raw, dict) else rotation_raw

                self._portrait_rotate_degrees = self._decode_rotation_value(
                    portrait_raw if portrait_raw is not None else data.get('portrait_rotate_degrees'),
                    'portrait',
                    self._portrait_rotate_degrees,
                )
                self._landscape_rotate_degrees = self._decode_rotation_value(
                    landscape_raw if landscape_raw is not None else data.get('landscape_rotate_degrees'),
                    'landscape',
                    self._landscape_rotate_degrees,
                )

            self._display_service.set_orientation(
                self._orientation,
                portrait_rotate_degrees=self._portrait_rotate_degrees,
                landscape_rotate_degrees=self._landscape_rotate_degrees,
            )
            self._logger.info("Loaded toggle state from database: openai_enabled=%s", self._openai_enabled)
            self._logger.info(
                "Loaded toggle state from database: ai_bg_fallback_mode=%s (manual=%s, effective=%s)",
                manual_fallback_mode,
                manual_fallback_mode,
                self._ai_bg_fallback_mode,
            )
            self._logger.info("Loaded toggle state from database: music_detection_enabled=%s", self._music_detection_enabled)
            self._logger.info(
                "Loaded display orientation=%s, portrait_rotate=%s, landscape_rotate=%s",
                self._orientation,
                self._portrait_rotate_degrees,
                self._landscape_rotate_degrees,
            )
        except Exception as e:
            self._logger.warning(f"Failed to load toggle state from database: {e}")

    def _encode_rotation_bool(self, p_deg: int, l_deg: int) -> bool:
        p_bool = True if p_deg == 270 else False if p_deg == 0 else None
        l_bool = True if l_deg == 180 else False if l_deg == 0 else None
        if p_bool is not None and l_bool is not None and p_bool == l_bool:
            return p_bool
        if p_bool is not None:
            return p_bool
        if l_bool is not None:
            return l_bool
        return True

    def _save_toggle_state_to_store(self) -> None:
        try:
            self._settings_store.save_toggle_state(
                {
                    'ai_bg_fallback_mode': bool(self._ai_bg_fallback_mode),
                    'music_detection_enabled': bool(self._music_detection_enabled),
                    'orientation': self._orientation,
                    'rotation': self._encode_rotation_bool(self._portrait_rotate_degrees, self._landscape_rotate_degrees),
                }
            )
            self._toggle_state_version = self._get_toggle_state_version()
            self._logger.debug(
                "Persisted toggle state to database: ai_bg_fallback_mode=%s, music_detection_enabled=%s",
                self._ai_bg_fallback_mode,
                self._music_detection_enabled,
            )
        except Exception as e:
            self._logger.warning(f"Failed to persist toggle state to database: {e}")


if __name__ == "__main__":
    service = NowPlaying()
    service.run()