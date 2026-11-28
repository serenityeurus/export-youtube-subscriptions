"""Export YouTube subscriptions to musicians.md / youtubers.md.

Core logic lives here and is importable with the standard library only; the
Google client libraries are imported lazily inside the fetch/auth functions so
the pure parts (parse, classify, merge, write) can be tested offline without
any third-party packages installed.

The executable entry point is the ``export-youtube-subscriptions`` script next
to this module.
"""

from __future__ import annotations

import argparse
import datetime as _dt
import json
import os
import re
import shlex
import shutil
import sys
import tempfile
from dataclasses import dataclass, field
from typing import Callable, Dict, Iterable, List, NamedTuple, Optional, Sequence, Tuple, Union
from urllib.parse import unquote

SCOPES = ["https://www.googleapis.com/auth/youtube.readonly"]
# --auth-bind / EYS_AUTH_BIND: where the sign-in server listens. An IPv4
# address or a hostname (letters, digits, dots, dashes); the library's server
# is IPv4 only, so IPv6 literals (anything with ":") are refused.
DEFAULT_AUTH_BIND = "localhost"
_BIND_ADDR_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?")

MUSICIAN = "musician"
YOUTUBER = "youtuber"
CATEGORIES = (MUSICIAN, YOUTUBER)
FILENAMES = {MUSICIAN: "musicians.md", YOUTUBER: "youtubers.md"}
HEADERS = {MUSICIAN: "# Musicians", YOUTUBER: "# YouTubers"}
OVERRIDES_FILENAME = "overrides.txt"

CHANNEL_URL_PREFIX = "https://www.youtube.com/channel/"

# A channel line: URL, optional "# comment". Tolerates a list bullet,
# http/no-www/m., a trailing slash and a missing "#" so hand-edited lines are
# still recognised (and never duplicated); they are re-rendered canonically.
# A leading UTF-8 BOM is tolerated (Windows editors) and scheme/host match
# case-insensitively; the channel id itself is case-sensitive and kept verbatim.
# Not recognised (treated as plain text, so the channel would be re-added):
# Markdown links, @handle / /c/ URLs, and extra path segments like /videos.
_CHANNEL_LINE_RE = re.compile(
    r"^\ufeff?\s*(?:[-*+]\s+)?(?:(?i:https?)://)?(?:(?i:www|m)\.)?(?i:youtube\.com/channel)/"
    r"(?P<id>[A-Za-z0-9_-]+)/?(?:(?:\s*#|\s)\s?(?P<comment>.*?))?\s*$"
)
_MISSING_RE = re.compile(r"\s*\[missing since (?P<date>\d{4}-\d{2}-\d{2})\]\s*$")
_WS_RE = re.compile(r"\s+")


# --------------------------------------------------------------------------
# Data types
# --------------------------------------------------------------------------


@dataclass
class Channel:
    """A channel from the current subscription list."""

    id: str
    title: str
    topic_ids: List[str] = field(default_factory=list)
    topic_categories: List[str] = field(default_factory=list)


@dataclass
class ParsedLine:
    """A recognised channel line from an existing file."""

    id: str
    name: str
    missing_since: Optional[str]


@dataclass
class FileSummary:
    added: List[str] = field(default_factory=list)
    newly_missing: List[str] = field(default_factory=list)
    still_missing: List[str] = field(default_factory=list)
    restored: List[str] = field(default_factory=list)
    renamed: List[str] = field(default_factory=list)
    # Channels moved *into* this file by --apply-overrides. A moved channel is
    # counted here (total and every other list) and no longer in its old file.
    moved: List[str] = field(default_factory=list)
    total: int = 0

    def counts(self) -> Dict[str, int]:
        return {
            "channels": self.total,
            "added": len(self.added),
            "newly_missing": len(self.newly_missing),
            "still_missing": len(self.still_missing),
            "restored": len(self.restored),
            "renamed": len(self.renamed),
            "moved": len(self.moved),
        }


@dataclass
class MergeResult:
    contents: Dict[str, List[str]]  # category -> lines (no newline chars)
    summary: Dict[str, FileSummary]
    warnings: List[str]
    # --apply-overrides: (file it left, file it joins, rendered line) for every
    # moved line, in the order read, including a copy dropped as a duplicate.
    moves: List[Tuple[str, str, str]] = field(default_factory=list)


class EmptySubscriptionsError(RuntimeError):
    """Raised when the API returned nothing but the files list channels."""


