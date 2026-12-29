import csv
import logging

import numpy as np
from tflite_runtime.interpreter import Interpreter
from typing import List, Tuple, Final

from logger import Logger


class MusicDetectionService:
    SAMPLING_RATE: Final[int] = 16000
    CLASS_MAP_PATH: Final[str] = 'src/ml-model/yamnet_class_map.csv'
    MODEL_PATH: Final[str] = 'src/ml-model/1.tflite'
    CONFIDENCE_THRESHOLD: Final[float] = 0.2
    # Vocals that can outrank "Music" on loud or vocal-led tracks
    VOCAL_CLASSES: Final[frozenset] = frozenset({
        'Shout', 'Bellow', 'Yell', 'Screaming', 'Singing', 'Choir', 'Yodeling', 'Chant', 'Mantra',
        'Child singing', 'Synthetic singing', 'Rapping', 'Humming', 'Groan', 'Grunt',
    })
    # Listed among the instruments, but just as likely to be everyday sounds
    NOT_MUSIC_CLASSES: Final[frozenset] = frozenset({
        'Bell', 'Church bell', 'Jingle bell', 'Bicycle bell', 'Tuning fork', 'Chime', 'Wind chime',
        'Change ringing (campanology)',
    })

    def __init__(self, audio_duration_in_seconds: int) -> None:
        self._logger: logging.Logger = Logger().get_logger()
        self._audio_duration_in_seconds: int = audio_duration_in_seconds

        self._interpreter: Interpreter = Interpreter(MusicDetectionService.MODEL_PATH)
        self._configure_interpreter()

        self._class_names: List[str] = self._load_class_names()
        self._group_classes()

    def _configure_interpreter(self) -> None:
        self.input_details = self._interpreter.get_input_details()
        self.output_details = self._interpreter.get_output_details()

        self.waveform_input_index = self.input_details[0]['index']
        self.scores_output_index = self.output_details[0]['index']

        self._resize_input(self._audio_duration_in_seconds * MusicDetectionService.SAMPLING_RATE)

    def _resize_input(self, sample_count: int) -> None:
        """Match the model's input to the recording length, which can change at runtime."""
        self._interpreter.resize_tensor_input(self.waveform_input_index, [sample_count], strict=True)
        self._interpreter.allocate_tensors()
        self._input_sample_count: int = sample_count

    def _group_classes(self) -> None:
        """
        Work out which model classes count as music. In the class map, instruments and
        genres sit together, running from "Music" to "Scary music".
        """
        names = self._class_names
        self._music_score_indexes: List[int] = []
        self._music_top_classes: frozenset = frozenset()
        if not names:
            return
        music, first_genre, last_genre = (names.index(n) for n in ('Music', 'Pop music', 'Scary music'))
        self._music_score_indexes = [music, *range(first_genre, last_genre + 1)]
        self._music_top_classes = (
            frozenset(names[music:last_genre + 1]) - self.NOT_MUSIC_CLASSES
        ) | self.VOCAL_CLASSES

    def _load_class_names(self) -> List[str]:
        try:
            with open(MusicDetectionService.CLASS_MAP_PATH, 'r') as csv_file:
                class_map_csv = csv.reader(csv_file)
                next(class_map_csv)  # Skip header row
                return [row[2] for row in class_map_csv]  # Only display_name column
        except FileNotFoundError:
            self._logger.error(f"Class map file not found at {MusicDetectionService.CLASS_MAP_PATH}")
            return []

    def _get_music_score(self, scores: np.ndarray) -> Tuple[str, float]:
        """Returns the top class, and the best score among "Music" and the genres."""
        mean_scores = scores.mean(axis=0)
        top_class = self._class_names[mean_scores.argmax()]
        return top_class, float(mean_scores[self._music_score_indexes].max())

    def is_music_detected(self, waveform: np.ndarray) -> bool:
        if not self._class_names:
            self._logger.error("Class names are not loaded. Cannot perform detection.")
            return False

        if len(waveform) != self._input_sample_count:
            self._resize_input(len(waveform))
        self._interpreter.set_tensor(self.waveform_input_index, waveform)
        self._interpreter.invoke()

        scores = self._interpreter.get_tensor(self.scores_output_index)

        # Speech on top never counts, so talking over quiet background music isn't looked up
        top_class, confidence = self._get_music_score(scores)

        if top_class in self._music_top_classes and confidence > MusicDetectionService.CONFIDENCE_THRESHOLD:
            self._logger.info(f"Music detected with confidence: {confidence:.2f} (top class: {top_class})")
            return True

        self._logger.debug("No music detected.")
        return False
