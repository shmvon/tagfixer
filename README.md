# TagFixer

Interactive command-line tool to tidy the tags of music albums (`.mp3`, `.m4a`/`.mp4`/`.m4b`, `.flac`).

For each album folder in `input/` it shows the current tags in a table, asks how to treat the metadata, writes the changes with [mutagen](https://mutagen.readthedocs.io/), verifies them and moves the album to `output/`.

## Run

```bash
pip install -r requirements.txt
python tagfixer.py [--input input] [--output output] [--state state.json]
```

Paths are relative to the current directory. `input/` holds one subfolder per album; `output/` is created if missing. Neither is part of this repository.

## Overview per album

Each album starts with a header: the folder name, the number of audio files and the album-wide values (album, year, album artist, genres in the tags). If there are fewer files than the highest track number, the header flags the album as incomplete and lists the missing track numbers.

A table follows with the current tags of each file: track number, title, artist, track and disc numbers, the first comment, and the file name with its extension. Album, album artist and year get their own column when they differ between files.

All output is indented by two tabs.

## Questions per album

The questions are numbered per album. Answers are remembered in `state.json` as defaults for the next album.

1. Fill missing track number, title and artist from the file name.
2. Set the total track count.
3. Set the album year. The suggestion comes from MusicBrainz, then the folder name, the file names and the existing tags. When MusicBrainz and the local year differ, the question shows both. Answer `Y` to use the suggestion, `n` for no year, or type a four-digit year.
4. Set the album artist. Only asked when a file has no album artist.
5. Set the disc number (`1/1`).
6. Set the genre. The suggestion is the top MusicBrainz genre, with each word capitalised, then the most common genre in the tags. Answer `Y` to use it, `n` to leave the genre as it is, or type another genre.
7. Remove comments. Answer `Y` to remove all comments, `n` to keep them, or type a comment to replace them.
8. Final confirmation: `Y` applies and moves the album, `n` skips it, `r` restarts the questions for this album.

For the year, the genre and the comments only the yes or no answer is remembered; the values are suggested again for each album.

## MusicBrainz

At the start you are asked once whether to retrieve online info. If yes, the overview of each album shows what [MusicBrainz](https://musicbrainz.org) knows: title, artist, first release year and top genres. The year and the top genre become the suggestions in the year and genre questions; a tag only changes when you confirm it. A lookup that gets no answer within 4 seconds is skipped. MusicBrainz refuses requests that come too fast (HTTP 503); the tool waits 1.1 seconds between its own requests.