class DropThreshold(NamedTuple):
    """The drop guard's limit: the larger of ``floor`` channels and ``percent``
    percent of the channels that were listed and not already marked missing."""

    floor: int
    percent: int

    def limit(self, active: int) -> int:
        """Most channels a run may newly mark missing out of ``active``.

        Integer maths on purpose: for whole channel counts
        ``n > active * percent / 100`` is the same as
        ``n > active * percent // 100``, with no float rounding at the boundary.
        """
        return max(self.floor, active * self.percent // 100)


# The one place to change the drop guard's default (issue #5). The floor keeps
# small lists usable: unsubscribing from 5 of 8 channels is ordinary pruning,
# while 20% of a long list going at once looks like a partial API result.
DROP_THRESHOLD = DropThreshold(floor=5, percent=20)


class DropGuardError(RuntimeError):
    """Raised when a merge would newly mark too many channels missing."""

    def __init__(self, newly_missing: int, active: int, limit: int):
        self.newly_missing = newly_missing
        self.active = active
        self.limit = limit
        super().__init__(
            f"{newly_missing} of {active} listed channel(s) would be newly marked missing, "
            f"more than the drop threshold of {limit} "
            f"(the larger of {DROP_THRESHOLD.floor} and {DROP_THRESHOLD.percent}%); "
            "the API result may be partial"
        )


class UsageError(Exception):
    """A usage/config problem found while getting subscriptions (exit code 2).

    Distinguishes "fix your setup" (missing client secrets, Google libraries
    not installed, a bad ``--from-json`` fixture) from API/auth/network
    failures, which exit 1.
    """


EXIT_SIGN_IN_REQUIRED = 3  # --non-interactive and the token needs a fresh sign-in


class SignInRequiredError(Exception):
    """--non-interactive: no usable token after any refresh, and a sign-in is
    not allowed (exit EXIT_SIGN_IN_REQUIRED). ``reason`` says why the token
    can't be used; main() adds the command that fixes it."""

    def __init__(self, token_path: str, reason: str):
        super().__init__(reason)
        self.token_path = token_path
        self.reason = reason


# --------------------------------------------------------------------------
# Line format
# --------------------------------------------------------------------------


def clean_name(name: str) -> str:
    """Collapse whitespace/newlines so a name can never break the one-line format."""
    return _WS_RE.sub(" ", name or "").strip()


def parse_line(line: str) -> Optional[ParsedLine]:
    """Parse a channel line; return None for headers, blanks and other text."""
    m = _CHANNEL_LINE_RE.match(line)
    if not m:
        return None
    comment = m.group("comment") or ""
    missing_since = None
    mm = _MISSING_RE.search(comment)
    if mm:
        missing_since = mm.group("date")
        comment = comment[: mm.start()]
    return ParsedLine(id=m.group("id"), name=comment.strip(), missing_since=missing_since)


def format_line(channel_id: str, name: str, missing_since: Optional[str] = None) -> str:
    name = clean_name(name)
    # No name -> bare URL, so we never emit "URL # " / "URL #  [missing ...]".
    line = f"{CHANNEL_URL_PREFIX}{channel_id}" + (f" # {name}" if name else "")
    if missing_since:
        line += f" [missing since {missing_since}]"
    return line


def split_lines(text: str) -> List[str]:
    """Split file text into lines, tolerant of CRLF and a missing final newline."""
    if not text:
        return []
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    return lines


def join_lines(lines: Sequence[str]) -> str:
    return "".join(f"{line}\n" for line in lines)


# --------------------------------------------------------------------------
# Classification
# --------------------------------------------------------------------------

# Freebase topic ids used by the YouTube Data API (see "topicDetails" docs).
MUSIC_TOPIC_IDS = frozenset(
    {
        "/m/04rlf",  # Music (parent)
        "/m/02mscn",  # Christian music
        "/m/0ggq0m",  # Classical music
        "/m/01lyv",  # Country
        "/m/02lkt",  # Electronic music
        "/m/0glt670",  # Hip hop music
        "/m/05rwpb",  # Independent music
        "/m/03_d0",  # Jazz
        "/m/028sqc",  # Music of Asia
        "/m/0g293",  # Music of Latin America
        "/m/064t9",  # Pop music
        "/m/06cqb",  # Reggae
        "/m/06j6l",  # Rhythm and blues
        "/m/06by7",  # Rock music
        "/m/0gywn",  # Soul music
    }
)
# Non-music topics that musicians routinely also get tagged with; they do not
# disqualify a channel that also carries a music topic.
WEAK_TOPIC_IDS = frozenset({"/m/02jjt", "/m/05qjc"})  # Entertainment, Performing arts

# topicCategories are Wikipedia URLs; map the article slug.
MUSIC_WIKI_SLUGS = frozenset(
    {
        "music",
        "christian_music",
        "classical_music",
        "country_music",
        "electronic_music",
        "hip_hop_music",
        "independent_music",
        "jazz",
        "music_of_asia",
        "music_of_latin_america",
        "pop_music",
        "reggae",
        "rhythm_and_blues",
        "rock_music",
        "soul_music",
    }
)
WEAK_WIKI_SLUGS = frozenset({"entertainment", "performing_arts"})


def _wiki_slug(url: str) -> str:
    """Article slug of a Wikipedia URL, normalised for lookup.

    The API sends ``https://en.wikipedia.org/wiki/Hip_hop_music``. Hand-written
    ``--from-json`` fixtures drift from that, so a query/fragment, a trailing
    slash, percent-encoding, spaces for underscores and letter case are all
    normalised away. The fragment is dropped first: ``Humour#Music`` is the
    Humour article.
    """
    path = re.split(r"[?#]", url.strip(), maxsplit=1)[0]
    slug = unquote(path.rstrip("/").rsplit("/", 1)[-1])
    return _WS_RE.sub("_", slug.strip()).lower()


def _usable(values: Optional[Iterable[object]]) -> List[str]:
    """Non-blank strings from an API/fixture list that may be None or hold junk."""
    return [v.strip() for v in values or () if isinstance(v, str) and v.strip()]


def classify(channel: Channel) -> str:
    """Heuristic musician/youtuber classification (overrides are applied separately).

    Musician when any of:
      1. title ends with " - Topic" (YouTube auto-generated artist channel);
      2. title contains "VEVO" (case-insensitive);
      3. the channel has at least one music topic and every other topic is
         "weak" (Entertainment / Performing arts). Any strong non-music topic
         (gaming, technology, film, humor, lifestyle, ...) means the channel
         is about something else and merely features music -> youtuber.
    Otherwise youtuber (including channels with no topics at all).

    Topics from ``topic_ids`` (Freebase) and ``topic_categories`` (Wikipedia
    URLs) are pooled: music may come from either list and one strong topic in
    either list disqualifies. Blank or non-string entries are skipped rather
    than counted as strong, so a sloppy payload can't demote a musician.
    Freebase ids are compared case-sensitively, as the API defines them.
    """
    title = (channel.title or "").strip()
    if title.endswith(" - Topic"):
        return MUSICIAN
    if "vevo" in title.lower():
        return MUSICIAN

    music = strong_other = False
    for topic_id in _usable(channel.topic_ids):
        if topic_id in MUSIC_TOPIC_IDS:
            music = True
        elif topic_id not in WEAK_TOPIC_IDS:
            strong_other = True
    for slug in map(_wiki_slug, _usable(channel.topic_categories)):
        if slug in MUSIC_WIKI_SLUGS:
            music = True
        elif slug not in WEAK_WIKI_SLUGS:
            strong_other = True
    return MUSICIAN if music and not strong_other else YOUTUBER


class OverridesError(ValueError):
    """A malformed or unreadable overrides.txt: a config error (exit code 2)."""


_CHANNEL_ID_RE = re.compile(r"[A-Za-z0-9_-]+")  # same alphabet as _CHANNEL_LINE_RE


def parse_overrides(text: str, source: str = OVERRIDES_FILENAME) -> Dict[str, str]:
    """Parse overrides.txt: ``CHANNEL_ID musician|youtuber  # optional comment``.

    Blank lines and ``#`` comments are ignored, the category is matched
    case-insensitively and a leading UTF-8 BOM is tolerated. Raises
    OverridesError with ``source:line`` on anything else, so a typo stops the
    run instead of being silently ignored:
      * a line that isn't exactly two fields, or an unknown category;
      * a channel id with characters YouTube ids can't contain (a pasted URL,
        ``UCa:``): it could never match a channel, so it would be a no-op;
      * the same id given both categories (repeating the same one is fine).
    """
    overrides: Dict[str, str] = {}
    first_line: Dict[str, int] = {}
    for lineno, raw in enumerate(split_lines(text), 1):
        line = raw.lstrip("\ufeff") if lineno == 1 else raw
        fields = line.split("#", 1)[0].split()
        if not fields:
            continue
        where = f"{source}:{lineno}"
        category = fields[1].lower() if len(fields) == 2 else ""
        if category not in CATEGORIES or not _CHANNEL_ID_RE.fullmatch(fields[0]):
            raise OverridesError(f"{where}: expected 'CHANNEL_ID musician|youtuber', got {raw!r}")
        channel_id = fields[0]
        if overrides.setdefault(channel_id, category) != category:
            raise OverridesError(
                f"{where}: {channel_id} is already a {overrides[channel_id]} on line "
                f"{first_line[channel_id]}; keep one of the two lines"
            )
        first_line.setdefault(channel_id, lineno)
    return overrides


def categorize(channel: Channel, overrides: Dict[str, str]) -> str:
    """Category for a *new* channel: a manual override wins over the heuristic."""
    return overrides.get(channel.id) or classify(channel)


def make_categorizer(overrides: Optional[Dict[str, str]] = None) -> Callable[[Channel], str]:
    """The ``categorize`` callback merge() consults when placing a new channel."""
    table = dict(overrides or {})
    return lambda channel: categorize(channel, table)


# --------------------------------------------------------------------------
# Merge
# --------------------------------------------------------------------------


def count_channels(existing: Dict[str, List[str]]) -> int:
    return len({p.id for lines in existing.values() for p in map(parse_line, lines) if p})


def check_drop(summary: Dict[str, FileSummary]) -> Optional[DropGuardError]:
    """Return the drop-guard violation for a merge summary, or None.

    ``active`` is every channel that was listed before this run and not already
    marked missing, across both files. Channels that were already missing are
    left out of both sides: they can't be dropped again, and counting them in
    the base would loosen the guard on a file with a long tail of old markers.
    A first run has no active channels and can't trip the guard.

    A channel moved by ``--apply-overrides`` is counted once, in the file it
    moves to, with the same status it would have had in place: it stays in
    ``active`` and is never a drop just because it left its old file.
    """
    newly_missing = sum(len(s.newly_missing) for s in summary.values())
    # Restored channels carried a marker before this run, so they weren't active.
    active = sum(s.total - len(s.added) - len(s.still_missing) - len(s.restored) for s in summary.values())
    limit = DROP_THRESHOLD.limit(active)
    if newly_missing > limit:
        return DropGuardError(newly_missing, active, limit)
    return None


def merge(
    existing: Dict[str, List[str]],
    channels: Sequence[Channel],
    today: str,
    overrides: Optional[Dict[str, str]] = None,
    allow_empty: bool = False,
    categorize: Optional[Callable[[Channel], str]] = None,
    allow_drop: bool = False,
    apply_overrides: bool = False,
) -> MergeResult:
    """Merge the current subscription list into the existing file contents.

    ``existing`` maps category -> list of lines (missing file == empty list).
    Pure: no I/O. Rules:
      * Non-channel lines (headers, blanks, notes) are preserved verbatim.
      * A channel already present in either file stays on its line in that file.
      * Present channels get their name refreshed from the API and any missing
        marker removed (restored).
      * Absent channels keep their stored name and get
        ``[missing since <today>]``; an existing marker keeps its original date.
      * New channels are appended to the end of their category's file,
        in subscription-list order.
      * Output for an unchanged input is byte-identical (idempotent).
      * ``categorize(channel) -> MUSICIAN|YOUTUBER`` picks the file for *new*
        channels only (default: ``make_categorizer(overrides)``, i.e. overrides,
        then the heuristic). It is never consulted for channels already in a
        file.
      * An override that disagrees with the file a channel is already in only
        produces a warning (subscribed or missing alike); the line stays put.
      * With ``apply_overrides`` that line is moved instead: taken out of its
        file and appended to the end of the override's file, after any new
        channels, in the order the lines were read. It is rendered exactly as
        it would have been in place (stored name and missing marker kept for
        an absent channel, name refreshed for a subscribed one), so a second
        run finds nothing to move. All its stats, plus ``moved``, are counted
        in the file it moves to. Every line of a duplicated id that sits in
        the wrong file moves. The one exception to "no line is ever deleted":
        a moved line that is byte-identical to a line the destination already
        holds in place, both compared as rendered (as this run writes them), is
        dropped instead of appended (a warning says so), so
        a rerun after a half-applied move heals instead of doubling the line.
        A line that differs in any byte is never deleted.
      * A channel id on several lines (hand edits): every line is updated and
        a warning emitted; summary stats count only the first occurrence.
      * Drop guard: raises DropGuardError when more than ``DROP_THRESHOLD``
        channels would be newly marked missing (see ``check_drop``), unless
        ``allow_drop`` or ``allow_empty`` is set.
    """
    overrides = overrides or {}
    if categorize is None:
        categorize = make_categorizer(overrides)
    if not channels and not allow_empty:
        n = count_channels(existing)
        if n:
            raise EmptySubscriptionsError(
                f"API returned 0 subscriptions but the files list {n} channel(s); "
                "refusing to mark them all missing (pass --allow-empty if this is real)"
            )

    current: Dict[str, Channel] = {}
    for ch in channels:
        current.setdefault(ch.id, ch)  # de-dupe defensively, first wins

    warnings: List[str] = []
    summary = {cat: FileSummary() for cat in CATEGORIES}
    contents: Dict[str, List[str]] = {}
    seen: Dict[str, str] = {}  # channel id -> category where first seen
    moved_lines: Dict[str, List[str]] = {cat: [] for cat in CATEGORIES}
    moves: List[Tuple[str, str, str]] = []
    # warnings index -> channel id, for duplicate warnings a dropped copy may heal
    duplicate_warnings: Dict[int, str] = {}

    for cat in CATEGORIES:
        out: List[str] = []
        for line in existing.get(cat, []):
            p = parse_line(line)
            if p is None:
                out.append(line)
                continue
            want = overrides.get(p.id)
            misplaced = want in CATEGORIES and want != cat
            # The file this line ends up in: where it is, unless it is moved.
            home = want if misplaced and apply_overrides else cat
            s = summary[home]
            first = p.id not in seen
            if first:
                seen[p.id] = home
                s.total += 1
            else:
                duplicate_warnings[len(warnings)] = p.id
                warnings.append(
                    f"duplicate channel {p.id} in {FILENAMES[cat]} "
                    f"(also in {FILENAMES[seen[p.id]]}); "
                    + ("left in place" if home == cat else f"moved to {FILENAMES[home]}")
                )
            # Duplicates are still rewritten, but stats come from the first line
            # only so per-file totals and deltas stay consistent.
            stats = s if first else FileSummary()
            ch = current.get(p.id)
            if ch is not None:
                name = clean_name(ch.title) or p.name
                if p.missing_since:
                    stats.restored.append(p.id)
                if p.name and name != p.name:
                    stats.renamed.append(p.id)
                rendered = format_line(p.id, name)
            else:
                since = p.missing_since or today
                (stats.still_missing if p.missing_since else stats.newly_missing).append(p.id)
                rendered = format_line(p.id, p.name, since)
            if home != cat:
                # --apply-overrides: leave this file, join the end of the other.
                # Counted even for a duplicate line (unlike the stats above):
                # the file really does gain it.
                moved_lines[home].append(rendered)
                moves.append((cat, home, rendered))
                s.moved.append(p.id)
                continue
            out.append(rendered)
            # Without --apply-overrides positions are fixed, so an override
            # can't move a line that already exists; tell the user where to
            # paste it instead. Checked for missing channels too: the placement
            # is wrong either way.
            if misplaced:
                warnings.append(
                    f"override says {p.id} is a {want} but it is listed in {FILENAMES[cat]}; "
                    f"existing lines are never moved, move it by hand into {FILENAMES[want]} "
                    "(or pass --apply-overrides)"
                )
        contents[cat] = out

    for ch in current.values():
        if ch.id in seen:
            continue
        cat = categorize(ch)
        if cat not in CATEGORIES:
            raise ValueError(f"categorize({ch.id!r}) returned {cat!r}; expected one of {CATEGORIES}")
        lines = contents[cat]
        if not lines:
            lines.extend([HEADERS[cat], ""])  # brand-new file gets a header
        lines.append(format_line(ch.id, ch.title))
        summary[cat].added.append(ch.id)
        summary[cat].total += 1
        seen[ch.id] = cat

    # Moved lines go last, so they land at the very end of the target file.
    # A moved line identical to one the target already holds in place is
    # dropped (issue #14): that is the state a half-applied earlier move
    # leaves, and appending it would double the line on every rerun. Only an
    # exact match counts; anything else, even one byte off, is kept.
    dropped_ids = set()
    for cat, lines_in in moved_lines.items():
        if not lines_in:
            continue
        held = set(contents[cat])
        for line in lines_in:
            if line in held:
                channel_id = parse_line(line).id
                dropped_ids.add(channel_id)
                warnings.append(
                    f"{channel_id} is already in {FILENAMES[cat]} as an identical line; "
                    "dropped the copy that was moved there"
                )
                continue
            if not contents[cat]:
                contents[cat].extend([HEADERS[cat], ""])  # target file didn't exist yet
            contents[cat].append(line)

    # A drop that leaves the channel on one line resolves its duplicate warning.
    if dropped_ids:
        line_counts: Dict[str, int] = {}
        for lines in contents.values():
            for line in lines:
                parsed = parse_line(line)
                if parsed is not None:
                    line_counts[parsed.id] = line_counts.get(parsed.id, 0) + 1
        healed = {cid for cid in dropped_ids if line_counts.get(cid) == 1}
        warnings = [text for index, text in enumerate(warnings) if duplicate_warnings.get(index) not in healed]

    # A duplicated id (hand edit) must only be counted once per file.
    for s in summary.values():
        s.moved = list(dict.fromkeys(s.moved))
        s.restored = list(dict.fromkeys(s.restored))
        s.renamed = list(dict.fromkeys(s.renamed))
        s.newly_missing = list(dict.fromkeys(s.newly_missing))
        s.still_missing = list(dict.fromkeys(s.still_missing))
    if not (allow_drop or allow_empty):
        tripped = check_drop(summary)
        if tripped:
            raise tripped
    return MergeResult(contents=contents, summary=summary, warnings=warnings, moves=moves)


# --------------------------------------------------------------------------
# File I/O
# --------------------------------------------------------------------------


def read_text(path: str) -> str:
    try:
        with open(path, encoding="utf-8", newline="") as f:
            return f.read()
    except FileNotFoundError:
        return ""


class WriteError(OSError):
    """A step of ``write_files`` failed; ``path`` is the file it was writing."""

    def __init__(self, path: str, cause: OSError):
        super().__init__(cause.errno, cause.strerror or str(cause))
        self.path = path
        self.cause = cause

    def __str__(self) -> str:
        return str(self.cause)


def atomic_write(path: str, text: str) -> bool:
    """Write ``text`` to ``path`` atomically. Returns False if content was unchanged.

    Temp file in the same directory + fsync + os.replace, so a crash leaves
    either the old or the new file, never a truncated one. Existing file
    permissions are preserved; owner/group and extended attributes are not.
    """
    try:
        return write_files([(path, text)])[0]
    except WriteError as e:
        raise e.cause from None


def write_files(steps: Sequence[Tuple[str, str]]) -> List[bool]:
    """Apply ``(path, text)`` steps in order; return, per step, whether it wrote.

    Two phases, so a set of files is as close to one write as a file system
    allows (issue #14):

    1. Stage: for every step that changes its file, a temp file in the same
       directory is written, fsynced and given the file's mode. A failure here
       (disk full, permissions) removes every temp file and leaves every
       target untouched.
    2. Commit: the temp files are renamed over their targets with os.replace,
       in step order, the directory fsynced after each rename so the order
       survives a crash. A failure here leaves the earlier steps applied and
       the rest not, and removes the remaining temp files.

    A path may appear in several steps; a step is compared with what the
    step before it left, and skipped when equal. Callers order the steps so
    that every prefix is a safe state (see ``plan_writes``). Any failure is
    raised as WriteError naming the path. Each file is written through its
    symlink, keeping the link.
    """
    expected: Dict[str, Optional[str]] = {}  # real path -> text it holds after the steps so far
    modes: Dict[str, int] = {}
    staged: List[Tuple[str, str, str]] = []  # (temp file, real path, path as given)
    wrote: List[bool] = []
    umask = os.umask(0)  # mkstemp is 0600; new files get the usual 0666 & ~umask
    os.umask(umask)
    current_path = ""
    try:
        for path, text in steps:
            current_path = path
            # Write to the symlink target so a linked file (e.g. into a notes
            # repo or dotfiles) stays a link instead of becoming a regular file.
            real_path = os.path.realpath(path)
            if real_path not in expected:
                exists = os.path.exists(real_path)
                expected[real_path] = read_text(real_path) if exists else None
                try:
                    modes[real_path] = os.stat(real_path).st_mode & 0o777
                except FileNotFoundError:
                    modes[real_path] = 0o666 & ~umask
            if expected[real_path] == text:
                wrote.append(False)
                continue
            fd, tmp = tempfile.mkstemp(
                prefix=f".{os.path.basename(real_path)}.", suffix=".tmp", dir=os.path.dirname(real_path)
            )
            staged.append((tmp, real_path, path))
            with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
                f.write(text)
                f.flush()
                os.fsync(f.fileno())
            os.chmod(tmp, modes[real_path])
            expected[real_path] = text
            wrote.append(True)
        while staged:
            tmp, real_path, current_path = staged[0]
            os.replace(tmp, real_path)
            staged.pop(0)
            _fsync_dir(os.path.dirname(real_path))
    except BaseException as e:
        for tmp, _, _ in staged:
            try:
                os.unlink(tmp)
            except FileNotFoundError:
                pass
        if isinstance(e, UnicodeDecodeError):
            # The re-read above: load_existing checked the file before the
            # fetch, but it can stop being UTF-8 during a slow sign-in (#20).
            reread_error = OSError(f"cannot re-read it as UTF-8 before writing: {e}")
            raise WriteError(current_path, reread_error) from e
        if isinstance(e, OSError):
            raise WriteError(current_path, e) from e
        raise
    return wrote


def plan_writes(result: MergeResult) -> List[Tuple[str, List[str]]]:
    """Order the ``(category, lines)`` writes for ``write_files``.

    Without moves: one step per file. With --apply-overrides moves, the order
    makes every prefix of the steps safe, so a failure (or a kill) after any
    rename leaves each moved line in at least one file:

    * A file that gains lines is written before one that only loses them, so
      a one-way move is in both files, never neither, between the two.
    * When lines move both ways, the file written first still loses lines to
      a file not yet written. It is first written with its new content *plus*
      the lines leaving it, then the other file, then its final content. One
      extra write, only in this case. A rerun with the flag after a failure
      in between moves those lines again and drops the identical copies.
    """
    order = sorted(CATEGORIES, key=lambda cat: not result.summary[cat].moved)
    steps: List[Tuple[str, List[str]]] = []
    deferred: List[str] = []
    for index, cat in enumerate(order):
        not_yet_written = order[index + 1 :]
        leaving = [line for source, target, line in result.moves if source == cat and target in not_yet_written]
        if leaving:
            steps.append((cat, result.contents[cat] + leaving))
            deferred.append(cat)
        else:
            steps.append((cat, result.contents[cat]))
    steps.extend((cat, result.contents[cat]) for cat in deferred)
    return steps


def _fsync_dir(directory: str) -> None:
    """Best effort: persist the rename itself (POSIX); a no-op where unsupported."""
    try:
        fd = os.open(directory, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def load_existing(output_dir: str) -> Dict[str, List[str]]:
    return {cat: split_lines(read_text(os.path.join(output_dir, FILENAMES[cat]))) for cat in CATEGORIES}


def load_overrides(output_dir: str) -> Dict[str, str]:
    """Read ``<output_dir>/overrides.txt``; a missing file means no overrides.

    Anything else that stops it being read (a directory, permissions, bytes
    that aren't UTF-8) is an OverridesError, not a traceback.
    """
    path = os.path.join(output_dir, OVERRIDES_FILENAME)
    try:
        text = read_text(path)
    except (OSError, UnicodeDecodeError) as e:
        raise OverridesError(f"cannot read {path}: {e}") from e
    return parse_overrides(text, source=path)


# --------------------------------------------------------------------------
# Subscription sources
# --------------------------------------------------------------------------


PAGE_SIZE = 50  # the API maximum for subscriptions.list pages and channels.list id batches


def _chunks(items: Sequence[str], n: int) -> Iterable[Sequence[str]]:
    for i in range(0, len(items), n):
        yield items[i : i + n]


def fetch_channels(youtube) -> List[Channel]:
    """Fetch subscribed channels via an injected googleapiclient ``youtube`` resource.

    subscriptions.list (1 quota unit / page of 50) then channels.list in
    batches of 50 for topicDetails (1 unit / batch).
    """
    subs: List[Channel] = []
    seen = set()
    page_token = None
    seen_tokens = set()
    while True:
        kwargs = dict(part="snippet", mine=True, maxResults=PAGE_SIZE, order="alphabetical")
        if page_token:
            kwargs["pageToken"] = page_token
        resp = youtube.subscriptions().list(**kwargs).execute()
        # "or": the API (and fakes) may send an explicit null instead of omitting a key.
        for item in resp.get("items") or []:
            snip = item.get("snippet") or {}
            cid = (snip.get("resourceId") or {}).get("channelId")
            if not cid or cid in seen:
                continue
            seen.add(cid)
            subs.append(Channel(id=cid, title=clean_name(snip.get("title", ""))))
        page_token = resp.get("nextPageToken")
        if not page_token:
            break
        # A token that comes back twice would loop forever and burn the daily
        # quota; fail the run (exit 1, no files touched) instead.
        if page_token in seen_tokens:
            raise RuntimeError(f"subscriptions.list repeated page token {page_token!r}; aborting")
        seen_tokens.add(page_token)

    by_id = {c.id: c for c in subs}
    for batch in _chunks([c.id for c in subs], PAGE_SIZE):
        resp = (
            youtube.channels()
            .list(part="snippet,topicDetails", id=",".join(batch), maxResults=PAGE_SIZE)
            .execute()
        )
        for item in resp.get("items") or []:
            ch = by_id.get(item.get("id"))
            if ch is None:
                continue
            title = clean_name((item.get("snippet") or {}).get("title", ""))
            if title:
                ch.title = title
            td = item.get("topicDetails") or {}
            ch.topic_ids = list(td.get("topicIds") or [])
            ch.topic_categories = list(td.get("topicCategories") or [])
    return subs


def load_json_channels(path: str) -> List[Channel]:
    """Load a fixture: JSON list of {id, title, topicIds?, topicCategories?}.

    Raises UsageError (exit code 2) when the file is missing, isn't JSON or
    doesn't have that shape: a bad fixture is a usage error, not an API failure.
    """
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError) as e:  # ValueError: bad JSON or not UTF-8
        raise UsageError(f"cannot read --from-json fixture {path!r}: {e}") from e
    if not isinstance(data, list):
        raise UsageError(f"--from-json fixture {path!r}: expected a JSON list of channels")
    channels = []
    for index, entry in enumerate(data):
        where = f"--from-json fixture {path!r}: item {index}"
        if not isinstance(entry, dict):
            raise UsageError(f"{where}: expected an object with 'id' and 'title'")
        channel_id = entry.get("id")
        if not isinstance(channel_id, str) or not _CHANNEL_ID_RE.fullmatch(channel_id):
            raise UsageError(f"{where}: 'id' must be a channel id string, got {channel_id!r}")
        title = entry.get("title") or ""
        topics = [entry.get("topicIds") or [], entry.get("topicCategories") or []]  # tolerate null
        if not isinstance(title, str) or not all(isinstance(t, list) for t in topics):
            raise UsageError(f"{where}: 'title' must be a string, 'topicIds'/'topicCategories' lists")
        channels.append(Channel(channel_id, clean_name(title), list(topics[0]), list(topics[1])))
    return channels


def default_token_path(environ=None) -> str:
    return os.path.join(config_dir(environ), "token.json")


def _save_token(path: str, creds) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)), mode=0o700, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        # Tighten before writing: a file that pre-existed with looser perms
        # must never hold the token while still group/world readable.
        os.chmod(path, 0o600)
        f.write(creds.to_json())


