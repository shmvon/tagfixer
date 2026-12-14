#!/usr/bin/env python3
"""Interactive album tag fixer.

Scans ./input for album subfolders. For each album it shows the current tag
state in a table, asks how to treat the metadata, applies the tag edits with
mutagen, and moves the album to ./output. Choices for one album become the
defaults for the next.

Paths are relative to the current directory unless given on the command line:
    python tagfixer.py [--input input] [--output output] [--state state.json]

Optionally looks up the album on MusicBrainz. Its year and genre are offered as
suggestions; a tag only changes when you confirm it.

All output is indented by two tabs.
"""

import argparse
import itertools
import json
import re
import shutil
import string
import sys
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace

import musicbrainz

from mutagen.easyid3 import EasyID3
from mutagen.flac import FLAC
from mutagen.id3 import ID3
from mutagen.id3 import ID3NoHeaderError
from mutagen.id3 import COMM, TPOS, TRCK
from mutagen.mp4 import MP4
from mutagen.mp4 import MP4Tags

AUDIO_EXTS = {".m4a", ".mp4", ".m4b", ".mp3", ".flac"}
_TRACK_RE = re.compile(r"^(\d{1,3})\s*[-._]\s*(.*)$")
INDENT = "\t\t"  # put in front of every output line
ALBUM_GAP = "\n" * 5  # extra blank lines before each new album


class IndentedStdout:
    """Wraps stdout and writes INDENT at the start of every non-empty line.

    A carriage return also counts as a line start, so '\\r' overwrites stay indented.
    """

    def __init__(self, stream):
        self._stream = stream
        self.at_line_start = True

    def write(self, text):
        for part in re.split(r"([\r\n])", text):
            if part in ("\r", "\n"):
                self._stream.write(part)
                self.at_line_start = True
            elif part:
                if self.at_line_start:
                    self._stream.write(INDENT)
                    self.at_line_start = False
                self._stream.write(part)
        return len(text)

    def flush(self):
        self._stream.flush()

    def __getattr__(self, name):  # fileno, isatty, encoding, … from the real stream
        return getattr(self._stream, name)


def _snip(v, n=34):
    s = str(v)
    return s if len(s) <= n else s[: n - 1] + "…"


def _fmt_trk(n, t):
    n = f"{n:02d}" if n else "—"
    t = f"{t:02d}" if t else "—"
    return f"{n}/{t}"


def _first(vals):
    if not vals:
        return None
    v = vals[0]
    return v.decode("utf-8", "replace") if isinstance(v, bytes) else v


def _mp4_pair(vals):
    if not vals:
        return (None, None)
    v = vals[0]
    if isinstance(v, tuple) and len(v) == 2:
        return tuple(v)
    if isinstance(v, int):
        return (v, 0)
    if isinstance(v, list) and v:
        return _mp4_pair(v[:1])
    return (None, None)


def _uniform(vals):
    vals = list(vals)
    present = [v for v in vals if v is not None and str(v).strip()]
    if len(present) == len(vals) and len(set(present)) == 1:
        return present[0]
    return None


def render_table(headers, rows, max_widths=None, right=None):
    ncols = len(headers)
    sep = "  "
    # room left after the INDENT and the two-space table margin
    avail = shutil.get_terminal_size((120, 24)).columns - len(INDENT.expandtabs()) - 2
    right = {headers.index(h) for h in (right or ())}
    maxw = max_widths or {}
    maxw = {i: maxw[headers[i]] for i in range(ncols) if headers[i] in maxw}
    cells = [[str(c) for c in row] for row in rows]

    widths = []
    for i in range(ncols):
        w = max(len(headers[i]), max((len(r[i]) for r in cells), default=0))
        widths.append(min(w, maxw.get(i, w)))
    order = sorted(range(ncols), key=lambda i: widths[i], reverse=True)
    while sum(widths) + len(sep) * (ncols - 1) > avail:
        shrank = False
        for i in order:
            if widths[i] > 1:
                widths[i] -= 1
                shrank = True
                break
        if not shrank:
            break

    def fmt(cell, i):
        s = _snip(cell, widths[i])
        return s.rjust(widths[i]) if i in right else s.ljust(widths[i])

    out = [sep.join(fmt(headers[i], i) for i in range(ncols))]
    out.append(sep.join("-" * widths[i] for i in range(ncols)))
    for r in cells:
        out.append(sep.join(fmt(r[i], i) for i in range(ncols)))
    return out


@dataclass
class Info:
    track_num: int | None = None
    track_total: int | None = None
    title: str | None = None
    artist: str | None = None
    album: str | None = None
    album_artist: str | None = None
    year: str | None = None
    genre: str | None = None
    disc_num: int | None = None
    disc_total: int | None = None
    comments: list = field(default_factory=list)
    error: str = ""


