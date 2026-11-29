"""Thin wrapper around ``makemkvcon`` in robot (``-r``) mode.

Robot-mode output reference: https://www.makemkv.com/developers/usage.txt
"""
from __future__ import annotations

import csv
import logging
import re
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from .process import run_streaming

log = logging.getLogger(__name__)

# TINFO / CINFO attribute ids (apdefs.h)
AP_NAME = 2
AP_CHAPTER_COUNT = 8
AP_DURATION = 9
AP_DISK_SIZE_BYTES = 11
AP_SEGMENTS_COUNT = 25
AP_SEGMENTS_MAP = 26
AP_OUTPUT_FILENAME = 27

# Messages that mean the rip is damaged (glitches, skipped frames, A/V jumps).
_READ_ERROR = re.compile(r"occurred while reading|hash check failed|read error|"
                         r"medium error|uncorrectable|scrambled sector", re.I)
_SYNC_ISSUE = re.compile(r"\bAV sync|synchroni[sz]ation|discontinuit", re.I)
MSG_READ_ERROR = 2003


class MakeMKVError(RuntimeError):
    pass


@dataclass
class Title:
    index: int
    name: str = ""
    duration: int = 0          # seconds
    size_bytes: int = 0
    chapters: int = 0
    output_file: str = ""
    segments: str = ""         # MakeMKV segment map, e.g. "1-24" or "7,3,12,1"

    @property
    def segments_in_order(self) -> bool:
        """True when the title plays its segments sequentially.

        Paramount/Disney/Lionsgate "structure protection" adds decoy titles
        of the same length as the movie whose segments are shuffled - ripping
        one of those gives a movie that jumps around and glitches.
        """
        nums = segment_numbers(self.segments)
        return all(b > a for a, b in zip(nums, nums[1:]))


@dataclass
class DiscInfo:
    name: str = ""
    titles: list[Title] = field(default_factory=list)

    def main_title(self) -> Title | None:
        """Pick the real feature, skipping decoy titles.

        Any title within ~3% of the longest one is a candidate; among those,
        prefer one whose segments play in order, then more chapters, then
        the longest / largest, then the lowest index.
        """
        if not self.titles:
            return None
        longest = max(t.duration for t in self.titles)
        slack = max(60, longest * 0.03)
        candidates = [t for t in self.titles if t.duration >= longest - slack]
        return max(candidates, key=lambda t: (t.segments_in_order, t.chapters,
                                              t.duration, t.size_bytes, -t.index))

    def decoy_count(self) -> int:
        """How many near-feature-length titles there are besides the main one."""
        main = self.main_title()
        if main is None:
            return 0
        slack = max(60, main.duration * 0.03)
        return sum(1 for t in self.titles
                   if t is not main and abs(t.duration - main.duration) <= slack)


@dataclass
class RipResult:
    files: list[Path]
    read_errors: int = 0
    sync_issues: int = 0
    problems: list[str] = field(default_factory=list)   # first few messages, for the log

    @property
    def damaged(self) -> bool:
        return self.read_errors > 0

    def summary(self) -> str:
        parts = []
        if self.read_errors:
            parts.append(f"{self.read_errors} disc read error(s)")
        if self.sync_issues:
            parts.append(f"{self.sync_issues} audio/video sync issue(s)")
        return ", ".join(parts)


@dataclass
class DriveEntry:
    index: int
    has_disc: bool
    drive_name: str
    disc_name: str
    device: str


def parse_fields(payload: str) -> list[str]:
    """Split a robot-mode payload (CSV with quoted strings)."""
    return next(csv.reader([payload], skipinitialspace=False), [])


def parse_duration(text: str) -> int:
    parts = [int(p) for p in text.split(":") if p.isdigit()]
    secs = 0
    for p in parts:
        secs = secs * 60 + p
    return secs


def segment_numbers(segment_map: str) -> list[int]:
    """``"1-3,7,5"`` -> ``[1, 2, 3, 7, 5]``."""
    nums: list[int] = []
    for part in segment_map.replace(" ", "").split(","):
        if not part:
            continue
        lo, _, hi = part.partition("-")
        try:
            a = int(lo)
            b = int(hi) if hi else a
        except ValueError:
            continue
        nums.extend(range(a, b + 1) if b >= a else [a, b])
    return nums


def parse_message_code(line: str) -> int | None:
    if not line.startswith("MSG:"):
        return None
    code = line[4:].split(",", 1)[0]
    return int(code) if code.isdigit() else None


def classify_message(line: str) -> str | None:
    """``"read"`` / ``"sync"`` for messages that mean a damaged rip, else None."""
    text = parse_message(line)
    if text is None:
        return None
    if parse_message_code(line) == MSG_READ_ERROR or _READ_ERROR.search(text):
        return "read"
    if _SYNC_ISSUE.search(text):
        return "sync"
    return None


def parse_progress(line: str) -> float | None:
    """``PRGV:current,total,max`` -> fraction 0..1 of the whole job."""
    if not line.startswith("PRGV:"):
        return None
    try:
        _cur, total, maximum = (int(x) for x in line[5:].split(","))
    except ValueError:
        return None
    return total / maximum if maximum else None