CLIENT_SECRETS_GLOB = "*client_secret*.json"  # what the built-in default searches for


def _is_client_secrets_name(name: str) -> bool:
    # Same test as CLIENT_SECRETS_GLOB, but case-sensitive on every OS (fnmatch
    # folds case on macOS/Windows), matching how .gitignore treats the name.
    return "client_secret" in name and name.endswith(".json")


def find_client_secrets(search_dirs: Sequence[str]) -> Tuple[str, str]:
    """The built-in default: the one ``*client_secret*.json`` file, as ``(path, dir)``.

    Directories are tried in order and the first one with any match wins, so
    a file in the cwd shadows the one next to the executable. Google names the
    download ``client_secret_<id>.apps.googleusercontent.com.json``, hence a
    substring match rather than a fixed name. Several matches in that directory
    are a UsageError listing them all: picking one would silently sign in with
    the wrong Google Cloud project. A missing or unreadable directory counts as
    no match. Only regular files (or symlinks to them) count.
    """
    for directory in search_dirs:
        try:
            names = os.listdir(directory)
        except OSError:
            continue
        matches = sorted(
            os.path.join(directory, name)
            for name in names
            if _is_client_secrets_name(name) and os.path.isfile(os.path.join(directory, name))
        )
        if len(matches) == 1:
            return matches[0], directory
        if matches:
            listed = ", ".join(repr(path) for path in matches)
            raise UsageError(
                f"several OAuth client secrets files in {directory!r}: {listed}; "
                f"set {ENV_CLIENT_SECRETS} or pass --client-secrets to choose one"
            )
    searched = " or ".join(repr(directory) for directory in search_dirs)
    raise UsageError(
        f"OAuth client secrets not found: no {CLIENT_SECRETS_GLOB} file in {searched}; see README "
        f"'Google Cloud setup', or set {ENV_CLIENT_SECRETS} / pass --client-secrets"
    )


