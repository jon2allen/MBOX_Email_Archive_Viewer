# MBOX Email Archive Viewer

Version 2.0.0. An offline desktop reader for `.mbox` / `.mbx` email archives,
the format Gmail Takeout produces. PySide6 (Qt 6) application, single file, no network access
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
Viewer\`). It holds no email data of its own: archives are read where they
already are. Delete that folder to reset the application. Your archive files
are never written to.

## Features

- Open several archives at once; browse messages in a table and preview them
  side by side.
- Plain text, sanitized HTML, and a source view, with zoom, fit-to-width and
  fit-to-page. HTML bodies up to and beyond 2 MB render correctly.
- Header search plus optional full-text **body** search (see below).
- Save or open attachments. Opening extracts the file to
  `Opened Attachments/` and hands it to the system default application, so
  images and PDFs land in Preview.
- Register archives in place (see [Library and registrations](#library-and-registrations)):
  a sidecar `.mbox.json` beside each file records where it is, how many messages
  it holds and what period it covers. Nothing is copied, imported or hydrated.
- Move messages to Trash and restore them; export a cleaned `.mbox` that
  excludes them. The source file is never modified.
- Export a message as `.eml` (attachments preserved), `.txt`, or PDF; print.
- Standard shortcuts: Cmd/Ctrl+O open, Cmd/Ctrl+S export, Cmd/Ctrl+F search,
  Cmd/Ctrl+Q quit.

## Library and registrations

**File > Register Archive...** adds an archive you already have to the library
*in place*. Nothing is copied, moved or rewritten: a small sidecar file is
written next to the archive, and that is the whole change.

```
~/Google Drive/Backups/2024.mbox        your archive, untouched
~/Google Drive/Backups/2024.mbox.json   its registration
```

The registration records where the archive is, plus what the app learned from
reading it once:

```json
{
  "format": "mbox-viewer-registration/1",
  "id": "12c0de2f55304e32931a3c95e0790d35",
  "archive": "2024.mbox",
  "registered_path": "/Users/you/Google Drive/Backups/2024.mbox",
  "size": 734003200,
  "mtime_ns": 1797283072297282191,
  "message_count": 48213,
  "first_date": "2024-01-02",
  "last_date": "2024-12-30",
  "registered_at": "2026-12-14T16:17:52",
  "verified_at": "2026-12-14T16:17:52",
  "notes": "",
  "trash": ["id:<CAFe1b2c@mail.gmail.com>"]
}
```

Registered archives are labelled `[Library]` in the tree, reopen at startup, and
are listed by **File > Open Registered Archive...** with their message count and
date span, so a backup can be picked by description instead of by filename.

- **File > Verify Registrations...** re-stats every archive and reports
  `unchanged`, `changed on disk since registration` or `missing` (an unmounted
  drive, an unsynced cloud folder). It compares size and modification time
  only, so it never hydrates a cloud file.
- **File > Forget Registration...** deletes the sidecar. The archive is never
  touched; only that one file is removed.
- **File > Reveal Library Folder** opens the folder holding the selected or
  first registered archive.

A registration is looked for next to its archive first and at the recorded
absolute path only as a fallback, so moving the pair together - or copying both
to another machine - keeps the library working. Moving the archive alone leaves
the entry reported as `missing` until it is registered again, which is the
honest answer rather than a silent failure.

Message counts and date spans are a snapshot from registration time; nothing
re-reads archives in the background. A cloud placeholder therefore stays a
placeholder until you open that archive deliberately.

### Where the storage can live

The library is a list of paths, so a Google Drive folder, an NFS mount or an
external disk all work: the file is read where it is and only the sidecar is
written beside it. Two things to plan for:

- The body index (`search.db`) stays local, because it is derived text. It is
  written in the application folder, never next to your archives.
- Verify trusts size and modification time, so a file changed on another
  machine reads as `changed on disk` rather than being silently reopened as
  current.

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

Trash is a record, not a move. Moving messages to Trash writes their identity -
the `Message-ID` where there is one, otherwise a digest of the headers and
payload - into the archive's registration, and restoring removes it again. The
archive file is never rewritten.

For a registered archive those records live in the sidecar, so they travel with
it. For an archive opened without registering, they are kept in the application
settings and keyed to its location.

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
- A registration describes an archive as it was when registered; files are not
  watched for changes. Use Verify Registrations to see what moved or grew.
- This is a reader for local files, not a mail client: it never contacts Gmail.

## Changes in this fork

Detection, identity, rendering, packaging and library-model changes on top of
upstream v1.4.2:

- Added Open attachment; forwarded mail (`message/rfc822`) now appears as an
  attachment instead of disappearing, and saving it no longer writes 0 bytes.
- Replaced `QTableWidget` with a `QTableView` and a table model; a 20,000
  message refresh dropped from ~318 ms to ~9 ms.
- v2.0 removes the copy-based Import and the `Managed Archives/` store. Archives
  are registered in place with a sidecar manifest, so the application folder
  never holds email data. Archives copied by earlier versions are still readable
  files: register them where they sit, or keep using them with Open MBOX(s).
- HTML bodies are served through a URL scheme handler, removing the 2 MB
  `setHtml` ceiling that rendered large messages blank.
- Unescaped `From ` lines are folded back into their parent message.
- Trash records are message identities stored in the registration rather than
  offsets into a rewritten copy, so they survive the archive being moved.
- File menu reorganised around the library: Register, Open Registered, Verify,
  Forget, Reveal.
- Scan progress and off-thread body indexing.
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