def parse_filename(stem):
    track = None
    rest = stem
    m = _TRACK_RE.match(stem)
    if m:
        track = int(m.group(1))
        rest = m.group(2).strip()
    parts = [p.strip() for p in re.split(r"\s*-\s*", rest) if p.strip()]
    if not parts:
        return track, None, None
    if len(parts) == 1:
        title = parts[0]
        artist = None
    else:
        title = " - ".join(parts[:-1])
        artist = parts[-1]
    return track, title, artist


def read_mp4(path):
    mp = MP4(path)
    tags = mp.tags or {}
    inf = Info()
    inf.title = _first(tags.get("\xa9nam"))
    inf.artist = _first(tags.get("\xa9ART"))
    inf.album = _first(tags.get("\xa9alb"))
    inf.album_artist = _first(tags.get("aART"))
    inf.year = _first(tags.get("\xa9day"))
    inf.genre = _first(tags.get("\xa9gen"))  # mutagen also maps the numeric 'gnre' here
    n, t = _mp4_pair(tags.get("trkn"))
    if n and n > 0:
        inf.track_num = n
    if t and t > 0:
        inf.track_total = t
    n, t = _mp4_pair(tags.get("disk"))
    if n and n > 0:
        inf.disc_num = n
    if t and t > 0:
        inf.disc_total = t
    inf.comments = [c for c in (tags.get("\xa9cmt") or []) if str(c).strip()]
    return inf


def _split_slash(val):
    if not val:
        return None, None
    a, _, b = str(val).partition("/")
    num = int(a) if a.strip().isdigit() else None
    tot = int(b) if b.strip().isdigit() else None
    return num, tot


def _id3_num_pair(frame):
    if frame is None:
        return None, None
    text = str(frame.text[0]) if frame.text else ""
    return _split_slash(text)


def _cast_disc(raw):
    num, tot = _split_slash(raw)
    if num is None and tot is None:
        raise ValueError(raw)
    return (num or 0, tot or 0)


def read_id3(path):
    inf = Info()
    try:
        easy = EasyID3(path)
    except ID3NoHeaderError:
        return inf
    inf.title = _first(easy.get("title"))
    inf.artist = _first(easy.get("artist"))
    inf.album = _first(easy.get("album"))
    inf.album_artist = _first(easy.get("albumartist"))
    inf.year = _first(easy.get("date"))
    inf.genre = _first(easy.get("genre"))
    raw = ID3(path)
    tr_num, tr_tot = _id3_num_pair(raw.get("TRCK"))
    if tr_num is not None:
        inf.track_num = tr_num
    if tr_tot is not None:
        inf.track_total = tr_tot
    ds_num, ds_tot = _id3_num_pair(raw.get("TPOS"))
    if ds_num is not None:
        inf.disc_num = ds_num
    if ds_tot is not None:
        inf.disc_total = ds_tot
    for key in raw.keys():
        if key.startswith("COMM"):
            for txt in raw[key].text:
                if str(txt).strip():
                    inf.comments.append(str(txt))
    return inf


def read_flac(path):
    fl = FLAC(path)
    inf = Info()

    def g(k):
        return _first(fl.get(k))

    inf.title = g("title")
    inf.artist = g("artist")
    inf.album = g("album")
    inf.album_artist = g("albumartist")
    inf.year = g("date")
    inf.genre = g("genre")
    tr = g("tracknumber")
    if tr:
        num, tot = _split_slash(tr)
        if num is not None:
            inf.track_num = num
        if tot is not None:
            inf.track_total = tot
        elif str(tr).isdigit():
            inf.track_num = int(tr)
    tt = g("tracktotal")
    if tt and str(tt).isdigit():
        inf.track_total = int(tt)
    dn = g("discnumber")
    dt = g("disctotal")
    if dn and str(dn).isdigit():
        inf.disc_num = int(dn)
    if dt and str(dt).isdigit():
        inf.disc_total = int(dt)
    inf.comments = [c for c in (fl.get("comment") or []) if str(c).strip()]
    return inf


def read_info(path):
    ext = path.suffix.lower()
    try:
        if ext in (".m4a", ".mp4", ".m4b"):
            return read_mp4(path)
        if ext == ".mp3":
            return read_id3(path)
        if ext == ".flac":
            return read_flac(path)
    except Exception as exc:
        inf = Info()
        inf.error = str(exc)
        return inf
    return None


class Changes:
    def __init__(self):
        self.track_num = None
        self.track_total = None
        self.title = None
        self.artist = None
        self.album = None
        self.album_artist = None
        self.year = None
        self.disc_num = None
        self.disc_total = None
        self.genre = None
        self.comment = None  # new comment text that replaces all comments
        self.remove_comments = False

    @property
    def empty(self):
        vals = (
            self.track_num,
            self.track_total,
            self.title,
            self.artist,
            self.album,
            self.album_artist,
            self.year,
            self.disc_num,
            self.disc_total,
            self.genre,
            self.comment,
        )
        return all(v is None for v in vals) and not self.remove_comments