class ClientSecretsLocator:
    """The client secrets path, settled only when an OAuth sign-in needs it.

    Callable: get_credentials() calls it after the cached token turned out to
    be unusable, so a valid token never needs (or searches for) the file. An
    explicit path (flag, env var, env file) is returned as is, even if missing:
    get_credentials() then reports it instead of falling back to the search.
    """

    def __init__(self, path: Optional[str], source: str, search_dirs: Sequence[str] = ()):
        self.path = path
        self.source = source
        self.search_dirs = tuple(search_dirs)
        self.resolved: Optional[str] = None
        self.found_in: Optional[str] = None

    def __call__(self) -> str:
        if self.resolved is None:
            if self.path:
                self.resolved = self.path
            else:
                self.resolved, self.found_in = find_client_secrets(self.search_dirs)
        return self.resolved

    def describe(self) -> str:
        """One line for the run summary: which file and where it came from."""
        if self.resolved is not None:
            origin = f"found in {self.found_in}" if self.found_in else f"from {self.source}"
            return f"{self.resolved} ({origin})"
        if self.path:
            return f"{self.path} (from {self.source}; not needed this run)"
        # Not used (cached token, fixture, dry run with a valid token): preview
        # the search so a later sign-in holds no surprises. Never fatal here.
        try:
            path, directory = find_client_secrets(self.search_dirs)
        except UsageError as e:
            return f"not needed this run; a sign-in would fail: {e}"
        return f"not needed this run; would use {path} (found in {directory})"


