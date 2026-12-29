"""
Stand-ins for the Pi hardware and online services, plus throwaway settings.
Import this before anything from src/.
"""

import os
import sys
import tempfile
import types
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

for name in ("gpiod", "gpiod.line", "gpiodevice", "inky", "inky.auto", "inky.inky_uc8159", "sounddevice", "tflite_runtime",
             "tflite_runtime.interpreter", "shazamio"):
    sys.modules[name] = mock.MagicMock(name=name)
if "openai" not in sys.modules:
    try:
        import openai  # noqa: F401
    except ImportError:
        sys.modules["openai"] = types.SimpleNamespace(OpenAI=mock.MagicMock())

# Keep the real settings, logs and images out of reach
SCRATCH = Path(tempfile.mkdtemp(prefix="now-playing-tests-"))
(SCRATCH / "log").mkdir()
os.chdir(SCRATCH)

import settings_store  # noqa: E402

settings_store.DATABASE_PATH = SCRATCH / "config" / "now_playing.db"
settings_store.LEGACY_CONFIG_PATH = SCRATCH / "missing.yaml"
settings_store.LEGACY_TOGGLE_STATE_PATH = SCRATCH / "missing.json"
settings_store.PROJECT_ROOT = SCRATCH

from logger import Logger  # noqa: E402

for handler in Logger().get_logger().handlers:
    handler.setLevel("CRITICAL")