def write_mp4(path, ch):
    mp = MP4(path)
    if mp.tags is None:
        mp.add_tags()
    tags = mp.tags
    if ch.title is not None:
        tags["\xa9nam"] = [ch.title]
    if ch.artist is not None:
        tags["\xa9ART"] = [ch.artist]
    if ch.album is not None:
        tags["\xa9alb"] = [ch.album]
    if ch.album_artist is not None:
        tags["aART"] = [ch.album_artist]
    if ch.year is not None:
        tags["\xa9day"] = [ch.year]
    if ch.track_num is not None or ch.track_total is not None:
        n, t = _mp4_pair(tags.get("trkn"))
        num = ch.track_num if ch.track_num is not None else (n or 0)
        tot = ch.track_total if ch.track_total is not None else (t or 0)
        tags["trkn"] = [(num, tot)]
    if ch.disc_num is not None or ch.disc_total is not None:
        n, t = _mp4_pair(tags.get("disk"))
        num = ch.disc_num if ch.disc_num is not None else (n or 0)
        tot = ch.disc_total if ch.disc_total is not None else (t or 0)
        tags["disk"] = [(num, tot)]
    if ch.genre is not None:
        tags.pop("gnre", None)
        tags["\xa9gen"] = [ch.genre]
    if ch.remove_comments:
        tags.pop("\xa9cmt", None)
    if ch.comment is not None:
        tags["\xa9cmt"] = [ch.comment]
    mp.save()


def write_id3(path, ch):
    try:
        easy = EasyID3(path)
    except ID3NoHeaderError:
        easy = EasyID3()
    if ch.title is not None:
        easy["title"] = [ch.title]
    if ch.artist is not None:
        easy["artist"] = [ch.artist]
    if ch.album is not None:
        easy["album"] = [ch.album]
    if ch.album_artist is not None:
        easy["albumartist"] = [ch.album_artist]
    if ch.year is not None:
        easy["date"] = [ch.year]
    if ch.genre is not None:
        easy["genre"] = [ch.genre]
    easy.save(path)
    raw = ID3(path)
    trck_old = _id3_num_pair(raw.get("TRCK"))
    if ch.track_num is not None or ch.track_total is not None:
        num = ch.track_num if ch.track_num is not None else trck_old[0]
        tot = ch.track_total if ch.track_total is not None else trck_old[1]
        if tot is not None:
            raw.setall("TRCK", [TRCK(encoding=3, text=f"{num if num else 0}/{tot}")])
        else:
            raw.setall("TRCK", [TRCK(encoding=3, text=str(num if num else 0))])
    tpos_old = _id3_num_pair(raw.get("TPOS"))
    if ch.disc_num is not None or ch.disc_total is not None:
        num = ch.disc_num if ch.disc_num is not None else tpos_old[0]
        tot = ch.disc_total if ch.disc_total is not None else tpos_old[1]
        if tot is not None:
            raw.setall("TPOS", [TPOS(encoding=3, text=f"{num if num else 0}/{tot}")])
        else:
            raw.setall("TPOS", [TPOS(encoding=3, text=str(num if num else 0))])
    if ch.remove_comments or ch.comment is not None:
        for key in list(raw.keys()):
            if key.startswith("COMM"):
                del raw[key]
    if ch.comment is not None:
        raw.add(COMM(encoding=3, lang="eng", desc="", text=[ch.comment]))
    raw.save()


def write_flac(path, ch):
    fl = FLAC(path)
    if ch.title is not None:
        fl["title"] = [ch.title]
    if ch.artist is not None:
        fl["artist"] = [ch.artist]
    if ch.album is not None:
        fl["album"] = [ch.album]
    if ch.album_artist is not None:
        fl["albumartist"] = [ch.album_artist]
    if ch.year is not None:
        fl["date"] = [ch.year]
    if ch.track_num is not None:
        fl["tracknumber"] = [str(ch.track_num)]
    if ch.track_total is not None:
        fl["tracktotal"] = [str(ch.track_total)]
    if ch.disc_num is not None:
        fl["discnumber"] = [str(ch.disc_num)]
    if ch.disc_total is not None:
        fl["disctotal"] = [str(ch.disc_total)]
    if ch.genre is not None:
        fl["genre"] = [ch.genre]
    if ch.remove_comments:
        fl.pop("comment", None)
    if ch.comment is not None:
        fl["comment"] = [ch.comment]
    fl.save()


def write_changes(path, ch):
    ext = path.suffix.lower()
    if ext in (".m4a", ".mp4", ".m4b"):
        write_mp4(path, ch)
    elif ext == ".mp3":
        write_id3(path, ch)
    elif ext == ".flac":
        write_flac(path, ch)
    else:
        raise ValueError(f"unsupported extension {ext}")