def _one_line(value: object) -> str:
    return _WS_RE.sub(" ", str(value)).strip()


def get_credentials(
    client_secrets: Union[str, Callable[[], str]],
    token_path: str,
    open_browser: bool = True,
    auth_port: int = 0,
    interactive: bool = True,
    auth_bind: str = DEFAULT_AUTH_BIND,
):
    """``client_secrets`` is a path, or a callable returning one (a
    ClientSecretsLocator) that is only called if the OAuth flow must run.

    ``auth_bind`` (--auth-bind) is the address the sign-in server listens on;
    the redirect URL Google sends the browser to stays http://localhost:PORT/.

    ``interactive=False`` (--non-interactive): a valid or refreshable token
    works as usual, but where the flow would run, SignInRequiredError is
    raised instead. That happens before the client secrets are resolved, so a
    missing or ambiguous client file can't turn into exit 2 or a sign-in.
    A network error while refreshing still propagates (exit 1).
    """
    from google.auth.exceptions import RefreshError
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from google_auth_oauthlib.flow import InstalledAppFlow

    def unusable(reason: str) -> None:
        # Interactive: warn and fall through to the flow. Non-interactive: the
        # reason goes into main()'s single error line instead of a warning.
        if interactive:
            print(f"{reason}; re-authorising", file=sys.stderr)
        else:
            raise SignInRequiredError(token_path, _one_line(reason))

    creds = None
    if os.path.exists(token_path):
        try:
            creds = Credentials.from_authorized_user_file(token_path, SCOPES)
        except ValueError as e:  # truncated/hand-edited token: same recovery as a dead one
            unusable(f"ignoring unusable token {token_path!r} ({e})")
    elif not interactive:
        unusable(f"no cached token at {token_path!r}")
    if creds and creds.valid:
        return creds
    if creds and creds.expired and creds.refresh_token:
        try:
            creds.refresh(Request())
            _save_token(token_path, creds)
            return creds
        except RefreshError as e:
            unusable(f"token refresh failed ({e})")
    elif creds and not interactive:
        unusable("the cached token has expired and has no refresh token" if creds.expired
                 else "the cached token is not valid")
    if not interactive:  # backstop: nothing below may run without a person present
        unusable(f"no usable cached token at {token_path!r}")
    if callable(client_secrets):
        client_secrets = client_secrets()
    if not os.path.exists(client_secrets):
        raise UsageError(
            f"OAuth client secrets not found at {client_secrets!r}; see README "
            "'Google Cloud setup' or pass --client-secrets"
        )
    try:
        flow = InstalledAppFlow.from_client_secrets_file(client_secrets, SCOPES)
    except (OSError, ValueError, KeyError) as e:  # not JSON, or not a Desktop-app client file
        raise UsageError(f"cannot use OAuth client secrets {client_secrets!r}: {type(e).__name__}: {e}") from e
    # open_browser=False (--no-browser) makes the library print the URL instead.
    # Either way it then waits for Google's redirect on http://localhost:<port>;
    # port 0 picks a random free one. On a headless host the browser runs on
    # another machine, so --auth-port fixes the port for an `ssh -L` forward.
    # host is the name in the redirect URL; bind_addr is where the server
    # listens. They differ in a container: the browser opens localhost on the
    # host, and the published port (-p) arrives on the container's own
    # address, so the Docker auth mode binds 0.0.0.0. bind_addr="localhost"
    # is what the library does without it (it binds `bind_addr or host`, and
    # also holds ::1 when that is "localhost").
    creds = flow.run_local_server(host="localhost", bind_addr=auth_bind, port=auth_port, open_browser=open_browser)
    _save_token(token_path, creds)
    return creds


def build_youtube(
    client_secrets: Union[str, Callable[[], str]],
    token_path: str,
    open_browser: bool = True,
    auth_port: int = 0,
    interactive: bool = True,
    auth_bind: str = DEFAULT_AUTH_BIND,
):
    """Authenticate and build the real ``youtube`` v3 resource.

    The only place (with get_credentials) that imports the Google libraries,
    so everything else runs and tests without them installed.
    """
    try:
        from googleapiclient.discovery import build

        creds = get_credentials(client_secrets, token_path, open_browser, auth_port, interactive, auth_bind)
    except ImportError as e:
        raise UsageError(
            f"Google client libraries are not installed ({e}); run ./export-youtube-subscriptions "
            "with uv, or 'python3 -m pip install -r requirements.txt'"
        ) from e
    return build("youtube", "v3", credentials=creds, cache_discovery=False)


def fetch_from_api(
    client_secrets: Union[str, Callable[[], str]],
    token_path: str,
    open_browser: bool = True,
    youtube=None,
    auth_port: int = 0,
    interactive: bool = True,
    auth_bind: str = DEFAULT_AUTH_BIND,
) -> List[Channel]:
    """Fetch via the API. ``youtube`` injects a ready resource (tests use a
    fake); without it the real one is built, which authenticates first."""
    if youtube is None:
        youtube = build_youtube(client_secrets, token_path, open_browser, auth_port, interactive, auth_bind)
    return fetch_channels(youtube)


# --------------------------------------------------------------------------
# Env file (export-youtube-subscriptions.env)
# --------------------------------------------------------------------------

ENV_FILENAME = "export-youtube-subscriptions.env"
ENV_FILE_VAR = "EYS_ENV_FILE"
ENV_OUTPUT_DIR = "EYS_OUTPUT_DIR"
ENV_CLIENT_SECRETS = "EYS_CLIENT_SECRETS"
ENV_TOKEN_PATH = "EYS_TOKEN_PATH"
ENV_NON_INTERACTIVE = "EYS_NON_INTERACTIVE"
ENV_AUTH_BIND = "EYS_AUTH_BIND"
ENV_KEYS = (ENV_OUTPUT_DIR, ENV_CLIENT_SECRETS, ENV_TOKEN_PATH, ENV_NON_INTERACTIVE, ENV_AUTH_BIND)
# Keys whose values are paths: relative values in an env file are resolved
# against the env file's own directory (not the cwd), so the file behaves the
# same from cron, launchd or an interactive shell.
ENV_PATH_KEYS = frozenset((ENV_OUTPUT_DIR, ENV_CLIENT_SECRETS, ENV_TOKEN_PATH))
# Boolean settings (case-insensitive, surrounding whitespace ignored; empty = unset).
TRUE_WORDS = ("1", "true", "yes", "on")
FALSE_WORDS = ("0", "false", "no", "off")

_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_HOME_VAR_RE = re.compile(r"\$(?:HOME\b|\{HOME\})")


class EnvFileError(ValueError):
    """A malformed env file, or an explicitly requested one that is missing."""


def _home(environ) -> str:
    return (environ or {}).get("HOME") or os.path.expanduser("~")


