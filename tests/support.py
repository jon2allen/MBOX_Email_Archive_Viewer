"""Shared helpers for the mbox_viewer test suite.

Run with:  .venv/bin/python -m unittest discover -s tests -t .
The viewer needs a real Qt platform (WebEngine does not run offscreen on macOS),
so these tests open windows briefly.
"""
import contextlib
import shutil
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import mbox_viewer as M
from PySide6.QtCore import QEventLoop, QTimer
from PySide6.QtWidgets import QApplication, QMessageBox

APP = QApplication.instance() or QApplication([])


def pump(ms=100):
    loop = QEventLoop()
    QTimer.singleShot(ms, loop.quit)
    loop.exec()


def wait_for(predicate, timeout=30.0, interval=0.05):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        pump(int(interval * 1000))
    return bool(predicate())


class TempData:
    """Points the application's data directory at a throwaway folder."""

    def __enter__(self):
        self.root = Path(tempfile.mkdtemp(prefix='mboxviewer-tests-'))
        self.saved = (M.DATA_DIR, M.STATE, M.LEGACY_STATE, M.MANAGED, M.SEARCH_DB)
        M.DATA_DIR = self.root
        M.STATE = self.root / '.mbox_email_archive_viewer.json'
        M.LEGACY_STATE = self.root / '.legacy.json'
        M.MANAGED = self.root / 'Managed Archives'
        M.SEARCH_DB = self.root / 'search.db'
        M.MANAGED.mkdir(parents=True, exist_ok=True)
        return self.root

    def __exit__(self, *exc):
        M.DATA_DIR, M.STATE, M.LEGACY_STATE, M.MANAGED, M.SEARCH_DB = self.saved
        shutil.rmtree(self.root, ignore_errors=True)


@contextlib.contextmanager
def patched(target, attribute, value):
    original = getattr(target, attribute)
    setattr(target, attribute, value)
    try:
        yield value
    finally:
        setattr(target, attribute, original)


class RecordedDialogs:
    """Captures the message boxes the viewer would have shown."""

    def __init__(self, question_answer=None):
        self.seen = []
        self.question_answer = question_answer

    def __enter__(self):
        self._stack = contextlib.ExitStack()
        self._stack.enter_context(patched(QMessageBox, 'information', staticmethod(
            lambda parent, title, text, *a, **k: self.seen.append(('information', title, text)))))
        self._stack.enter_context(patched(QMessageBox, 'warning', staticmethod(
            lambda parent, title, text, *a, **k: self.seen.append(('warning', title, text)))))
        self._stack.enter_context(patched(QMessageBox, 'critical', staticmethod(
            lambda parent, title, text, *a, **k: self.seen.append(('critical', title, text)))))
        answer = self.question_answer if self.question_answer is not None else QMessageBox.Yes
        self._stack.enter_context(patched(QMessageBox, 'question', staticmethod(lambda *a, **k: answer)))
        return self

    def __exit__(self, *exc):
        self._stack.close()

    def titles(self):
        return [entry[1] for entry in self.seen]


class FakeDesktop:
    """Stands in for QDesktopServices so nothing is actually launched."""
    opened = []

    @staticmethod
    def openUrl(url):
        FakeDesktop.opened.append(url.toLocalFile())
        return True


# --- fixtures -----------------------------------------------------------------

def simple_mbox(path, count=3, body_word=None):
    words = ['quasar', 'nebula', 'pulsar']
    chunks = []
    for i in range(count):
        body = f"body number {i}\n"
        if body_word:
            body = f"The {words[i % len(words)]} appears only in this body.\n"
        chunks.append(
            f"From sender@example.com Mon Jan  1 00:00:0{i} 2024\n"
            f"From: Sender {i} <s{i}@example.com>\nTo: inbox@example.com\nSubject: note {i}\n"
            f"Date: Mon, 1 Jan 2024 1{i}:00:00 +0000\nMessage-ID: <simple{i}@example.com>\n"
            f"MIME-Version: 1.0\nContent-Type: text/plain; charset=utf-8\n\n{body}")
    Path(path).write_text(''.join(chunks), encoding='utf-8')
    return Path(path)


def forwarded_mbox(path):
    Path(path).write_text(
        "From a@example.com Mon Jan  1 00:00:00 2024\n"
        "From: Alice <alice@example.com>\nTo: bob@example.com\nSubject: forwarded\n"
        "Date: Mon, 1 Jan 2024 10:00:00 +0000\nMessage-ID: <fwd@example.com>\nMIME-Version: 1.0\n"
        "Content-Type: multipart/mixed; boundary=B\n\n"
        "--B\nContent-Type: text/plain\n\nouter body\n"
        "--B\nContent-Type: message/rfc822\nContent-Disposition: attachment; filename=original.eml\n\n"
        "From: Inner <inner@example.com>\nSubject: inner subject\n"
        "Date: Mon, 1 Jan 2024 09:00:00 +0000\n\nINNER BODY TEXT\n"
        "--B--\n", encoding='utf-8')
    return Path(path)