def build_changes(info, parsed, opts, album_count):
    ch = Changes()
    p_track, p_title, p_artist = parsed
    if opts.fill:
        if p_track is not None and info.track_num is None:
            ch.track_num = p_track
        if p_title and not info.title:
            ch.title = p_title
        if p_artist and not info.artist:
            ch.artist = p_artist
    if opts.set_total:
        target = opts.track_total if opts.track_total is not None else album_count
        if info.track_total != target:
            ch.track_total = target
    if opts.year is not None and info.year != opts.year:
        ch.year = opts.year
    if opts.album_artist and not info.album_artist:
        ch.album_artist = opts.album_artist
    if opts.set_disc:
        n = opts.disc_num if opts.disc_num is not None else 1
        t = opts.disc_total if opts.disc_total is not None else 1
        if not (info.disc_num == n and info.disc_total == t):
            ch.disc_num = n
            ch.disc_total = t
    if opts.genre is not None and info.genre != opts.genre:
        ch.genre = opts.genre
    if opts.comment == "" and info.comments:
        ch.remove_comments = True
    elif opts.comment and info.comments != [opts.comment]:
        ch.comment = opts.comment
    return ch


def verify(entries_written):
    ok = 0
    bad = []
    for e, ch in entries_written:
        inf = read_info(e.path)
        good = True
        if inf.error:
            good = False
        if ch.title is not None and inf.title != ch.title:
            good = False
        if ch.year is not None and inf.year != ch.year:
            good = False
        if ch.album_artist is not None and inf.album_artist != ch.album_artist:
            good = False
        if ch.track_num is not None and inf.track_num != ch.track_num:
            good = False
        if ch.track_total is not None and inf.track_total != ch.track_total:
            good = False
        if ch.disc_num is not None and inf.disc_num != ch.disc_num:
            good = False
        if ch.genre is not None and inf.genre != ch.genre:
            good = False
        if ch.remove_comments and ch.comment is None and inf.comments:
            good = False
        if ch.comment is not None and inf.comments != [ch.comment]:
            good = False
        if good:
            ok += 1
        else:
            bad.append(e.path.name)
    return ok, bad


def _common(vals):
    counts = {}
    for v in vals:
        counts[v] = counts.get(v, 0) + 1
    best = None
    best_n = 0
    for v in vals:
        if counts[v] > best_n:
            best = v
            best_n = counts[v]
    return best


def ask(prompt, default, edit=False):
    tag = "Y/n" if default else "y/N"
    if edit:
        tag += "/edit"
    hint = "y/n/edit" if edit else "y/n"
    while True:
        raw = _input(f"{prompt} ({tag}): ").lower()
        if raw == "":
            ans = bool(default)
        elif raw in ("y", "yes"):
            ans = True
        elif raw in ("n", "no"):
            ans = False
        elif edit and raw in ("e", "edit"):
            print("  → edit")
            return EDIT
        else:
            print(f"  Please answer {hint}, or press Enter for the default.")
            continue
        print(f"  → {'Yes' if ans else 'No'}")
        return ans


EDIT = "edit"


def ask_value(prompt, default=None, cast=str):
    while True:
        raw = _input(prompt)
        if raw.lower() in ("n", "no", "skip"):
            print("  → skipped")
            return None
        if raw == "" and default is None:
            print("  Please enter a value, or 'n' to skip.")
            continue
        try:
            val = cast(raw if raw else str(default))
        except (ValueError, TypeError):
            print("  Please enter a valid value, or 'n' to skip.")
            continue
        shown = "/".join(map(str, val)) if isinstance(val, tuple) else val
        print(f"  → {shown}")
        return val


def _input(prompt):
    """All questions go through here: the prompt is printed (so it gets the INDENT),
    then the answer is read. Ctrl-C or end of input quits."""
    print(prompt, end="", flush=True)
    try:
        raw = input()
    except (EOFError, KeyboardInterrupt):
        print()
        sys.exit(0)
    if isinstance(sys.stdout, IndentedStdout):
        sys.stdout.at_line_start = True  # Enter moved the cursor to a new line
    return raw.strip()


def ask_year_required(label):
    """Ask for a 4-digit year; 'n' means no year. Returns str or None."""
    while True:
        raw = _input(f"{label}: ").lower()
        if raw in ("n", "no"):
            print("  → no year")
            return None
        if re.fullmatch(r"\d{4}", raw):
            print(f"  → {raw}")
            return raw
        print("  Please enter a 4-digit year, or 'n' for no year.")