def expand_home(value: str, environ=None) -> str:
    """Expand a leading ``~`` / ``~/`` and every ``$HOME`` / ``${HOME}``.

    Deliberately only HOME: arbitrary ``$VAR`` interpolation would make the
    file's meaning depend on whatever environment cron/launchd happens to give
    it. ``~user`` is left alone.
    """
    home = _home(environ)
    if value == "~" or value.startswith("~/"):
        value = home + value[1:]
    return _HOME_VAR_RE.sub(lambda _m: home, value)


def parse_env_file(text: str, environ=None, source: str = ENV_FILENAME) -> Dict[str, str]:
    """Parse ``KEY=VALUE`` lines (stdlib only; a small subset of dotenv).

    * blank lines and lines starting with ``#`` are ignored; an optional
      leading ``export `` is accepted so the file can also be ``source``d;
    * unquoted values are stripped and a `` #`` (whitespace + hash) starts an
      inline comment, so ``a#b`` keeps its hash;
    * ``"double"`` quoted values get ``~``/``$HOME`` expansion, ``'single'``
      quoted values are literal; text after the closing quote must be empty or
      a comment;
    * the last occurrence of a key wins.
    Raises EnvFileError (with ``source:line``) on a malformed line.
    """
    out: Dict[str, str] = {}
    for n, raw in enumerate(split_lines(text), 1):
        line = raw.strip()
        if n == 1:
            line = line.lstrip("﻿")  # tolerate a UTF-8 BOM
        if not line or line.startswith("#"):
            continue
        if line.startswith("export ") or line.startswith("export\t"):
            line = line[len("export"):].lstrip()
        key, sep, value = line.partition("=")
        key = key.strip()
        if not sep or not _ENV_KEY_RE.match(key):
            raise EnvFileError(f"{source}:{n}: expected KEY=VALUE, got {raw!r}")
        value = value.strip()
        if value[:1] in ("'", '"'):
            q = value[0]
            end = value.find(q, 1)
            rest = value[end + 1 :].strip() if end != -1 else ""
            if end == -1 or (rest and not rest.startswith("#")):
                raise EnvFileError(f"{source}:{n}: unterminated or malformed {q}quoted{q} value: {raw!r}")
            value = value[1:end]
            if q == '"':
                value = expand_home(value, environ)
        else:
            value = re.split(r"\s#", value, maxsplit=1)[0].strip()
            value = expand_home(value, environ)
        out[key] = value
    return out


def config_dir(environ=None) -> str:
    environ = environ if environ is not None else os.environ
    base = environ.get("XDG_CONFIG_HOME") or os.path.join(_home(environ), ".config")
    return os.path.join(base, "export-youtube-subscriptions")


def default_script_dir() -> str:
    """Directory of the executable, symlinks resolved (the module lives beside it)."""
    return os.path.dirname(os.path.realpath(__file__))


def find_env_file(
    cli_path: Optional[str], environ=None, script_dir: Optional[str] = None
) -> Optional[str]:
    """Locate the env file. Order: ``--env-file`` > ``$EYS_ENV_FILE`` >
    ``<executable dir>/export-youtube-subscriptions.env`` >
    ``~/.config/export-youtube-subscriptions/export-youtube-subscriptions.env``
    (``$XDG_CONFIG_HOME`` honoured, same as the token default).

    An explicitly named file (flag or env var) must exist: EnvFileError
    otherwise, so a typo can't silently fall back to defaults. Implicit
    locations are optional; None when nothing is found. An empty
    ``EYS_ENV_FILE`` counts as unset.
    """
    environ = environ if environ is not None else os.environ
    for explicit, label in ((cli_path, "--env-file"), (environ.get(ENV_FILE_VAR), f"${ENV_FILE_VAR}")):
        if explicit:
            path = os.path.abspath(expand_home(explicit, environ))
            if not os.path.isfile(path):
                raise EnvFileError(f"env file {path!r} (from {label}) not found")
            return path
    script_dir = script_dir if script_dir is not None else default_script_dir()
    for cand in (os.path.join(script_dir, ENV_FILENAME), os.path.join(config_dir(environ), ENV_FILENAME)):
        if os.path.isfile(cand):
            return os.path.abspath(cand)
    return None


def load_env_file(path: Optional[str], environ=None) -> Dict[str, str]:
    """Read + parse ``path`` (None -> {}); relative path values are anchored
    to the env file's directory."""
    if path is None:
        return {}
    try:
        with open(path, encoding="utf-8") as f:
            text = f.read()
    except (OSError, UnicodeDecodeError) as e:
        raise EnvFileError(f"cannot read env file {path!r}: {e}") from e
    values = parse_env_file(text, environ, source=path)
    base = os.path.dirname(path)
    for key in ENV_PATH_KEYS:
        v = values.get(key)
        if v and not os.path.isabs(v):
            values[key] = os.path.normpath(os.path.join(base, v))
    return values


def unknown_env_keys(values: Dict[str, str]) -> List[str]:
    """Keys in the file this tool doesn't read (likely typos)."""
    return sorted(k for k in values if k not in ENV_KEYS)


@dataclass
class Settings:
    output_dir: str
    client_secrets: Optional[str]  # None: search client_secrets_search when a sign-in needs it
    token_path: str
    env_file: Optional[str]
    sources: Dict[str, str]  # setting name -> where its value came from
    unknown_keys: List[str] = field(default_factory=list)  # env-file keys we don't read
    client_secrets_search: Tuple[str, ...] = ()  # cwd, then the executable's dir (deduplicated)
    non_interactive: bool = False  # never start a sign-in; exit EXIT_SIGN_IN_REQUIRED instead
    auth_bind: str = DEFAULT_AUTH_BIND  # address the sign-in server listens on


def client_secrets_search_dirs(script_dir: str, cwd: Optional[str] = None) -> Tuple[str, ...]:
    """Where the built-in client secrets default looks: the cwd, then the
    executable's directory. The same directory (after symlinks) is listed once."""
    dirs: List[str] = []
    for directory in (cwd if cwd is not None else os.getcwd(), script_dir):
        directory = os.path.abspath(directory)
        if all(os.path.realpath(directory) != os.path.realpath(seen) for seen in dirs):
            dirs.append(directory)
    return tuple(dirs)


def resolve_settings(args, environ=None, script_dir: Optional[str] = None) -> Settings:
    """Precedence per setting: CLI flag > process env var > env file > built-in default.

    Empty values (``EYS_OUTPUT_DIR=``) count as unset at every layer. The
    client secrets default is None plus the directories to search; the search
    itself waits for a sign-in that needs the file (ClientSecretsLocator).
    """
    environ = environ if environ is not None else os.environ
    script_dir = script_dir if script_dir is not None else default_script_dir()
    env_file = find_env_file(getattr(args, "env_file", None), environ, script_dir)
    file_values = load_env_file(env_file, environ)

    sources: Dict[str, str] = {}

    def pick(name: str, flag_value: Optional[str], key: str, default: Optional[str]) -> Optional[str]:
        # File values were already expanded/anchored by the parser (and a
        # 'single-quoted' value must stay literal), so only the flag and the
        # process env get ~/$HOME expansion here.
        for value, src, expand in (
            (flag_value, f"--{name}", True),
            (environ.get(key), f"${key}", True),
            (file_values.get(key), f"{key} in {env_file}", False),
        ):
            if value:
                sources[name] = src
                return expand_home(value, environ) if expand else value
        sources[name] = "default"
        return default

    def pick_bool(name: str, flag_value: bool, key: str) -> bool:
        # The flag can only turn the setting on; EYS_NON_INTERACTIVE=0 in the
        # real environment turns off a 1 in the env file.
        if flag_value:
            sources[name] = f"--{name}"
            return True
        for value, src in ((environ.get(key), f"${key}"), (file_values.get(key), f"{key} in {env_file}")):
            word = (value or "").strip().lower()
            if not word:
                continue
            if word not in TRUE_WORDS + FALSE_WORDS:
                raise UsageError(
                    f"{key} must be one of {', '.join(TRUE_WORDS)} (on) or {', '.join(FALSE_WORDS)} (off), "
                    f"got {value!r} (from {src})"
                )
            sources[name] = src
            return word in TRUE_WORDS
        sources[name] = "default"
        return False

    def pick_bind_addr(name: str, flag_value: Optional[str], key: str) -> str:
        # Not a path: no ~/$HOME expansion. Surrounding whitespace is dropped
        # and a blank value counts as unset, as for the boolean settings.
        for value, src in (
            (flag_value, f"--{name}"),
            (environ.get(key), f"${key}"),
            (file_values.get(key), f"{key} in {env_file}"),
        ):
            address = (value or "").strip()
            if not address:
                continue
            # The library's sign-in server is a wsgiref (IPv4-only) server, so
            # an IPv6 literal would fail only once a sign-in starts, as exit 1.
            if not _BIND_ADDR_RE.fullmatch(address):
                raise UsageError(
                    f"{key} (--{name}) must be an IPv4 address or a hostname, such as localhost or 0.0.0.0 "
                    f"(the sign-in server listens on IPv4 only), got {value!r} (from {src})"
                )
            sources[name] = src
            return address
        sources[name] = "default"
        return DEFAULT_AUTH_BIND

    return Settings(
        output_dir=pick("output-dir", args.output_dir, ENV_OUTPUT_DIR, "."),
        client_secrets=pick("client-secrets", args.client_secrets, ENV_CLIENT_SECRETS, None),
        token_path=pick("token", args.token, ENV_TOKEN_PATH, default_token_path(environ)),
        env_file=env_file,
        sources=sources,
        unknown_keys=unknown_env_keys(file_values),
        client_secrets_search=client_secrets_search_dirs(script_dir),
        non_interactive=pick_bool("non-interactive", getattr(args, "non_interactive", False), ENV_NON_INTERACTIVE),
        auth_bind=pick_bind_addr("auth-bind", getattr(args, "auth_bind", None), ENV_AUTH_BIND),
    )


