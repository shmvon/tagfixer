# TagFixer

Interactive command-line tool to tidy the tags of music albums (`.mp3`, `.m4a`/`.mp4`/`.m4b`, `.flac`).

For each album folder in `input/` it shows the current tags in a table, asks how to treat the metadata, writes the changes with [mutagen](https://mutagen.readthedocs.io/), verifies them and moves the album to `output/`.

## Run

```bash
pip install -r requirements.txt
python tagfixer.py [--input input] [--output output] [--state state.json]
```

Paths are relative to the current directory. `input/` holds one subfolder per album; `output/` is created if missing. Neither is part of this repository.

## Questions per album

- Fill missing track number, title and artist from the file name.
- Set the total track count.
- Set the album year. The year is derived from the folder name, then the file names, then the existing tags. Answer `Y` to use it, `n` for no year, or type a four-digit year. `Y`/`N` is remembered for the next album; the year is derived again each time.
- Set the album artist, disc number (`1/1`) and remove comments.
- Final confirmation: `Y` applies and moves the album, `n` skips it, `r` restarts the questions for this album.

Answers are remembered in `state.json` as defaults for the next album.

## MusicBrainz

At the start you are asked once whether to retrieve online info. If yes, the overview of each album shows what [MusicBrainz](https://musicbrainz.org) knows: title, artist, first release year and top genres. This is display only and never changes a tag. A lookup that gets no answer within 2 seconds is skipped.
