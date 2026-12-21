"""Append-only daily files for records that would be costly to rewrite at every save.

One file per series and UTC day under ``.storage``. Each line is a small compressed batch of
records (base64 of zlib of a JSON list), so a save only adds what is new and the work is
done in short steps that never hold up the rest of Home Assistant for long. A line cut
short by a crash, or damaged since, is passed over on its own: every batch starts on a new
line, so the ones after it still read.

Everything here blocks: call it in the executor.
"""

import base64
import json
import os
import zlib
from datetime import datetime, timezone
from pathlib import Path

BATCH = 100


def storage_root(hass):
    return Path(hass.config.path(".storage"))


def file_stamp(path):
    """What tells one version of a file from the next, or None when there is no file."""
    try:
        found = os.stat(path)
    except FileNotFoundError:
        return None
    return [found.st_mtime_ns, found.st_size]


def _day(stamp):
    return datetime.fromtimestamp(stamp, timezone.utc).date().isoformat()


def _encode(records):
    raw = json.dumps(records, separators=(",", ":"), allow_nan=False).encode()
    return base64.b64encode(zlib.compress(raw, 3))


class Segments:
    def __init__(self, hass, name):
        self.directory = storage_root(hass) / name

    def _files(self, series):
        """``(day, path)`` of the series, oldest first."""
        found = self.directory.glob(f"{series}-????-??-??.log")
        return sorted((path.stem[len(series) + 1 :], path) for path in found)

    def append(self, series, records):
        """Add records (dictionaries with a ``time``) to the files of their days."""
        days = {}
        for record in records:
            days.setdefault(_day(record["time"]), []).append(record)
        if days:
            self.directory.mkdir(parents=True, exist_ok=True)
        for day, rows in sorted(days.items()):
            with open(self.directory / f"{series}-{day}.log", "ab") as file:
                for i in range(0, len(rows), BATCH):
                    file.write(b"\n" + _encode(rows[i : i + BATCH]) + b"\n")

    def read(self, series, validate):
        """``(records, unreadable)`` in the order written; ``validate`` raises on a bad one."""
        records, unreadable = [], 0
        for _, path in self._files(series):
            for line in path.read_bytes().split(b"\n"):
                if not line:
                    continue
                try:
                    batch = json.loads(zlib.decompress(base64.b64decode(line, validate=True)))
                    if not isinstance(batch, list):
                        raise ValueError("not a batch of records")
                except ValueError, zlib.error:
                    unreadable += 1
                    continue
                for record in batch:
                    try:
                        validate(record)
                    except ValueError, TypeError, KeyError, AttributeError:
                        unreadable += 1
                    else:
                        records.append(record)
        return records, unreadable

    def clean(self, series, oldest):
        """Delete the series' files for days wholly before ``oldest`` (epoch seconds)."""
        for day, path in self._files(series):
            if day < _day(oldest):
                path.unlink(missing_ok=True)

    def keep_only(self, *series):
        """Delete the files of every other series."""
        for path in self.directory.glob("*-????-??-??.log"):
            if path.stem[: -len("-0000-00-00")] not in series:
                path.unlink(missing_ok=True)