def _uv_available(environ) -> bool:
    """True if uv can run the shebang: ``$UV`` is an executable file, or
    ``uv`` is on ``$PATH`` (``os.defpath`` when the environment has none)."""
    uv = environ.get("UV")
    if uv and os.path.isfile(uv) and os.access(uv, os.X_OK):
        return True
    return shutil.which("uv", path=environ.get("PATH", os.defpath)) is not None


def launcher(script_dir: str, environ=None, executable: Optional[str] = None) -> List[str]:
    """How to start this tool again the way the current run was started.

    ``uv run`` sets ``$UV`` for the process it starts, so with it set the
    uv-shebang entry point is printed as is, but only while uv still exists
    (``$UV`` is executable, or ``uv`` is on ``$PATH``): an inherited ``$UV``
    from a parent ``uv run``, or one left over after uv was uninstalled,
    would print a command that fails with ``env: uv: No such file or
    directory``. Otherwise the interpreter running now is printed in front of
    the entry point (``python3 export-youtube-subscriptions``, a venv). The
    interpreter under uv is not used: it lives in uv's cache and can be
    removed by ``uv cache clean``.
    """
    environ = environ if environ is not None else os.environ
    entry_point = os.path.join(os.path.abspath(script_dir), "export-youtube-subscriptions")
    if environ.get("UV") and _uv_available(environ):
        return [entry_point]
    return [executable or sys.executable or "python3", entry_point]


# Pinned by the rerun command when the search found no client file or several:
# the rerun then stops with "not found at ..." (exit 2) instead of searching
# the terminal's cwd, which may hold a different OAuth client's file.
CLIENT_SECRETS_PLACEHOLDER = "/path/to/client_secret.json"


def _from_env_file(settings: Settings, name: str, key: str) -> bool:
    return bool(settings.env_file) and settings.sources.get(name) == f"{key} in {settings.env_file}"


def _search_for_rerun(settings: Settings) -> Tuple[Optional[str], Optional[str]]:
    """``(path, None)`` for the one client file the search finds now, or
    ``(None, problem)`` with none or several (the first clause of the
    search's own error). Only used when no explicit path is set."""
    try:
        path, _ = find_client_secrets(settings.client_secrets_search)
    except UsageError as e:
        return None, str(e).split("; ", 1)[0]
    return path, None


def sign_in_hint(settings: Settings) -> Optional[str]:
    """Why the rerun command names CLIENT_SECRETS_PLACEHOLDER, or None if it
    names a real file (or none, because the env file sets it)."""
    if settings.client_secrets:
        return None
    _, problem = _search_for_rerun(settings)
    if problem is None:
        return None
    placeholder = CLIENT_SECRETS_PLACEHOLDER
    return f"{problem}, so the command names {placeholder}: replace {placeholder} with your client file"


def sign_in_command(
    settings: Settings,
    script_dir: str,
    environ=None,
    executable: Optional[str] = None,
) -> str:
    """The shell command that repeats a refused run interactively, so it signs
    in, caches the token where the scheduled run looks for it, and writes the
    same files.

    ``EYS_NON_INTERACTIVE=0`` beats a ``1`` in the env file. The env file that
    was read is pinned as ``--env-file``. Each path setting is then carried
    over by where it came from, so the command does the same run from any
    shell and any directory:

    * from a flag, the environment or the default (cwd- or environment-
      dependent): pinned as an absolute flag;
    * from the env file: not pinned, the pinned env file supplies it again,
      unchanged (a 'single-quoted' ``$HOME`` stays literal; a flag would
      expand it). ``KEY=`` in front unsets a stray value in the terminal's
      environment, which would otherwise beat the file;
    * no client file set: the one the search finds now is pinned; with none
      or several, CLIENT_SECRETS_PLACEHOLDER is (see sign_in_hint()), so the
      rerun never searches a different cwd and signs in with another file.
    """
    prefix = [f"{ENV_NON_INTERACTIVE}=0"]
    flags: List[str] = []
    if settings.env_file:
        flags += ["--env-file", os.path.abspath(settings.env_file)]

    def carry(name: str, key: str, value: Optional[str]) -> None:
        if _from_env_file(settings, name, key):
            prefix.append(f"{key}=")
        elif value:
            flags.extend((f"--{name}", os.path.abspath(value)))

    carry("output-dir", ENV_OUTPUT_DIR, settings.output_dir)
    if settings.client_secrets:
        carry("client-secrets", ENV_CLIENT_SECRETS, settings.client_secrets)
    else:
        found, _ = _search_for_rerun(settings)
        flags += ["--client-secrets", os.path.abspath(found) if found else CLIENT_SECRETS_PLACEHOLDER]
    carry("token", ENV_TOKEN_PATH, settings.token_path)
    parts = [*prefix, *launcher(script_dir, environ, executable), *flags]
    return " ".join(shlex.quote(part) for part in parts)


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------


def format_summary(result: MergeResult, dry_run: bool, show_moved: bool = False) -> str:
    """Per-file summary lines, then warnings. ``show_moved`` (--apply-overrides)
    adds the ``moved in`` count; without the flag nothing can move, and the
    lines stay exactly as they were before the flag existed."""
    out = []
    for cat in CATEGORIES:
        s = result.summary[cat]
        out.append(
            f"{FILENAMES[cat]}: {s.total} channels, +{len(s.added)} added, "
            f"{len(s.newly_missing)} newly missing, {len(s.still_missing)} still missing, "
            f"{len(s.restored)} restored, {len(s.renamed)} renamed"
            + (f", {len(s.moved)} moved in" if show_moved else "")
        )
    for w in result.warnings:
        out.append(f"warning: {w}")
    if dry_run:
        out.append("dry run: no files written")
    return "\n".join(out)


def _port(value: str) -> int:
    """argparse type for --auth-port: 0 (random) or a TCP port 1-65535."""
    try:
        port = int(value)
    except ValueError:
        port = -1
    if not 0 <= port <= 65535:
        raise argparse.ArgumentTypeError(f"must be a port number 0-65535, got {value!r}")
    return port


