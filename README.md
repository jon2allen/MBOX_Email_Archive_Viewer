# MBOX Email Archive Viewer

An offline desktop reader for `.mbox` / `.mbx` email archives, the format Gmail
Takeout produces. PySide6 (Qt 6) application, single file, no network access
beyond the images you explicitly allow.

This is a fork of [aworkman68/MBOX_Email_Archive_Viewer](https://github.com/aworkman68/MBOX_Email_Archive_Viewer)
(MIT). Upstream targets Windows only; this fork runs on macOS and Linux as
well, and fixes a set of parsing, scaling and packaging problems listed under
[Changes in this fork](#changes-in-this-fork).

## Requirements

- Python 3.10 or newer
- `PySide6 >= 6.6` (ships Qt WebEngine), `reportlab`, `bleach`
- macOS 12+, Windows 10+, or a Linux desktop with X11/Wayland

## Install and run

macOS / Linux:

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python mbox_viewer.py
```

Windows: run `run_viewer.bat` after installing the requirements, or
`python mbox_viewer.py` directly.

Settings, Trash records, the search index and extracted attachments live in
`~/MBOX Email Archive Viewer/` (on Windows, `%USERPROFILE%\MBOX Email Archive
Viewer\`). Delete that folder to reset the application. Your archive files are
never written to.

## Features

- Open several archives at once; browse messages in a table and preview them
  side by side.
- Plain text, sanitized HTML, and a source view, with zoom, fit-to-width and
  fit-to-page. HTML bodies up to and beyond 2 MB render correctly.
- Header search plus optional full-text **body** search (see below).
- Save or open attachments. Opening extracts the file to
  `Opened Attachments/` and hands it to the system default application, so
  images and PDFs land in Preview.
- Import `.eml` / `.mbox` / `.mbx` files into an application-managed archive,
  de-duplicated by Message-ID or by a fingerprint of headers and payload.
- Move messages to an application-managed Trash and restore them; export a
  cleaned `.mbox` that excludes them. The source file is never modified.
- Export a message as `.eml` (attachments preserved), `.txt`, or PDF; print.
- Standard shortcuts: Cmd/Ctrl+O open, Cmd/Ctrl+S export, Cmd/Ctrl+F search,
  Cmd/Ctrl+Q quit.

## Search

The search box filters the **selected archive** as you type, matching sender,
recipient, subject and date with one case-insensitive substring; several words
are matched as a single substring, not as separate terms.

An ISO date token narrows by that date instead: `2024` is the year, `2024-01`
the month, `2024-01-31` the day, and `2023-06-01..2023-07-01` a range, open
ended as `..2023-07-01` or `2023-06-01..`. A range includes the whole of each
named unit, so `..2024-02` covers all of February. Date tokens combine with
free text (`invoice 2024-01`), and every term must match. Dates are compared as
written in the header, so a message dated 1 January at 23:00 -0500 counts as
1 January; messages whose Date header cannot be parsed never match a date
token. An invalid date such as `2024-13` is treated as plain text.

Tick **Bodies** to extend it to message bodies:
the first search on an archive builds an SQLite FTS5 index in
`~/MBOX Email Archive Viewer/search.db`, which takes a pass over the archive
and is reused afterwards. Body hits are ORed with header matches, and an
archive without an index still searches headers rather than reporting nothing.

## Trash

Trash marks are keyed to the archive's content, not its path or timestamps.
Copying, moving or `touch`ing an archive keeps them; rewriting an archive's
contents starts a fresh identity, so marks for the old content no longer
apply.

## Security

Email HTML is hostile. Everything is served from a private, non-network URL
scheme with a `default-src 'none'` Content Security Policy, JavaScript is
disabled, and a URL interceptor blocks every request that is not the document
itself or an inline `data:` image. Active HTML, frames, forms and external
fonts are dropped. Remote images stay blocked until you allow them for a
single message or a sender, and doing so discloses your IP address to the
sender. Files extracted by Open attachment are marked with
`com.apple.quarantine` so Gatekeeper vets them on first use.

## Limits

- mbox only. Maildir, MH, `.pst` and IMAP are not supported.
- Gmail labels are not reconstructed into folders; open exported archives
  individually.
- An unescaped `From ` line in a body is folded back into its parent message
  for display, but a message whose From, Subject and Date are all missing will
  be folded too.
- All message headers of every open archive are held in memory; expect roughly
  100 MB per 100,000 messages.
- This is a reader for local files, not a mail client: it never contacts Gmail.

## Changes in this fork

Detection, identity, rendering and packaging fixes on top of upstream v1.4.2:

- Added Open attachment; forwarded mail (`message/rfc822`) now appears as an
  attachment instead of disappearing, and saving it no longer writes 0 bytes.
- Replaced `QTableWidget` with a `QTableView` and a table model; a 20,000
  message refresh dropped from ~318 ms to ~9 ms.
- Archive identity is derived from content rather than path plus mtime, so
  Trash survives copies.
- HTML bodies are served through a URL scheme handler, removing the 2 MB
  `setHtml` ceiling that rendered large messages blank.
- Unescaped `From ` lines are folded back into their parent message.
- Scan progress, off-thread imports, and off-thread body indexing.
- Opt-in FTS5 body search.
- Standard keyboard shortcuts; native macOS styling.
- Corrupt or empty archives report themselves instead of opening silently.
- Extracted attachments are quarantined.

## Tests

The suite uses the standard library `unittest` and drives a real window (Qt
WebEngine cannot run offscreen on macOS), so windows appear briefly:

```bash
.venv/bin/python -m unittest discover -s tests -t tests
```

Individual modules run directly too, for example
`.venv/bin/python tests/test_parsing.py`. Tests redirect the application data
directory to a temporary folder, so they never touch your settings or Trash.

## License

MIT, inherited from upstream. See `LICENSE`; copyright remains with the
original author, with modifications noted above.
