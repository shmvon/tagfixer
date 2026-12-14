"""Read-only MusicBrainz album lookup (standard library only).

Port of the lookup used in the Starmania app: search the release group by album and
artist, pick the best word-overlap match, then read the curated genre list. Read only:
the caller uses the year and genre as suggestions; nothing here changes tags.

MusicBrainz asks for at most one request per second and an identifying User-Agent.
"""

import json
import re
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field

API = "https://musicbrainz.org/ws/2/"
USER_AGENT = "TagFixer/1.0 (personal tag tidy tool)"
TIMEOUT = 4.0  # seconds; no answer in time means the lookup is skipped
MIN_INTERVAL = 1.1  # seconds between requests

_last_request = 0.0


class MusicBrainzUnavailable(Exception):
    """No connection, timeout, or an error response."""


@dataclass(frozen=True)
class AlbumFacts:
    title: str
    artist: str
    year: int | None  # first release of any edition
    genres: list = field(default_factory=list)  # most votes first
    url: str = ""


def strip_brackets(text):
    return re.sub(r"[\(\[].*?[\)\]]", "", text).strip()


def normalize(text):
    s = text.lower()
    s = "".join(c for c in unicodedata.normalize("NFKD", s) if not unicodedata.combining(c))
    s = s.replace("&", " and ")
    if s.startswith("the "):
        s = s[4:]
    s = re.sub(r"[^a-z0-9 ]", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def word_overlap(a, b):
    """Average of the share of a's words found in b and b's words found in a (0..1)."""
    wa, wb = set(normalize(a).split()), set(normalize(b).split())
    if not wa or not wb:
        return 0.0
    common = len(wa & wb)
    return (common / len(wa) + common / len(wb)) / 2


def lucene_escape(text):
    return text.replace("\\", "\\\\").replace('"', '\\"')


def ranked_names(items):
    """Names from a genres/tags array, most votes first (ties keep their order)."""
    named = [(i["name"], i.get("count", 0), n) for n, i in enumerate(items or []) if i.get("name")]
    named.sort(key=lambda t: (-t[1], t[2]))
    return [t[0] for t in named]


def _get_json(url):
    global _last_request
    wait = _last_request + MIN_INTERVAL - time.monotonic()
    if wait > 0:
        time.sleep(wait)
    _last_request = time.monotonic()
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            return json.load(resp)
    except (OSError, ValueError) as exc:  # URLError, HTTPError, timeouts, bad JSON
        raise MusicBrainzUnavailable(str(exc)) from exc


def _candidate(item):
    if not item.get("id") or not item.get("title"):
        return None
    credits = item.get("artist-credit") or []
    artist = "".join((c.get("name") or "") + (c.get("joinphrase") or "") for c in credits)
    date = item.get("first-release-date") or ""
    return {
        "id": item["id"],
        "title": item["title"],
        "artist": artist,
        "artist_id": ((credits[0].get("artist") or {}).get("id") if credits else None),
        "year": int(date[:4]) if re.match(r"\d{4}", date) else None,
        "type": item.get("primary-type"),
        "genres": ranked_names(item.get("tags")),
    }


def best_match(candidates, artist, album):
    """Best release group whose artist and title both match; albums beat singles."""
    clean_album = strip_brackets(album)
    best, best_score = None, -1.0
    for c in candidates:
        artist_score = word_overlap(artist, c["artist"]) if artist else 1.0
        title_score = word_overlap(clean_album, strip_brackets(c["title"]))
        if artist_score < 0.5 or title_score < 0.6:
            continue
        score = artist_score * 0.4 + title_score * 0.6 + (0.05 if c["type"] == "Album" else 0.0)
        if score > best_score:
            best, best_score = c, score
    return best


def lookup_album(artist, album):
    """AlbumFacts for the album, None if not found. Raises MusicBrainzUnavailable."""
    if not album:
        return None
    query = f'releasegroup:"{lucene_escape(strip_brackets(album))}"'
    if artist:
        query += f' AND artist:"{lucene_escape(artist)}"'
    url = API + "release-group/?" + urllib.parse.urlencode({"query": query, "fmt": "json", "limit": "10"})
    found = _get_json(url).get("release-groups") or []
    best = best_match([c for c in map(_candidate, found) if c], artist, album)
    if best is None:
        return None

    genres = best["genres"]
    try:  # the lookup returns the curated genre list; search results only free-form tags
        genres = ranked_names(_get_json(f"{API}release-group/{best['id']}?inc=genres&fmt=json").get("genres"))
        if not genres and best["artist_id"]:
            genres = ranked_names(_get_json(f"{API}artist/{best['artist_id']}?inc=genres&fmt=json").get("genres"))
    except MusicBrainzUnavailable:
        pass  # keep the main facts
    return AlbumFacts(
        title=best["title"],
        artist=best["artist"],
        year=best["year"],
        genres=genres,
        url=f"https://musicbrainz.org/release-group/{best['id']}",
    )