def ask_set_year(derived, source, default, step=""):
    """Y/n/year prompt. A 4-digit answer is the year itself (implicit edit).

    Returns the year to set, or None for no year. Y uses the derived year.
    """
    if derived:
        label = f"{step}Set album year to {derived} (from {source})?"
    else:
        label = f"{step}Set album year? (no year found on MusicBrainz, in names or in tags)"
    tag = "Y/n/year" if default else "y/N/year"
    while True:
        raw = _input(f"{label} ({tag}): ").lower()
        if re.fullmatch(r"\d{4}", raw):
            print(f"  → {raw}")
            return raw
        if raw == "":
            yes = bool(default)
        elif raw in ("y", "yes"):
            yes = True
        elif raw in ("n", "no"):
            yes = False
        else:
            print("  Please answer y, n, or a 4-digit year, or press Enter for the default.")
            continue
        if not yes:
            print("  → no year")
            return None
        if derived:
            print(f"  → {derived}")
            return derived
        return ask_year_required("  Album year")


def _yes_no(raw, default):
    """True/False for an empty, y or n answer; None for anything else."""
    if raw == "":
        return bool(default)
    if raw.lower() in ("y", "yes"):
        return True
    if raw.lower() in ("n", "no"):
        return False
    return None


def ask_set_genre(suggested, source, default, step=""):
    """Y/n/genre prompt. Any other answer is the genre itself (implicit edit).

    Returns the genre to set, or None to leave the genre as it is.
    """
    if suggested:
        label = f'{step}Set genre to "{suggested}" (from {source})?'
    else:
        label = f"{step}Set genre? (no genre found on MusicBrainz or in tags)"
    tag = "Y/n/genre" if default else "y/N/genre"
    raw = _input(f"{label} ({tag}): ")
    yes = _yes_no(raw, default)
    if yes is None:
        print(f'  → "{raw}"')
        return raw
    if not yes:
        print("  → genre unchanged")
        return None
    if suggested:
        print(f'  → "{suggested}"')
        return suggested
    return ask_value("  Genre: ", None)


def ask_comments(default, step=""):
    """Y/n/comment prompt. Any other answer is the new comment (implicit edit).

    Returns "" to remove all comments, the new comment to replace them, or None to keep them.
    """
    tag = "Y/n/comment" if default else "y/N/comment"
    raw = _input(f"{step}Remove comments? Or type a comment to replace them ({tag}): ")
    yes = _yes_no(raw, default)
    if yes is None:
        print(f'  → comment "{raw}"')
        return raw
    print("  → remove" if yes else "  → keep")
    return "" if yes else None


_YEAR_RE = re.compile(r"(?<!\d)(?:19|20)\d{2}(?!\d)")


def year_in_text(text):
    """A year in text; a parenthesised one, as in 'Album (1999)', wins."""
    m = re.search(r"\(((?:19|20)\d{2})\)", text)
    if m:
        return m.group(1)
    m = _YEAR_RE.search(text)
    return m.group(0) if m else None


def derive_year(folder_name, entries):
    """(year, source) from the folder name, then file names, then existing tags."""
    year = year_in_text(folder_name)
    if year:
        return year, "folder name"
    year = _common([y for y in (year_in_text(e.path.stem) for e in entries) if y])
    if year:
        return year, "file names"
    tag_years = []
    for e in entries:
        m = re.match(r"\s*(\d{4})", str(e.info.year or ""))
        if m and m.group(1) != "0000":
            tag_years.append(m.group(1))
    year = _common(tag_years)
    return (year, "existing tags") if year else (None, None)


def ask_apply(prompt):
    """Final confirmation. Returns 'apply', 'skip' or 'restart'."""
    while True:
        raw = _input(f"{prompt} (Y/n/r): ").lower()
        if raw in ("", "y", "yes"):
            print("  → Yes")
            return "apply"
        if raw in ("n", "no"):
            print("  → No")
            return "skip"
        if raw in ("r", "restart"):
            print("  → restart this folder")
            return "restart"
        print("  Please answer y, n, or r (restart this folder), or press Enter for Yes.")


def guess_artist_album(folder_name, entries):
    """Best guess of (artist, album) for the online lookup."""
    album = _common([e.info.album for e in entries if e.info.album])
    artist = (
        _common([e.info.album_artist for e in entries if e.info.album_artist])
        or _common([e.info.artist for e in entries if e.info.artist])
        or _common([e.parsed[2] for e in entries if e.parsed[2]])
    )
    if not album:
        name = musicbrainz.strip_brackets(folder_name)
        if " - " in name:
            left, right = (s.strip() for s in name.split(" - ", 1))
            if artist is None or musicbrainz.normalize(left) == musicbrainz.normalize(artist):
                artist = artist or left
                name = right
        album = name
    return artist, album


