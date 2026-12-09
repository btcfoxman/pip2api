"""Trusted input facts from media already staged for this generation.

Never downloads a URL and never treats caller-declared seconds as evidence.
The record belongs in the existing private task JSON, not the native request.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import time

_PROBE_SLOTS = threading.BoundedSemaphore(2)


def positive_seconds(value):
    if isinstance(value, bool) or value is None:
        return None
    try:
        seconds = float(value)
    except (ValueError, TypeError, OverflowError):
        return None
    return seconds if math.isfinite(seconds) and 0 < seconds <= 3600 else None


def _probe(path, *, pass_fds=()):
    if not _PROBE_SLOTS.acquire(timeout=5):
        return None
    try:
        kwargs = {"pass_fds": pass_fds} if pass_fds else {}
        result = subprocess.run([
            "ffprobe", "-v", "error", "-protocol_whitelist", "file",
            "-select_streams", "v:0", "-show_entries", "format=duration:stream=codec_type",
            "-of", "json", str(path),
        ], capture_output=True, text=True, timeout=20, **kwargs)
        if result.returncode:
            return None
        value = json.loads(result.stdout)
        if not any(row.get("codec_type") == "video" for row in value.get("streams", [])):
            return None
        return positive_seconds(value.get("format", {}).get("duration"))
    except (OSError, ValueError, TypeError, subprocess.SubprocessError):
        return None
    finally:
        _PROBE_SLOTS.release()


def probe_path(path):
    """Probe a local file, including MP4s whose moov atom is at the end."""
    try:
        path = Path(path)
        return _probe(path.resolve()) if path.is_file() else None
    except (OSError, ValueError, TypeError):
        return None


def probe_stream(stream):
    """Reuse an anonymous staged file on Linux without making a media copy."""
    try:
        stream.flush()
        if os.name == "posix":
            descriptor = stream.fileno()
            return _probe(f"/proc/self/fd/{descriptor}", pass_fds=(descriptor,))
        position = stream.tell()
        try:
            stream.seek(0)
            return probe_bytes(stream.read())
        finally:
            stream.seek(position)
    except (OSError, ValueError, TypeError):
        return None


def probe_bytes(data, filename="reference.mp4"):
    """Stage existing bytes only; no second network request."""
    try:
        with tempfile.TemporaryDirectory(prefix="reference-duration-") as directory:
            path = Path(directory) / ("media" + (Path(filename).suffix or ".bin"))
            path.write_bytes(data)
            return probe_path(path)
    except (OSError, ValueError, TypeError):
        return None


def cached_bytes_duration(data, filename, directory, *, measure=probe_bytes):
    if directory is None:
        return measure(data, filename)
    digest = hashlib.sha256(data).hexdigest()
    target = Path(directory) / (digest + ".json")
    try:
        cached = json.loads(target.read_text(encoding="utf-8"))
        if cached.get("sha256") == digest and cached.get("bytes") == len(data):
            seconds = positive_seconds(cached.get("duration_seconds"))
            if seconds is not None:
                return seconds
    except (OSError, ValueError, TypeError, AttributeError):
        pass
    seconds = measure(data, filename)
    if seconds is not None:
        temporary = None
        try:
            target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=target.parent,
                                             prefix=digest, suffix=".tmp", delete=False) as stream:
                temporary = Path(stream.name)
                json.dump({"sha256": digest, "bytes": len(data), "duration_seconds": seconds,
                           "verified_at": time.time()}, stream)
            temporary.replace(target)
        except OSError:
            pass  # Cache failure must not discard the measured task fact.
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
    return seconds


def usage_record(durations, *, expected_count=None, hashes=None):
    values = list(durations)
    if expected_count is not None and len(values) != expected_count:
        return None
    seconds = [positive_seconds(value) for value in values]
    if any(value is None for value in seconds):
        return None
    total = round(math.fsum(seconds), 6)
    if total > 3600:
        return None
    hashes = list(hashes or [])
    videos = [{"duration_seconds": value,
               **({"sha256": hashes[index]} if index < len(hashes) and hashes[index] else {})}
              for index, value in enumerate(seconds)]
    return {"version": 1, "verified_at": time.time(), "videos": videos,
            "billing_usage": {"version": 1, "input_video_seconds": total,
                              "input_video_seconds_source": "verified" if values else "none"}}


def public_usage(record, status):
    if status != "succeeded" or not isinstance(record, dict) or record.get("version") != 1:
        return None
    videos = record.get("videos")
    if not isinstance(videos, list) or not all(isinstance(row, dict) for row in videos):
        return None
    verified = usage_record([row.get("duration_seconds") for row in videos])
    if not verified or verified["billing_usage"] != record.get("billing_usage"):
        return None
    return dict(verified["billing_usage"])
