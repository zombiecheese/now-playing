"""
Disk cache for AI-generated screensaver backgrounds.

Images are reused whenever the same weather/time-of-day combination comes around
again, so the image provider is only called for combinations not seen recently.

Each image is a file named "<weather>_<period>_<orientation>_<fingerprint>.png":
- mtime = when the image was generated (drives expiry)
- atime = when the image was last shown (drives eviction)
Both are set explicitly, so this also works on filesystems mounted with noatime.
"""

import datetime
import hashlib
import json
import logging
import os
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, Optional, Union

from PIL import Image

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
AI_IMAGE_CACHE_DIR = PROJECT_ROOT / "config" / "ai_image_cache"
DEFAULT_MAX_AGE_DAYS = 30
DEFAULT_MAX_IMAGES = 60

NEW_MOON_REFERENCE = datetime.datetime(2000, 1, 6, 18, 14, tzinfo=datetime.timezone.utc)
LUNAR_CYCLE_DAYS = 29.530588853


def moon_type(when: datetime.datetime) -> str:
    """
    Simplify the moon phase to "full", "half" or "none" (new moon / thin crescent).
    Each covers a third of the lunar cycle. `when` must be timezone-aware.
    """
    days = (when - NEW_MOON_REFERENCE).total_seconds() / 86400
    position = (days / LUNAR_CYCLE_DAYS) % 1.0  # 0 = new, 0.5 = full
    distance_from_new = min(position, 1.0 - position)
    if distance_from_new < 1 / 6:
        return "none"
    if distance_from_new < 1 / 3:
        return "half"
    return "full"


def weather_category(weather_payload: Optional[dict]) -> Optional[str]:
    """
    Collapse an OpenWeather response into a visually distinct weather category.
    Returns None when there is no usable condition code.
    See https://openweathermap.org/weather-conditions
    """
    try:
        code = int(weather_payload["weather"][0]["id"])  # type: ignore[index]
    except (KeyError, IndexError, TypeError, ValueError):
        return None

    if 200 <= code < 300:
        return "thunderstorm"
    if 300 <= code < 400 or code in (500, 520):
        return "light-rain"
    if code in (502, 503, 504, 522):
        return "heavy-rain"
    if code == 511 or 600 <= code < 700:
        return "snow"
    if 500 <= code < 600:
        return "rain"
    if code in (701, 741):
        return "fog"
    if code in (771, 781):
        return "windstorm"
    if 700 <= code < 800:
        return "haze"
    if code == 800:
        return "clear"
    if code in (801, 802):
        return "partly-cloudy"
    if code in (803, 804):
        return "overcast"
    return None


def write_image_atomic(destination: Union[str, Path], content: bytes) -> None:
    """Write via a temp file so a reader (or a power cut) never sees a partial image."""
    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(dir=destination.parent, suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(content)
        os.chmod(temp_name, 0o644)
        os.replace(temp_name, destination)
    except BaseException:
        Path(temp_name).unlink(missing_ok=True)
        raise


class AIImageCache:
    def __init__(
        self,
        logger: logging.Logger,
        enabled: bool = True,
        max_age_days: float = DEFAULT_MAX_AGE_DAYS,
        max_images: int = DEFAULT_MAX_IMAGES,
        cache_dir: Path = AI_IMAGE_CACHE_DIR,
    ) -> None:
        self._logger = logger
        self._max_age_seconds = max_age_days * 86400
        self._max_images = max_images
        self._dir = Path(cache_dir)
        self.enabled = enabled and max_age_days > 0 and max_images > 0

    @staticmethod
    def build_key(weather: str, period: str, orientation: str, settings: Dict[str, Any]) -> str:
        """`settings` holds everything else that changes the picture (style, model, location...)."""
        fingerprint = hashlib.sha256(json.dumps(settings, sort_keys=True, default=str).encode("utf-8")).hexdigest()[:12]
        return f"{weather}_{period}_{orientation}_{fingerprint}"

    def restore(self, key: str, output_path: str) -> bool:
        """Copy the cached image for `key` to `output_path`. Returns False on a miss."""
        if not self.enabled:
            return False
        cached = self._dir / f"{key}.png"
        try:
            created = cached.stat().st_mtime
        except OSError:
            return False

        try:
            if time.time() - created > self._max_age_seconds:
                self._logger.info("Cached AI background expired: %s", key)
                cached.unlink(missing_ok=True)
                return False
            if not self._is_valid_image(cached):
                self._logger.warning("Discarding unreadable cached AI background: %s", key)
                cached.unlink(missing_ok=True)
                return False
            write_image_atomic(output_path, cached.read_bytes())
            os.utime(cached, (time.time(), created))
            return True
        except OSError as e:
            self._logger.warning("Could not use cached AI background %s: %s", key, e)
            return False

    def store(self, key: str, image_path: str) -> None:
        """Save a freshly generated image. Never raises: caching must not break a good refresh."""
        if not self.enabled:
            return
        try:
            source = Path(image_path)
            if not self._is_valid_image(source):
                self._logger.warning("Not caching AI background %s: image is unreadable", key)
                return
            write_image_atomic(self._dir / f"{key}.png", source.read_bytes())
            self._prune()
            self._logger.info("Cached AI background: %s", key)
        except OSError as e:
            self._logger.warning("Could not cache AI background %s: %s", key, e)

    def _prune(self) -> None:
        """Delete expired images, then the least recently shown ones above the limit."""
        now = time.time()
        live = []
        for path in self._dir.glob("*.png"):
            stat = path.stat()
            if now - stat.st_mtime > self._max_age_seconds:
                path.unlink(missing_ok=True)
            else:
                live.append((stat.st_atime, path))
        live.sort(key=lambda item: item[0], reverse=True)
        for _, path in live[self._max_images:]:
            path.unlink(missing_ok=True)

    @staticmethod
    def _is_valid_image(path: Path) -> bool:
        try:
            with Image.open(path) as image:
                image.load()  # decodes fully, so truncated files are caught
            return True
        except Exception:
            return False


def cache_stats(cache_dir: Path = AI_IMAGE_CACHE_DIR) -> Dict[str, int]:
    count = size = 0
    for path in Path(cache_dir).glob("*.png"):
        try:
            size += path.stat().st_size
            count += 1
        except OSError:
            continue  # removed by the other service mid-scan
    return {"image_count": count, "size_bytes": size}


def clear_cache(cache_dir: Path = AI_IMAGE_CACHE_DIR) -> int:
    removed = 0
    for path in Path(cache_dir).glob("*.png"):
        path.unlink(missing_ok=True)
        removed += 1
    return removed