def show_online(folder_name, entries):
    """Print the main MusicBrainz facts for the album and return them (None if none).

    Never changes any value; the year and genre are only offered as suggestions."""
    artist, album = guess_artist_album(folder_name, entries)
    print("  MusicBrainz: looking up…", end="", flush=True)
    try:
        facts = musicbrainz.lookup_album(artist, album)
    except musicbrainz.MusicBrainzUnavailable:
        print("\r" + "  MusicBrainz: no connection, skipped".ljust(40))
        return None
    if facts is None:
        print("\r" + f'  MusicBrainz: no match for "{album}"'.ljust(40))
        return None
    bits = [f'"{facts.title}"', facts.artist]
    if facts.year:
        bits.append(f"first release {facts.year}")
    if facts.genres:
        bits.append("genres: " + ", ".join(facts.genres[:3]))
    print("\r" + ("  MusicBrainz: " + " · ".join(bits)).ljust(40))
    print(f"               {facts.url}")
    return facts


def missing_tracks(entries):
    """(highest track number, missing numbers) when there are fewer files than the
    highest track number, else None. Uses the file name number, then the tag."""
    nums = {e.parsed[0] or e.info.track_num for e in entries} - {None}
    if not nums or len(entries) >= max(nums):
        return None
    highest = max(nums)
    return highest, sorted(set(range(1, highest + 1)) - nums)


def suggest_year(folder_name, entries, facts):
    """(year, source): MusicBrainz first, then folder name, file names, existing tags.
    When MusicBrainz and the local year differ, the source names both."""
    local, local_source = derive_year(folder_name, entries)
    if facts and facts.year:
        mb = str(facts.year)
        if local and local != mb:
            return mb, f"MusicBrainz; {local_source}: {local}"
        return mb, "MusicBrainz"
    return local, local_source


def suggest_genre(entries, facts):
    """(genre, source): MusicBrainz top genre first, then the most common genre tag."""
    tag_genre = _common([e.info.genre for e in entries if e.info.genre])
    if facts and facts.genres:
        mb = string.capwords(facts.genres[0])  # MusicBrainz genres are lower case
        if tag_genre and tag_genre != mb:
            return mb, f'MusicBrainz; tags: "{tag_genre}"'
        return mb, "MusicBrainz"
    if tag_genre:
        return tag_genre, "existing tags"
    return None, None


def sort_key(e):
    tn = e.parsed[0] or e.info.track_num
    return (tn if tn is not None else float("inf"), e.path.name.lower())


def move_to_output(album, out_dir):
    dst = out_dir / album.name
    if dst.exists():
        n = 2
        while (out_dir / f"{album.name} ({n})").exists():
            n += 1
        dst = out_dir / f"{album.name} ({n})"
    shutil.move(str(album), str(dst))
    return dst


def build_tag_rows(entries, theaders, change_of=None, show_album=False, show_year=False, show_album_artist=False):
    rows = []
    for e in entries:
        inf = e.info
        ch = change_of.get(id(e)) if change_of else None
        num = ((ch.track_num if ch else None) or e.parsed[0] or inf.track_num)
        cell = {"#": f"{num:02d}" if num else "??"}
        title = (ch.title if ch else None) or inf.title
        artist = (ch.artist if ch else None) or inf.artist
        cell["Title"] = title or "—"
        cell["Artist"] = artist or "—"
        if show_album_artist:
            cell["AlbumArtist"] = (ch.album_artist if ch else None) or inf.album_artist or "—"
        if show_album:
            cell["Album"] = (ch.album if ch else None) or inf.album or "—"
        if show_year:
            cell["Year"] = (ch.year if ch else None) or inf.year or "—"
        t_num = (ch.track_num if ch else None) or inf.track_num
        t_tot = (ch.track_total if ch else None) or inf.track_total
        cell["Trk"] = _fmt_trk(t_num, t_tot)
        d_num = (ch.disc_num if ch else None) or inf.disc_num
        d_tot = (ch.disc_total if ch else None) or inf.disc_total
        cell["Disc"] = _fmt_trk(d_num, d_tot)
        if ch and ch.comment is not None:
            comments = [ch.comment]
        elif ch and ch.remove_comments:
            comments = []
        else:
            comments = inf.comments
        cell["Comment"] = comments[0] if comments else "—"
        if inf.error and not comments:
            cell["Comment"] = f"! {inf.error}"
        cell["File"] = e.path.name  # file name with extension
        rows.append([cell[h] for h in theaders])
    return rows