HELP_EPILOG = """\
examples:
  export-youtube-subscriptions --output-dir ~/notes/youtube
  export-youtube-subscriptions --output-dir ~/notes/youtube --dry-run -v

  # headless host: on your laptop run `ssh -L 8765:localhost:8765 <host>`,
  # then in that session run the line below and open the printed URL locally
  export-youtube-subscriptions --no-browser --auth-port 8765

  # cron or a container: never wait for a sign-in; exit 3 if one is needed
  export-youtube-subscriptions --non-interactive
"""


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="export-youtube-subscriptions",
        description="Export your YouTube subscriptions to musicians.md and youtubers.md.",
        epilog=HELP_EPILOG,
        # Keeps the example lines as written; argument help is still wrapped.
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument(
        "--output-dir",
        default=None,
        help=f"directory for the .md files; created if missing (default: ${ENV_OUTPUT_DIR}, else cwd)",
    )
    p.add_argument(
        "--client-secrets",
        default=None,
        help=f"OAuth Desktop client JSON (default: ${ENV_CLIENT_SECRETS}, else the one {CLIENT_SECRETS_GLOB} "
        "file in the current directory, else in the executable's directory; several in one place is an error)",
    )
    p.add_argument(
        "--token",
        default=None,
        help=f"cached OAuth token path (default: ${ENV_TOKEN_PATH}, else $XDG_CONFIG_HOME or ~/.config"
        "/export-youtube-subscriptions/token.json)",
    )
    p.add_argument(
        "--env-file",
        metavar="PATH",
        default=None,
        help=f"env file with EYS_* settings (default: ${ENV_FILE_VAR}, else {ENV_FILENAME} next to the "
        "executable, else ~/.config/export-youtube-subscriptions/; must exist when given explicitly)",
    )
    p.add_argument("--no-browser", action="store_true", help="print the auth URL instead of opening a browser")
    p.add_argument(
        "--auth-port",
        metavar="PORT",
        type=_port,
        default=0,
        help="local port that receives Google's sign-in redirect (default: 0, a random free port); "
        "set it on a headless host so it can be forwarded with ssh -L",
    )
    p.add_argument(
        "--auth-bind",
        metavar="ADDR",
        default=None,
        help=f"IPv4 address or hostname the sign-in server listens on (default: ${ENV_AUTH_BIND}, else "
        f"{DEFAULT_AUTH_BIND}); the redirect URL stays http://localhost:PORT/. 0.0.0.0 is for a container "
        "with a published port; on a host it opens the port to your network",
    )
    p.add_argument(
        "--non-interactive",
        action="store_true",
        help=f"never start a browser sign-in (cron, containers): if the cached token is missing or can't be "
        f"refreshed, exit {EXIT_SIGN_IN_REQUIRED} with the command to run by hand "
        f"(default: ${ENV_NON_INTERACTIVE}: {'/'.join(TRUE_WORDS)} turns it on)",
    )
    p.add_argument("--dry-run", action="store_true", help="print the summary without writing files")
    p.add_argument(
        "--allow-empty",
        action="store_true",
        help="allow an empty subscription list to mark every listed channel missing (implies --allow-drop)",
    )
    p.add_argument(
        "--allow-drop",
        action="store_true",
        help=f"allow more than max({DROP_THRESHOLD.floor}, {DROP_THRESHOLD.percent}%%) of the listed channels "
        "to be newly marked missing in one run",
    )
    p.add_argument(
        "--apply-overrides",
        action="store_true",
        help=f"move channels already listed in the wrong file to the end of the file {OVERRIDES_FILENAME} "
        "names for them (default: only warn)",
    )
    p.add_argument(
        "--from-json",
        metavar="PATH",
        help="read subscriptions from a JSON fixture instead of the API (testing)",
    )
    p.add_argument("--date", help="override today's date YYYY-MM-DD for markers (testing)")
    p.add_argument("-v", "--verbose", action="store_true", help="list affected channel ids")
    return p


def main(
    argv: Optional[Sequence[str]] = None,
    fetch=None,
    environ=None,
    script_dir: Optional[str] = None,
    youtube=None,
) -> int:
    """CLI entry. ``environ``/``script_dir`` are injectable so tests never read
    the developer's real env file or environment; ``youtube`` injects the API
    resource (a fake in tests) in place of OAuth + the real client, and
    ``fetch`` replaces the whole subscription source."""
    args = build_parser().parse_args(argv)
    today = args.date or _dt.date.today().isoformat()
    try:
        # The regex pins the form (3.11+ fromisoformat also takes 20261115);
        # fromisoformat rejects impossible dates such as 2026-02-30.
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", today):
            raise ValueError("wrong form")
        _dt.date.fromisoformat(today)
    except ValueError:
        print(f"error: --date must be a real date as YYYY-MM-DD, got {today!r}", file=sys.stderr)
        return 2
    script_dir = script_dir if script_dir is not None else default_script_dir()
    try:
        settings = resolve_settings(args, environ, script_dir)
    except (EnvFileError, UsageError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    if settings.unknown_keys:
        keys = ", ".join(settings.unknown_keys)
        print(f"warning: {settings.env_file}: ignoring unknown key(s): {keys}", file=sys.stderr)
    out_dir = settings.output_dir
    client_secrets = ClientSecretsLocator(
        settings.client_secrets, settings.sources["client-secrets"], settings.client_secrets_search
    )
    if os.path.exists(out_dir) and not os.path.isdir(out_dir):
        print(f"error: output dir {out_dir!r} exists and is not a directory", file=sys.stderr)
        return 2

    try:  # before the fetch: a config typo shouldn't cost API quota
        overrides = load_overrides(out_dir)
    except OverridesError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    # Also before the fetch, so an unreadable file fails without spending quota
    # or opening a browser sign-in. The files are then held in memory across
    # the fetch: hand edits made to them during a slow interactive sign-in are
    # overwritten by this run's write.
    try:
        existing = load_existing(out_dir)
    except (OSError, UnicodeDecodeError) as e:  # unreadable, a directory, not UTF-8
        print(f"error: cannot read the existing files in {out_dir!r}: {e}", file=sys.stderr)
        return 2

    try:
        if fetch is not None:
            channels = fetch()
        elif args.from_json:
            channels = load_json_channels(args.from_json)
        else:
            channels = fetch_from_api(
                client_secrets,
                settings.token_path,
                not args.no_browser,
                youtube=youtube,
                auth_port=args.auth_port,
                interactive=not settings.non_interactive,
                auth_bind=settings.auth_bind,
            )
    except SignInRequiredError as e:  # before the fetch and any write: nothing touched
        hint = sign_in_hint(settings)
        print(
            f"error: {e.reason}; the token needs a fresh interactive sign-in and --non-interactive is set "
            f"(from {settings.sources['non-interactive']}); {hint + '; ' if hint else ''}run once by hand: "
            f"{sign_in_command(settings, script_dir, environ)}",
            file=sys.stderr,
        )
        return EXIT_SIGN_IN_REQUIRED
    except UsageError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    except Exception as e:  # API/auth/network errors: report, don't touch files
        print(f"error: failed to fetch subscriptions: {type(e).__name__}: {e}", file=sys.stderr)
        return 1

    try:
        result = merge(
            existing,
            channels,
            today,
            overrides,
            allow_empty=args.allow_empty,
            categorize=make_categorizer(overrides),
            # A dry run writes nothing, so it reports the full result and warns
            # below instead of refusing.
            allow_drop=args.allow_drop or args.dry_run,
            apply_overrides=args.apply_overrides,
        )
    except EmptySubscriptionsError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    except DropGuardError as e:  # raised before anything is created or written
        print(f"error: {e}; refusing to write (pass --allow-drop if this is real)", file=sys.stderr)
        return 2
    if args.dry_run and not (args.allow_drop or args.allow_empty):
        tripped = check_drop(result.summary)
        if tripped:
            result.warnings.append(f"{tripped}; a real run would refuse without --allow-drop")

    created_dir = False
    if not args.dry_run:
        # Created only after a successful fetch + merge, so an auth/API failure
        # never leaves an empty directory behind.
        if not os.path.isdir(out_dir):
            try:
                os.makedirs(out_dir, exist_ok=True)
            except OSError as e:
                print(f"error: cannot create output dir {out_dir!r}: {e}", file=sys.stderr)
                return 2
            created_dir = True
        # Both files are staged before either is replaced, and the renames are
        # ordered so a moved line is never in neither file (see plan_writes).
        steps = []
        for cat, lines in plan_writes(result):
            path = os.path.join(out_dir, FILENAMES[cat])
            if not lines and not os.path.exists(path):
                continue  # don't create empty files
            steps.append((path, join_lines(lines)))
        try:
            write_files(steps)
        except WriteError as e:
            # Say which one failed so a half-applied run is easy to spot.
            print(f"error: cannot write {e.path!r}: {e}", file=sys.stderr)
            if result.moves:
                # Full lines, not IDs: a channel you no longer follow can't be
                # fetched again, so its stored name and date exist only here.
                print(
                    "error: --apply-overrides did not finish; each moved line is in at least one file, "
                    "maybe both. Rerun with --apply-overrides to finish, or check these lines by hand:",
                    file=sys.stderr,
                )
                for source, target, line in result.moves:
                    print(f"error:   {FILENAMES[source]} -> {FILENAMES[target]}: {line}", file=sys.stderr)
            return 2

    print(f"env file: {settings.env_file or 'none'}")
    note = ""
    if created_dir:
        note = ", created"
    elif args.dry_run and not os.path.isdir(out_dir):
        note = ", does not exist yet; would be created"
    print(f"output dir: {os.path.abspath(out_dir)} (from {settings.sources['output-dir']}{note})")
    print(f"client secrets: {client_secrets.describe()}")
    print(f"fetched {len(channels)} subscriptions")
    print(format_summary(result, args.dry_run, show_moved=args.apply_overrides))
    if args.verbose:
        print(f"  token: {settings.token_path} (from {settings.sources['token']})")
        non_interactive = "on" if settings.non_interactive else "off"
        print(f"  non-interactive: {non_interactive} (from {settings.sources['non-interactive']})")
        for cat in CATEGORIES:
            s = result.summary[cat]
            for label, ids in (
                ("added", s.added),
                ("newly missing", s.newly_missing),
                ("restored", s.restored),
                ("renamed", s.renamed),
                ("moved in", s.moved),
            ):
                for cid in ids:
                    print(f"  {FILENAMES[cat]} {label}: {cid}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