def dsn_mbox(path):
    Path(path).write_text(
        "From mailer@example.com Mon Jan  1 00:00:00 2024\n"
        "From: Mailer <mailer@example.com>\nSubject: bounced\n"
        "Date: Mon, 1 Jan 2024 10:00:00 +0000\nMessage-ID: <dsn@example.com>\nMIME-Version: 1.0\n"
        "Content-Type: multipart/report; boundary=R\n\n"
        "--R\nContent-Type: text/plain\n\nDelivery failed\n"
        "--R\nContent-Type: message/rfc822\n\nFrom: Orig <orig@example.com>\n\nORIGINAL TEXT\n--R--\n",
        encoding='utf-8')
    return Path(path)


def phantom_mbox(path):
    Path(path).write_text(
        "From a@example.com Mon Jan  1 00:00:00 2024\n"
        "From: A <a@example.com>\nSubject: real\n"
        "Date: Mon, 1 Jan 2024 10:00:00 +0000\nMessage-ID: <real@example.com>\n\n"
        "body line\nFrom the desk of someone\nmore body\n", encoding='utf-8')
    return Path(path)


def cid_mbox(path):
    import base64
    png = base64.b64encode(bytes.fromhex(
        "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c489"
        "0000000d4944415478da63f8ffff3f0005fe02fea735c88f0000000049454e44ae426082"))
    Path(path).write_text(
        "From a@example.com Mon Jan  1 00:00:00 2024\n"
        "From: Carol <carol@example.com>\nSubject: html with image\n"
        "Date: Mon, 1 Jan 2024 11:00:00 +0000\nMessage-ID: <cid@example.com>\nMIME-Version: 1.0\n"
        'Content-Type: multipart/related; boundary="BOUND"\n\n'
        "--BOUND\nContent-Type: text/html; charset=utf-8\n\n"
        '<html><body><h1>Hi</h1><img src="cid:pic"><script>alert(1)</script><p>body</p></body></html>\n'
        "--BOUND\nContent-Type: image/png\nContent-ID: <pic>\nContent-Transfer-Encoding: base64\n\n"
        + png.decode('ascii') + "\n--BOUND--\n", encoding='utf-8')
    return Path(path)


def big_html_mbox(path, chars=2_500_000):
    filler = 'x' * chars
    Path(path).write_text(
        "From a@example.com Mon Jan  1 00:00:00 2024\n"
        "From: Big <big@example.com>\nSubject: huge html\n"
        "Date: Mon, 1 Jan 2024 10:00:00 +0000\nMessage-ID: <big@example.com>\nMIME-Version: 1.0\n"
        f"Content-Type: text/html; charset=utf-8\n\n<html><body><p>{filler}</p></body></html>\n",
        encoding='utf-8')
    return Path(path)


def dated_mbox(path):
    dates = ['Mon, 31 Dec 2023 23:00:00 +0000', 'Mon, 1 Jan 2024 09:00:00 +0000',
             'Mon, 1 Jan 2024 18:30:00 +0000', 'Thu, 15 Feb 2024 12:00:00 +0000',
             'not a real date']
    Path(path).write_text(''.join(
        f"From sender@example.com Mon Jan  1 00:00:0{i} 2024\n"
        f"From: Sender {i} <s{i}@example.com>\nTo: inbox@example.com\nSubject: message {i}\n"
        f"Date: {date}\nMessage-ID: <dated{i}@example.com>\n"
        f"MIME-Version: 1.0\nContent-Type: text/plain\n\nbody {i}\n"
        for i, date in enumerate(dates)), encoding='utf-8')
    return Path(path)


def garbage_mbox(path):
    Path(path).write_bytes(b"\x00\x01\x02 not an mbox at all \xff\xfe\n" * 500)
    return Path(path)


def count_messages(path):
    import mailbox
    box = mailbox.mbox(str(path), create=False)
    try:
        return len(list(box.iterkeys()))
    finally:
        box.close()


def open_archives(window, *paths, timeout=40):
    resolved = [str(Path(p).resolve()) for p in paths]
    window.pending = resolved
    window.scan_next()
    wait_for(lambda: all(path in window.archives for path in resolved), timeout)
    return window.archives