def process_album(album, out_dir, prefs, index, total_albums, online=False):
    files = [p for p in album.iterdir() if p.is_file() and p.suffix.lower() in AUDIO_EXTS]
    if not files:
        print(f"{ALBUM_GAP}\n[{index}/{total_albums}] {album.name}: no supported audio files, skipped.")
        return
    entries = []
    for p in files:
        parsed = parse_filename(p.stem)
        inf = read_info(p)
        entries.append(SimpleNamespace(path=p, parsed=parsed, info=inf))
    entries.sort(key=sort_key)
    count = len(entries)

    uniform_album = _uniform(e.info.album for e in entries)
    uniform_year = _uniform(e.info.year for e in entries)
    uniform_album_artist = _uniform(e.info.album_artist for e in entries)
    show_album = uniform_album is None
    show_year = uniform_year is None
    show_album_artist = uniform_album_artist is None
    theaders = ["#", "Title", "Artist"]
    if show_album_artist:
        theaders.append("AlbumArtist")
    if show_album:
        theaders.append("Album")
    if show_year:
        theaders.append("Year")
    theaders += ["Trk", "Disc", "Comment", "File"]

    print(ALBUM_GAP)
    print("=" * 72)
    print(f"[{index}/{total_albums}] ALBUM: {album.name}  ({count} audio files)")
    gap = missing_tracks(entries)
    if gap:
        highest, missing = gap
        print(f"  ! INCOMPLETE: {count} files, highest track number {highest}; "
              f"missing: {', '.join(map(str, missing)) or 'none (duplicate numbers)'}")
    bits = []
    if uniform_album:
        bits.append(f'album: "{uniform_album}"')
    if uniform_year:
        bits.append(f"year: {uniform_year}")
    if uniform_album_artist:
        bits.append(f'album artist: "{uniform_album_artist}"')
    tag_genres = sorted({e.info.genre for e in entries if e.info.genre})
    if tag_genres:
        bits.append("genre: " + ", ".join(f'"{g}"' for g in tag_genres))
    if bits:
        print("  " + "  ".join(bits))
    print("=" * 72)
    facts = show_online(album.name, entries) if online else None

    print("\n\n\nCurrent tags (— = missing):")
    rows = build_tag_rows(entries, theaders, show_album=show_album, show_year=show_year, show_album_artist=show_album_artist)
    maxw = {"#": 3, "Title": 40, "Artist": 24, "AlbumArtist": 24, "Album": 16, "Year": 6, "Trk": 7, "Disc": 5, "Comment": 44, "File": 48}
    for line in render_table(theaders, rows, max_widths=maxw, right={"#", "Trk", "Disc"}):
        print(f"  {line}")
    for e in entries:
        if e.info.error:
            print(f"  ! {e.path.name}: {e.info.error}")

    year_default, year_source = suggest_year(album.name, entries, facts)
    genre_default, genre_source = suggest_genre(entries, facts)
    fname_artists = [e.parsed[2] for e in entries if e.parsed[2]]
    aa_src = fname_artists or [e.info.artist for e in entries if e.info.artist]

    while True:
        step = itertools.count(1)  # input steps are numbered per album (again on restart)
        opts = ask_options(album, entries, count, prefs, year_default, year_source, aa_src,
                           genre_default, genre_source, step)
        remember_prefs(prefs, opts)
        plan = [(e, build_changes(e.info, e.parsed, opts, count)) for e in entries]
        plan = [(e, ch) for e, ch in plan if not ch.empty]
        show_plan(entries, plan, opts, count, theaders, maxw, show_album, show_year, show_album_artist)
        print()
        decision = ask_apply(f"{next(step)}. Apply these changes and move this album to output/")
        if decision != "restart":
            break
        print("\nRestarting this folder. Your previous answers are the defaults.\n")

    if decision == "skip":
        print("  Skipped; album stays in input/.")
        return
    errors = []
    for e, ch in plan:
        try:
            write_changes(e.path, ch)
        except Exception as exc:
            errors.append(f"{e.path.name}: {exc}")
    if plan:
        ok, bad = verify(plan)
        print(f"  Verified {ok}/{len(plan)} files" + (f"   problems: {', '.join(bad)}" if bad else ""))
    for err in errors:
        print(f"  ! {err}")
    dst = move_to_output(album, out_dir)
    print(f"  Moved album to: {dst}")