def parse_message(line: str) -> str | None:
    """``MSG:code,flags,count,"text",...`` -> text."""
    if not line.startswith("MSG:"):
        return None
    f = parse_fields(line[4:])
    return f[3] if len(f) > 3 else None


def parse_info(lines: list[str]) -> DiscInfo:
    info = DiscInfo()
    titles: dict[int, Title] = {}
    for line in lines:
        key, _, payload = line.partition(":")
        if key == "CINFO":
            f = parse_fields(payload)
            if len(f) >= 3 and f[0] == str(AP_NAME):
                info.name = f[2]
        elif key == "TINFO":
            f = parse_fields(payload)
            if len(f) < 4:
                continue
            try:
                tid, attr = int(f[0]), int(f[1])
            except ValueError:
                continue
            t = titles.setdefault(tid, Title(index=tid))
            value = f[3]
            if attr == AP_NAME:
                t.name = value
            elif attr == AP_DURATION:
                t.duration = parse_duration(value)
            elif attr == AP_DISK_SIZE_BYTES and value.isdigit():
                t.size_bytes = int(value)
            elif attr == AP_CHAPTER_COUNT and value.isdigit():
                t.chapters = int(value)
            elif attr == AP_OUTPUT_FILENAME:
                t.output_file = value
            elif attr == AP_SEGMENTS_MAP:
                t.segments = value
    info.titles = [titles[k] for k in sorted(titles)]
    return info


def parse_drives(lines: list[str]) -> list[DriveEntry]:
    drives = []
    for line in lines:
        if not line.startswith("DRV:"):
            continue
        f = parse_fields(line[4:])
        if len(f) < 7 or not f[4]:
            continue  # unused drive slot
        drives.append(DriveEntry(
            index=int(f[0]), has_disc=f[1] == "2", drive_name=f[4],
            disc_name=f[5], device=f[6],
        ))
    return drives


class MakeMKV:
    def __init__(self, exe: str, min_seconds: int = 1200):
        self.exe = exe
        self.min_seconds = max(0, int(min_seconds))

    def _base(self) -> list[str]:
        # No --cache: MakeMKV recommends 512 MB+ for DVD conversion, and a tiny cache
        # hurts reads from worn discs. Its default is sized automatically.
        return [self.exe, "-r", f"--minlength={self.min_seconds}"]

    def _collect(self, args: list[str], cancel: threading.Event | None,
                 on_line: Callable[[str], None] | None = None) -> tuple[int, list[str]]:
        lines: list[str] = []

        def handle(line: str) -> None:
            lines.append(line)
            msg = parse_message(line)
            if msg:
                log.debug("makemkv: %s", msg)
            if on_line:
                on_line(line)

        try:
            code = run_streaming(args, handle, cancel)
        except FileNotFoundError as exc:
            raise MakeMKVError(
                f"MakeMKV not found at '{self.exe}'. Install MakeMKV or fix the path in Settings."
            ) from exc
        return code, lines

    def source_for_drive(self, drive_letter: str,
                         cancel: threading.Event | None = None) -> str:
        """Map ``D:`` to MakeMKV's ``disc:N`` index (falls back to ``dev:D:``)."""
        letter = drive_letter.rstrip("\\/").upper()
        _code, lines = self._collect([self.exe, "-r", "--cache=1", "info", "disc:9999"], cancel)
        for d in parse_drives(lines):
            if d.device.rstrip("\\/").upper() == letter:
                return f"disc:{d.index}"
        return f"dev:{letter}"

    def info(self, source: str, cancel: threading.Event | None = None) -> DiscInfo:
        code, lines = self._collect([*self._base(), "info", source], cancel)
        info = parse_info(lines)
        if not info.titles:
            errors = [m for m in (parse_message(l) for l in lines) if m]
            detail = errors[-1] if errors else f"exit code {code}"
            raise MakeMKVError(f"MakeMKV found no titles longer than "
                               f"{self.min_seconds // 60} min ({detail})")
        return info

    def rip(self, source: str, title: int | str, out_dir: Path,
            on_progress: Callable[[float], None],
            on_status: Callable[[str], None],
            cancel: threading.Event | None = None) -> RipResult:
        out_dir.mkdir(parents=True, exist_ok=True)
        before = set(out_dir.glob("*.mkv"))
        messages: list[str] = []
        result = RipResult(files=[])

        def handle(line: str) -> None:
            frac = parse_progress(line)
            if frac is not None:
                on_progress(frac)
                return
            if line.startswith("PRGC:") or line.startswith("PRGT:"):
                f = parse_fields(line[5:])
                if len(f) >= 3:
                    on_status(f[2])
            msg = parse_message(line)
            if msg:
                messages.append(msg)
                kind = classify_message(line)
                if kind == "read":
                    result.read_errors += 1
                elif kind == "sync":
                    result.sync_issues += 1
                if kind:
                    if len(result.problems) < 20:
                        result.problems.append(msg)
                    log.warning("MakeMKV: %s", msg)

        args = [*self._base(), "--progress=-same", "mkv", source, str(title), str(out_dir)]
        code, _ = self._collect(args, cancel, handle)
        produced = sorted(set(out_dir.glob("*.mkv")) - before)
        if code != 0 or not produced:
            detail = messages[-1] if messages else f"exit code {code}"
            raise MakeMKVError(f"Rip failed: {detail}")
        result.files = produced
        return result