def ask_options(album, entries, count, prefs, year_default, year_source, aa_src,
                genre_default, genre_source, step):
    """Ask how to treat this album's metadata. Previous answers are the defaults.

    step yields the number shown in front of each question."""
    def n():
        return f"{next(step)}. "

    fill = ask(f"{n()}Fill missing track number / title / artist from filename?", prefs.get("fill", False))
    ans = ask(f"{n()}Set total track count to {count}?", prefs.get("set_total", True), edit=True)
    if ans == EDIT:
        track_total = ask_value("  Total track count", None, cast=int)
        set_total = track_total is not None
    else:
        set_total = ans
        track_total = None
    opts = SimpleNamespace(
        fill=fill, set_total=set_total, track_total=track_total,
        year=None, album_artist=None, set_disc=None,
        disc_num=None, disc_total=None, genre=None, comment=None,
    )

    opts.year = ask_set_year(year_default, year_source, prefs.get("set_year", False), n())
    aa_sugg = _common(aa_src) if aa_src else prefs.get("album_artist")
    if any(not e.info.album_artist for e in entries):
        ans = ask(f"{n()}Set album artist?", bool(aa_sugg), edit=True)
        if ans == EDIT:
            opts.album_artist = ask_value(f'  Album artist (suggested: "{aa_sugg}")', aa_sugg)
        elif ans:
            opts.album_artist = aa_sugg or ask_value("  Album artist", None)
    ans = ask(f"{n()}Set disc number to 1/1?", prefs.get("set_disc", True), edit=True)
    if ans == EDIT:
        d = ask_value("  Disc (N or N/T)", "1/1", _cast_disc)
        if d is not None:
            opts.set_disc = True
            opts.disc_num, opts.disc_total = d
        else:
            opts.set_disc = False
    else:
        opts.set_disc = ans
    genre_yes = prefs.get("set_genre", True) if genre_default else False
    opts.genre = ask_set_genre(genre_default, genre_source, genre_yes, n())
    opts.comment = ask_comments(prefs.get("remove_comments", False), n())
    return opts


def remember_prefs(prefs, opts):
    """Answers become the defaults for the next folder (or the next restart).

    The year, genre and comment text are not stored: Y/N is remembered, the values are
    suggested again per folder.
    """
    prefs["fill"] = opts.fill
    prefs["set_total"] = opts.set_total
    prefs["set_disc"] = opts.set_disc
    prefs["remove_comments"] = opts.comment is not None  # removed or replaced
    prefs["set_genre"] = opts.genre is not None
    if opts.album_artist:
        prefs["album_artist"] = opts.album_artist
    prefs["set_year"] = opts.year is not None
    prefs.pop("year", None)


def show_plan(entries, plan, opts, count, theaders, maxw, show_album, show_year, show_album_artist):
    alines = []
    if any(ch.track_total is not None for e, ch in plan):
        target_total = opts.track_total if opts.track_total is not None else count
        alines.append(f"total tracks → {target_total}")
    if any(ch.year is not None for e, ch in plan):
        alines.append(f"year → {opts.year}")
    if any(ch.album_artist is not None for e, ch in plan):
        alines.append(f'album artist → "{opts.album_artist}"')
    if any(ch.disc_num is not None for e, ch in plan):
        n = opts.disc_num if opts.disc_num is not None else 1
        t = opts.disc_total if opts.disc_total is not None else 1
        alines.append(f"disc → {n}/{t}")
    if any(ch.genre is not None for e, ch in plan):
        alines.append(f'genre → "{opts.genre}"')
    if any(ch.comment is not None for e, ch in plan):
        alines.append(f'comments → "{opts.comment}"')
    elif any(ch.remove_comments for e, ch in plan):
        alines.append("comments removed")
    if alines:
        print("Album-level changes:")
        for line in alines:
            print(f"  {line}")

    if not plan:
        print("(no changes to apply)")
        return
    print("\nTags after changes (— = missing):")
    change_of = {id(e): ch for e, ch in plan}
    frows = build_tag_rows(entries, theaders, change_of=change_of, show_album=show_album, show_year=show_year, show_album_artist=show_album_artist)
    for line in render_table(theaders, frows, max_widths=maxw, right={"#", "Trk", "Disc"}):
        print(f"  {line}")


def load_state(path):
    try:
        data = json.loads(path.read_text("utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def save_state(path, prefs):
    try:
        path.write_text(json.dumps(prefs, indent=2), "utf-8")
    except OSError:
        pass


def parse_args(argv=None):
    ap = argparse.ArgumentParser(description="Interactive album tag fixer.")
    ap.add_argument("--input", type=Path, default=Path("input"), help="folder with album subfolders (default: ./input)")
    ap.add_argument("--output", type=Path, default=Path("output"), help="folder for finished albums (default: ./output)")
    ap.add_argument("--state", type=Path, default=Path("state.json"), help="remembered answers (default: ./state.json)")
    return ap.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    sys.stdout = IndentedStdout(sys.stdout)
    in_dir, out_dir = args.input, args.output
    if not in_dir.is_dir():
        print(f"input folder not found: {in_dir}")
        return
    albums = sorted(p for p in in_dir.iterdir() if p.is_dir() and not p.name.startswith("."))
    if not albums:
        print(f"No album subfolders found in {in_dir}/.")
        return
    out_dir.mkdir(parents=True, exist_ok=True)
    prefs = load_state(args.state)
    online = ask("Retrieve online info from MusicBrainz? (year and genre are offered as suggestions)", True)
    total = len(albums)
    for i, album in enumerate(albums, 1):
        process_album(album, out_dir, prefs, i, total, online)
        save_state(args.state, prefs)
    print("\nAll albums processed.")


if __name__ == "__main__":
    main()
