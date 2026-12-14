"""Offline, non-destructive MBOX archive browser."""
import hashlib
import html
import json
import mailbox
import mimetypes
import tempfile
from email.parser import BytesParser
from email.message import Message
import os
import re
import sqlite3
import subprocess
import sys
from datetime import datetime, timedelta, timezone
import base64
from email import policy
from email.header import decode_header, make_header
from email.utils import parsedate_to_datetime, parseaddr
from functools import lru_cache
from pathlib import Path

import bleach
from PySide6.QtCore import Qt, QThread, Signal, QByteArray, QBuffer, QUrl, QTimer, QAbstractTableModel
from PySide6.QtWebEngineCore import (QWebEngineProfile, QWebEnginePage, QWebEngineSettings, QWebEngineUrlRequestInterceptor,
    QWebEngineUrlRequestInfo, QWebEngineUrlRequestJob, QWebEngineUrlScheme, QWebEngineUrlSchemeHandler)
from PySide6.QtWebEngineWidgets import QWebEngineView
from PySide6.QtGui import QAction, QKeySequence, QTextDocument, QDesktopServices
from PySide6.QtPrintSupport import QPrintDialog, QPrinter
from PySide6.QtWidgets import (QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout,
    QSplitter, QTreeWidget, QTreeWidgetItem, QTableView, QTextBrowser,
    QPushButton, QFileDialog, QMessageBox, QLineEdit, QLabel, QComboBox, QMenu, QHeaderView,
    QAbstractItemView, QCheckBox, QProgressBar, QTextEdit, QToolBar, QDialog, QDialogButtonBox, QFormLayout, QSizePolicy, QInputDialog, QListWidget, QListWidgetItem)
from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Preformatted
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.lib.enums import TA_LEFT
from reportlab.lib import colors

VIEW_SCHEME = 'mboxview'
ALLOWED_SCHEMES = ('data', 'about', VIEW_SCHEME)


def register_view_scheme():
    """Register the private scheme used to hand rendered mail to Chromium.

    setHtml() caps documents at 2 MB; serving them from a scheme handler
    avoids the string round trip entirely.
    """
    scheme = QWebEngineUrlScheme(VIEW_SCHEME.encode('ascii'))
    scheme.setSyntax(QWebEngineUrlScheme.Syntax.Host)
    scheme.setFlags(QWebEngineUrlScheme.Flag.SecureScheme | QWebEngineUrlScheme.Flag.LocalAccessAllowed)
    try: QWebEngineUrlScheme.registerScheme(scheme)
    except ValueError: pass


class HtmlSchemeHandler(QWebEngineUrlSchemeHandler):
    """Serves the last rendered messages by token, keeping only recent ones."""
    def __init__(self, parent=None):
        super().__init__(parent)
        self.documents = {}
    def put(self, token, markup):
        self.documents[token] = QByteArray(markup.encode('utf-8', 'replace'))
        while len(self.documents) > 8:
            self.documents.pop(next(iter(self.documents)))
        return QUrl(f'{VIEW_SCHEME}://{token}')
    def requestStarted(self, job):
        body = self.documents.get(job.requestUrl().host())
        if body is None:
            job.fail(QWebEngineUrlRequestJob.Error.UrlNotFound); return
        buffer = QBuffer(job)
        buffer.setData(body)
        buffer.open(QBuffer.OpenModeFlag.ReadOnly)
        job.reply(b'text/html', buffer)


class OfflineInterceptor(QWebEngineUrlRequestInterceptor):
    def interceptRequest(self, info):
        if info.requestUrl().scheme() not in ALLOWED_SCHEMES and not (getattr(self, 'allow_images', False) and info.requestUrl().scheme() in ('https', 'http') and info.resourceType() == QWebEngineUrlRequestInfo.ResourceType.ResourceTypeImage):
            info.block(True)

class OfflinePage(QWebEnginePage):
    def acceptNavigationRequest(self, url, kind, main):
        return url.scheme() in ALLOWED_SCHEMES and kind != QWebEnginePage.NavigationType.NavigationTypeLinkClicked
    def createWindow(self, kind):
        return None

register_view_scheme()


@lru_cache(maxsize=None)
def parsed_date(value):
    """The Date header as an aware datetime, or None when it cannot be read."""
    try:
        dt = parsedate_to_datetime(value)
    except (ValueError, TypeError, OverflowError, OSError):
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


@lru_cache(maxsize=None)
def date_key(value):
    dt = parsed_date(value)
    return None if dt is None else dt.timestamp()


ISO_YEAR = re.compile(r'^(\d{4})$')
ISO_MONTH = re.compile(r'^(\d{4})-(\d{2})$')
ISO_DAY = re.compile(r'^(\d{4})-(\d{2})-(\d{2})$')


def iso_span(token):
    """Half-open local-time span for an ISO year, month or day, or None."""
    try:
        match = ISO_DAY.match(token)
        if match:
            start = datetime(*(int(part) for part in match.groups()))
            return start, start + timedelta(days=1)
        match = ISO_MONTH.match(token)
        if match:
            year, month = (int(part) for part in match.groups())
            return datetime(year, month, 1), datetime(year + (month == 12), month % 12 + 1, 1)
        match = ISO_YEAR.match(token)
        if match:
            year = int(match.group(1))
            return datetime(year, 1, 1), datetime(year + 1, 1, 1)
    except ValueError:
        return None
    return None


def parse_date_query(query):
    """Split a search string into free text and ISO date bounds.

    'invoice 2024-01' filters on the year and month and also requires
    'invoice' in the headers. A range covers the whole of each named unit, so
    '2023-06-01..2023-07-01' includes all of 1 July and '2024-01..2024-02'
    includes all of February.
    """
    text, bounds = [], []
    for token in query.split():
        if '..' in token:
            low, _, high = token.partition('..')
            low_span = iso_span(low) if low else None
            high_span = iso_span(high) if high else None
            if low_span or high_span:
                bounds.append((low_span[0] if low_span else None, high_span[1] if high_span else None))
                continue
        span = iso_span(token)
        if span:
            bounds.append(span)
            continue
        text.append(token)
    return ' '.join(text), bounds


def date_in_bounds(value, bounds):
    """Compare against the date as written, so a message dated 1 Jan matches 2024-01-01."""
    if not bounds: return True
    dt = parsed_date(value)
    if dt is None: return False
    local = dt.replace(tzinfo=None)
    return all((start is None or local >= start) and (end is None or local < end) for start, end in bounds)

def sort_rows(rows, specs):
    rows = list(rows)
    for col, descending in reversed(specs):
        idx = (1, 3, 4, 2, 5)[col]
        if col == 2:
            valid = [r for r in rows if date_key(r[idx]) is not None]
            invalid = [r for r in rows if date_key(r[idx]) is None]
            rows = sorted(valid, key=lambda r: date_key(r[idx]), reverse=descending) + invalid
        else:
            rows.sort(key=lambda r: r[idx] if col == 4 else r[idx].casefold(), reverse=descending)
    return rows

def render_html(msg, mode, headers=False, remote=False, extra=''):
    plain, rich, _ = body_parts(msg)
    if extra:
        plain = (plain + '\n' + extra).strip('\n')
        if rich: rich = rich + '<pre>' + html.escape(extra) + '</pre>'
    if mode == 'View Source':
        source = msg.as_string(policy=policy.default) + (('\n' + extra) if extra else '')
        content = '<pre>'+html.escape(source)+'</pre>'
    elif mode == 'Plain Text' or not rich:
        content = '<pre>'+html.escape(plain or plain_from_html(rich))+'</pre>'
    else:
        content = rich
        for part in msg.walk():
            cid = str(part.get('Content-ID', '')).strip('<>')
            if cid and part.get_content_type() in ('image/png','image/jpeg','image/gif','image/webp'):
                data = base64.b64encode(part.get_payload(decode=True) or b'').decode('ascii')
                content = content.replace('cid:'+cid, 'data:'+part.get_content_type()+';base64,'+data)
    prefix = '''<meta http-equiv="Content-Security-Policy" content="default-src 'none'; img-src data:; style-src 'unsafe-inline'; font-src data:; base-uri 'none'; form-action 'none'"><style>pre{white-space:pre-wrap;overflow-wrap:anywhere}body{overflow-wrap:break-word}</style>'''
    if remote:
        prefix = prefix.replace('img-src data:', 'img-src data: https: http:')
    if headers:
        prefix += '<div style="font:14px sans-serif;border-bottom:1px solid #aaa;padding:12px">' + '<br>'.join(html.escape(h+': '+decode(msg.get(h))) for h in ('Subject','From','To','Date')) + '</div>'
    return prefix + content

APP = 'MBOX Email Archive Viewer'
DATA_DIR = Path.home() / APP
LEGACY_STATE = Path.home() / '.mbox_email_archive_viewer.json'
STATE = DATA_DIR / LEGACY_STATE.name
MANAGED = DATA_DIR / 'Managed Archives'
SEARCH_DB = DATA_DIR / 'search.db'

def migrate_settings():
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    if STATE.exists() or not LEGACY_STATE.exists():
        return
    raw = LEGACY_STATE.read_bytes()
    if not isinstance(json.loads(raw.decode('utf-8')), dict):
        raise ValueError('Legacy settings must contain a JSON object.')
    fd, temp = tempfile.mkstemp(dir=DATA_DIR, suffix='.migration')
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        if json.loads(Path(temp).read_text(encoding='utf-8')) != json.loads(raw.decode('utf-8')):
            raise ValueError('Settings migration verification failed.')
        if not STATE.exists():
            os.replace(temp, STATE)
    finally:
        Path(temp).unlink(missing_ok=True)


def managed(path):
    return Path(path).resolve().parent == MANAGED.resolve()

def fingerprint(msg):
    mid = str(msg.get('Message-ID', '')).strip()
    if mid: return 'id:' + mid
    h = hashlib.sha256()
    for name in ('From','To','Cc','Subject','Date'):
        h.update(str(msg.get(name, '')).encode('utf-8', 'replace') + b'\0')
    for part in msg.walk():
        if not part.is_multipart():
            h.update(part.get_content_type().encode() + b'\0')
            h.update(part.get_payload(decode=True) or b'')
    return h.hexdigest()

def read_import(path):
    if Path(path).suffix.lower() == '.eml':
        yield BytesParser(policy=policy.compat32).parsebytes(Path(path).read_bytes())
    else:
        box = mailbox.mbox(path, create=False)
        try:
            for key in box.iterkeys(): yield box.get_message(key)
        finally: box.close()


def decode(value):
    if not value:
        return ''
    try:
        return str(make_header(decode_header(str(value))))
    except Exception:
        return str(value)


def body_parts(msg):
    plain, rich, attachments = [], [], []

    def collect(part):
        if part.is_multipart():
            if part.get_content_type() == 'message/rfc822' and (part.get_filename() or part.get_content_disposition() == 'attachment'):
                attachments.append(part)
                return
            payload = part.get_payload()
            for child in payload if isinstance(payload, list) else []:
                if isinstance(child, Message):
                    collect(child)
            return
        if part.get_filename() or part.get_content_disposition() == 'attachment':
            attachments.append(part)
            return
        ctype = part.get_content_type()
        if ctype not in ('text/plain', 'text/html'):
            return
        try:
            content = part.get_content()
            if not isinstance(content, str):
                content = content.decode(part.get_content_charset() or 'utf-8', errors='replace')
        except Exception:
            raw = part.get_payload(decode=True) or b''
            content = raw.decode(part.get_content_charset() or 'utf-8', errors='replace')
        (rich if ctype == 'text/html' else plain).append(content)

    collect(msg)
    return '\n'.join(plain), '\n'.join(rich), attachments


def clean_html(markup):
    # No remote images, scripts, styles, iframes or active links are loaded.
    markup = re.sub(r'<(script|style|iframe|object|svg)\b[^>]*>.*?</\1\s*>', '', markup, flags=re.I | re.S)
    markup = re.sub(r'<(img|link|meta|base)\b[^>]*>', '', markup, flags=re.I | re.S)
    tags = ['p', 'br', 'b', 'strong', 'i', 'em', 'u', 'ul', 'ol', 'li', 'blockquote', 'pre', 'code', 'h1', 'h2', 'h3', 'h4', 'table', 'thead', 'tbody', 'tr', 'th', 'td', 'hr', 'div', 'span']
    return bleach.clean(markup, tags=tags, attributes={}, strip=True)


def plain_from_html(markup):
    from html.parser import HTMLParser
    class Extract(HTMLParser):
        def __init__(self):
            super().__init__(); self.parts = []
        def handle_starttag(self, tag, attrs):
            if tag in ('p', 'br', 'div', 'li', 'tr', 'h1', 'h2', 'h3'):
                self.parts.append('\n')
        def handle_data(self, data): self.parts.append(data)
    parser = Extract(); parser.feed(clean_html(markup))
    return html.unescape(''.join(parser.parts)).strip()


def safe_filename(name):
    return re.sub(r'[<>:"/\\|?*\x00-\x1f]', '_', name).strip('. ')[:160] or 'attachment'


def attachment_bytes(part):
    data = part.get_payload(decode=True)
    if data is not None:
        return data
    inner = part.get_payload()
    if isinstance(inner, list) and inner:
        return inner[0].as_bytes(policy=policy.default)
    if isinstance(inner, str):
        return inner.encode('utf-8', 'replace')
    return b''


def archive_id(path):
    p = Path(path)
    size = p.stat().st_size
    digest = hashlib.sha256(str(size).encode('ascii'))
    with p.open('rb') as stream:
        for offset in (0, max(0, size // 2 - 2048), max(0, size - 4096)):
            stream.seek(offset)
            digest.update(stream.read(4096))
    return digest.hexdigest()


def fold_fragments(rows):
    """Map keys of headerless pseudo-messages onto the message that preceded them.

    An mbox body containing an unescaped "From " line is split by the parser
    into a phantom message. Those have no From, Subject or Date at all.
    """
    fragments = {}
    parent = None
    for row in rows:
        key, sender, recipient, subject, date, attached = row
        if sender or subject or date:
            parent = key
        elif parent is not None:
            fragments[key] = parent
    return fragments


class ScanThread(QThread):
    finished_scan = Signal(str, str, object)
    failed = Signal(str, str)
    progress = Signal(str, int, int)
    def __init__(self, path):
        super().__init__(); self.path = path
    def run(self):
        try:
            ident = archive_id(self.path)
            box = mailbox.mbox(self.path, create=False)
            rows = []
            try:
                total = len(box)
                for done, key in enumerate(box.iterkeys(), 1):
                    msg = box.get_message(key)
                    if msg is None: continue
                    rows.append((key, decode(msg.get('From')), decode(msg.get('To')), decode(msg.get('Subject')), decode(msg.get('Date')), any(p.get_filename() for p in msg.walk())))
                    if done % 500 == 0: self.progress.emit(self.path, done, total)
            finally:
                box.close()
            self.finished_scan.emit(self.path, ident, rows)
        except Exception as exc:
            self.failed.emit(self.path, str(exc))


class IndexThread(QThread):
    """Builds the FTS5 body index for one archive, keyed by archive id."""
    progress = Signal(int, int)
    finished_index = Signal(str)
    failed = Signal(str, str)
    def __init__(self, db_path, archive, path):
        super().__init__()
        self.db_path, self.archive, self.path = db_path, archive, path
    def run(self):
        try:
            conn = sqlite3.connect(self.db_path)
            try:
                conn.execute("CREATE VIRTUAL TABLE IF NOT EXISTS bodies USING fts5(archive UNINDEXED, key UNINDEXED, text, tokenize='unicode61')")
                conn.execute('DELETE FROM bodies WHERE archive = ?', (self.archive,))
                box = mailbox.mbox(self.path, create=False)
                batch = []
                try:
                    total = len(box)
                    for done, key in enumerate(box.iterkeys(), 1):
                        msg = box.get_message(key)
                        if msg is not None:
                            plain, rich, _ = body_parts(msg)
                            text = plain or plain_from_html(rich)
                            if text and text.strip(): batch.append((self.archive, str(key), text))
                        if len(batch) >= 500:
                            conn.executemany('INSERT INTO bodies (archive, key, text) VALUES (?,?,?)', batch); batch = []
                        if done % 500 == 0: self.progress.emit(done, total)
                    if batch: conn.executemany('INSERT INTO bodies (archive, key, text) VALUES (?,?,?)', batch)
                finally:
                    box.close()
                conn.commit()
            finally:
                conn.close()
            self.finished_index.emit(self.archive)
        except Exception as exc:
            self.failed.emit(self.archive, str(exc))


class ImportThread(QThread):
    """Builds the replacement managed archive in a temp file, off the UI thread."""
    built = Signal(str, object)
    failed = Signal(str)
    def __init__(self, destination, sources, deleted_keys):
        super().__init__()
        self.destination = destination
        self.sources = list(sources)
        self.deleted = set(deleted_keys)
    def run(self):
        temp = None
        try:
            fd, temp = tempfile.mkstemp(dir=MANAGED, suffix='.partial'); os.close(fd)
            out = mailbox.mbox(temp, create=False)
            seen = set(); remapped = set(); added = skipped = 0; errors = []
            try:
                if Path(self.destination).exists():
                    src = mailbox.mbox(self.destination, create=False)
                    try:
                        for key in src.iterkeys():
                            msg = src.get_message(key); newkey = out.add(msg); seen.add(fingerprint(msg))
                            if str(key) in self.deleted: remapped.add(str(newkey))
                    finally: src.close()
                for source in self.sources:
                    try:
                        for msg in read_import(source):
                            mark = fingerprint(msg)
                            if mark in seen: skipped += 1; continue
                            out.add(msg); seen.add(mark); added += 1
                    except Exception as exc: errors.append(f'{source}: {exc}')
                out.flush()
            finally: out.close()
            built = temp; temp = None
            self.built.emit(built, {'added': added, 'skipped': skipped, 'errors': errors, 'deleted': remapped})
        except Exception as exc:
            self.failed.emit(str(exc))
        finally:
            if temp and Path(temp).exists(): Path(temp).unlink(missing_ok=True)


class Floating(QDialog):
    def __init__(self, owner, name):
        super().__init__(owner, Qt.WindowType.Window)
        self.owner, self.name = owner, name
        self.setWindowTitle(name)
        self.setLayout(QVBoxLayout())
        self.layout().setContentsMargins(0,0,0,0)
    def closeEvent(self,event):
        event.ignore()
        self.owner.dock(self.name)

class MessageModel(QAbstractTableModel):
    """Read-only table model over (key, sender, recipient, subject, date, attached) rows."""
    HEADERS = ('From', 'Subject', 'Date', 'To', 'Attachment')
    FIELDS = (1, 3, 4, 2, 5)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.rows = []

    def set_rows(self, rows):
        self.beginResetModel()
        self.rows = list(rows)
        self.endResetModel()

    def rowCount(self, parent=None):
        return 0 if parent is not None and parent.isValid() else len(self.rows)

    def columnCount(self, parent=None):
        return 0 if parent is not None and parent.isValid() else len(self.HEADERS)

    def data(self, index, role=Qt.DisplayRole):
        if not index.isValid() or not 0 <= index.row() < len(self.rows):
            return None
        row = self.rows[index.row()]
        if role == Qt.DisplayRole:
            if index.column() == 4:
                return 'Yes' if row[5] else ''
            return row[self.FIELDS[index.column()]]
        if role == Qt.UserRole:
            return row[0]
        return None

    def headerData(self, section, orientation, role=Qt.DisplayRole):
        if role == Qt.DisplayRole and orientation == Qt.Orientation.Horizontal:
            return self.HEADERS[section]
        return None

    def key_at(self, row):
        return self.rows[row][0]


class Viewer(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle(APP + ' v1.4.2')
        self.resize(1250, 760)
        self.archives = {}  # path: {id, rows, box}
        self.closed_archives = set()
        self.trash = self.load_state()
        self.sort_specs = [(2, True)]
        self.print_jobs = []
        self.trusted = set()
        self.remote = False
        self.auto_columns = True
        self.fit_mode = None
        self.render_generation = 0
        self.profile = QWebEngineProfile(self)
        self.handler = HtmlSchemeHandler(self)
        self.profile.installUrlSchemeHandler(VIEW_SCHEME.encode('ascii'), self.handler)
        self.interceptor = OfflineInterceptor(self.profile)
        self.profile.setUrlRequestInterceptor(self.interceptor)
        self.worker = None
        self.import_thread = None
        self.index_thread = None
        self.index_ready = {}
        self.current = None
        self.message = None
        self.attachments = []
        self.current_extra = ''
        self.build_ui()
        self.restore_layout()
        QTimer.singleShot(0, self.resize_columns)
        QTimer.singleShot(0, self.load_managed)

    def load_state(self):
        try:
            data = json.loads(STATE.read_text(encoding='utf-8'))
            self.closed_archives = {str(Path(p).resolve()) for p in data.get('closed_archives', []) if isinstance(p, str)}
            return {k: set(v) for k, v in data.get('trash', {}).items()}
        except Exception: return {}

    def save_state(self):
        STATE.parent.mkdir(parents=True, exist_ok=True)
        tmp = STATE.with_suffix('.tmp')
        data = {
            'sort_specs': self.sort_specs,
            'trusted': sorted(self.trusted),
            'auto_columns': self.auto_columns,
            'column_widths': [self.table.columnWidth(i) for i in range(5)],
            'trash': {k: sorted(v) for k, v in self.trash.items()},
            'closed_archives': sorted(self.closed_archives),
            'workspace': self.workspace_state(),
            'window_geometry': bytes(self.saveGeometry().toBase64()).decode('ascii'),
        }
        tmp.write_text(json.dumps(data, indent=2), encoding='utf-8')
        tmp.replace(STATE)

    def restore_layout(self):
        workspace = {}
        try:
            data = json.loads(STATE.read_text(encoding='utf-8'))
            self.trusted = set(data.get('trusted', []))
            self.auto_action.setChecked(data.get('auto_columns', True))
            self.sort_specs = [(int(c), bool(d)) for c,d in data.get('sort_specs', [(2,True)]) if 0 <= int(c) < 5] or [(2,True)]
            for i,w in enumerate(data.get('column_widths', [])[:5]): self.table.setColumnWidth(i, int(w))
            self.update_sort_indicator()
            if data.get('window_geometry'):
                self.restoreGeometry(QByteArray.fromBase64(data['window_geometry'].encode('ascii')))
            workspace = data.get('workspace', {})
        except Exception:
            pass
        QTimer.singleShot(0, lambda: self.restore_workspace(workspace))

    def log(self, message):
        self.status.setText(message)
        self.console.append(f'[{datetime.now():%H:%M:%S}] {html.escape(message)}')

    def split(self,orientation):
        s=QSplitter(orientation); s.setChildrenCollapsible(False); s.setHandleWidth(7); return s
    def refresh(self):
        self.left.setVisible(any(not self.slots[n].isHidden() for n in ('Archives','Email List')))
        self.upper.setVisible(not self.left.isHidden() or not self.slots['Email Viewer'].isHidden())
    def toggle_float(self,name):
        if name in self.floating: self.dock(name); return
        self.capture_sizes()
        panel,button=self.panels[name]; slot=self.slots[name]
        dialog=Floating(self,name); self.floating[name]=dialog; dialog.resize(max(420,slot.width()),max(240,slot.height())); dialog.layout().addWidget(panel); slot.hide(); button.setText('Dock'); panel.show(); dialog.show(); self.refresh()
    def dock(self,name):
        panel,button=self.panels[name]; slot=self.slots[name]
        dialog=self.floating.pop(name,None)
        if dialog:
            slot.layout().addWidget(panel); dialog.hide(); dialog.deleteLater()
        button.setText('Float'); slot.show(); panel.show(); self.actions[name].setChecked(True); self.refresh()
    def hide_panel(self,name):
        self.capture_sizes()
        if name in self.floating: self.dock(name)
        self.slots[name].hide(); self.actions[name].setChecked(False); self.refresh()
    def show_panel(self,name): self.dock(name)
    def dock_all(self):
        for name in self.panels: self.dock(name)
    def reset_layout(self):
        self.dock_all(); QTimer.singleShot(0,self.default_sizes)
    def default_sizes(self):
        self.root.setSizes([max(200,self.root.height()-120),120]); self.upper.setSizes([int(self.upper.width()*.42),int(self.upper.width()*.58)]); self.left.setSizes([125,max(150,self.left.height()-125)])
        self.capture_sizes()

    def capture_sizes(self):
        for key, splitter in self.splitters.items():
            sizes = splitter.sizes()
            if len(sizes) == 2 and all(v > 0 for v in sizes):
                self.last_sizes[key] = sizes

    def workspace_state(self):
        self.capture_sizes()
        return {'sizes': self.last_sizes.copy(),
                'visible': {name: action.isChecked() for name, action in self.actions.items()}}

    def restore_workspace(self, state):
        self.default_sizes()
        if not isinstance(state, dict): return
        sizes = state.get('sizes', {})
        if isinstance(sizes, dict):
            for key, splitter in self.splitters.items():
                values = sizes.get(key)
                if isinstance(values, list) and len(values) == 2 and all(type(v) is int and 0 < v < 100000 for v in values):
                    splitter.setSizes(values)
        self.capture_sizes()
        visible = state.get('visible', {})
        if isinstance(visible, dict):
            for name in self.panels:
                if visible.get(name) is False: self.hide_panel(name)

    def make_panel(self, name, content, parent):
        slot=QWidget(); slot.setLayout(QVBoxLayout()); slot.layout().setContentsMargins(0,0,0,0); slot.setMinimumSize(0,0); parent.addWidget(slot)
        panel=QWidget(); layout=QVBoxLayout(panel); layout.setContentsMargins(3,3,3,3); layout.setSpacing(3)
        bar=QHBoxLayout(); bar.addWidget(QLabel(name)); bar.addStretch()
        button=QPushButton('Float'); button.clicked.connect(lambda checked=False,n=name:self.toggle_float(n)); bar.addWidget(button)
        hide=QPushButton('Hide'); hide.clicked.connect(lambda checked=False,n=name:self.hide_panel(n)); bar.addWidget(hide); layout.addLayout(bar)
        content.setMinimumSize(0,0); content.setSizePolicy(QSizePolicy.Policy.Ignored,QSizePolicy.Policy.Ignored); layout.addWidget(content,1)
        slot.layout().addWidget(panel); self.slots[name]=slot; self.panels[name]=(panel,button)

    def build_ui(self):
        self.panels={}; self.slots={}; self.floating={}; self.actions={}; self.last_sizes={}
        self.root=self.split(Qt.Orientation.Vertical)
        self.upper=self.split(Qt.Orientation.Horizontal)
        self.left=self.split(Qt.Orientation.Vertical)
        self.splitters={'root':self.root,'upper':self.upper,'left':self.left}
        self.root.addWidget(self.upper); self.upper.addWidget(self.left)
        self.setCentralWidget(self.root)
        self.root.setStretchFactor(0,1)
        toolbar = QToolBar('Actions', self)
        toolbar.setObjectName('ActionsToolbar')
        toolbar.setMovable(True)
        self.addToolBar(Qt.TopToolBarArea, toolbar)
        for label, handler in [('Open MBOX(s)', self.open_files), ('Import Emails / MBOX Archives...', self.import_emails), ('Move to Trash', self.move_to_trash),
                               ('Restore', self.restore), ('Export MBOX (Exclude Trash)', self.export_cleaned),
                               ('Export email', self.export_message), ('Print', self.print_message)]:
            action = toolbar.addAction(label)
            action.triggered.connect(handler)
            if label == 'Move to Trash': self.trash_action = action
            if label == 'Restore': self.restore_action = action
        toolbar.addSeparator()
        toolbar.addWidget(QLabel('Search: '))
        self.search = QLineEdit()
        self.search.setPlaceholderText('Sender, recipient, subject, date, or 2024-01 (selected archive)')
        self.search.setToolTip('One substring over sender, recipient, subject and date.\n'
                               'An ISO date narrows by day (2024-01-31), month (2024-01), year (2024) '
                               'or range (2023-06-01..2023-07-01, whole days included); combine with text, all terms must match.')
        self.search.setMinimumWidth(220)
        self.search_timer = QTimer(self); self.search_timer.setSingleShot(True); self.search_timer.setInterval(180)
        self.search_timer.timeout.connect(self.refresh_list)
        self.search.textChanged.connect(lambda *_: self.search_timer.start())
        toolbar.addWidget(self.search)
        self.body_toggle = QCheckBox('Bodies')
        self.body_toggle.setToolTip('Search message bodies. Builds a full-text index for the selected archive the first time.')
        self.body_toggle.toggled.connect(self.toggle_body_search)
        toolbar.addWidget(self.body_toggle)

        self.tree = QTreeWidget()
        self.tree.setHeaderLabel('Archives')
        self.tree.itemSelectionChanged.connect(self.refresh_list)
        self.tree.setContextMenuPolicy(Qt.CustomContextMenu)
        self.tree.customContextMenuRequested.connect(self.archive_menu)
        self.make_panel('Archives', self.tree, self.left)

        self.model = MessageModel(self)
        self.table = QTableView()
        self.table.setModel(self.model)
        self.table.setSortingEnabled(False)
        self.table.setWordWrap(False)
        self.table.setTextElideMode(Qt.ElideRight)
        self.table.verticalHeader().setVisible(False)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.Interactive)
        header.setSectionsClickable(True)
        header.sectionClicked.connect(self.header_sort)
        self.update_sort_indicator()
        toolbar.addAction('Sort options', self.sort_dialog)
        self.table.selectionModel().selectionChanged.connect(self.show_message)
        self.table.setContextMenuPolicy(Qt.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self.email_menu)
        self.table.viewport().installEventFilter(self)
        header.setMinimumSectionSize(35)
        self.make_panel('Email List', self.table, self.left)

        pane = QWidget()
        pane_layout = QVBoxLayout(pane)
        pane_layout.setContentsMargins(6, 6, 6, 6)
        self.heading = QLabel('Open one or more MBOX archives to begin.')
        self.heading.setWordWrap(True)
        pane_layout.addWidget(self.heading)
        controls = QHBoxLayout()
        self.mode = QComboBox(); self.mode.addItems(['HTML View','Plain Text','View Source'])
        self.mode.currentTextChanged.connect(self.render_current)
        controls.addWidget(self.mode)
        controls.addStretch(1)
        for label, delta in [('-', -.1), ('100%', 0), ('+', .1)]:
            button = QPushButton(label)
            button.setMinimumWidth(0); button.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Fixed)
            button.clicked.connect(lambda checked=False, d=delta: self.zoom(d))
            controls.addWidget(button)
            if delta == 0: self.zoom_button = button
        for label, mode in [("Fit Width", "width"), ("Fit Page", "page")]:
            button = QPushButton(label); button.clicked.connect(lambda checked=False, m=mode: self.fit(m)); controls.addWidget(button)
        pane_layout.addLayout(controls)
        self.viewer = QWebEngineView()
        self.viewer.setPage(self.new_page(self.viewer))
        pane_layout.addWidget(self.viewer, 1)
        self.viewer.loadFinished.connect(self.loaded_message)
        self.viewer.installEventFilter(self)
        image_row = QHBoxLayout()
        self.privacy_label = QLabel('External content blocked for privacy.')
        self.privacy_label.setWordWrap(True)
        image_row.addWidget(self.privacy_label, 1)
        self.image_button = QPushButton('Load Images'); self.image_button.clicked.connect(self.load_images)
        image_row.addWidget(self.image_button)
        pane_layout.addLayout(image_row)
        attachments_row = QHBoxLayout()
        pane_layout.addLayout(attachments_row)
        attachments_row.addWidget(QLabel('Attachments:'))
        self.attach_combo = QComboBox()
        attachments_row.addWidget(self.attach_combo, 1)
        open_button = QPushButton('Open attachment')
        open_button.setToolTip('Extract to the Opened Attachments folder and open with the default application')
        open_button.clicked.connect(self.open_attachment)
        attachments_row.addWidget(open_button)
        save_button = QPushButton('Save attachment')
        save_button.clicked.connect(self.save_attachment)
        attachments_row.addWidget(save_button)
        self.make_panel('Email Viewer', pane, self.upper)

        self.console = QTextEdit()
        self.console.setReadOnly(True)
        self.console.setPlaceholderText('Application messages and activity will appear here.')
        self.console.setMinimumHeight(20)
        self.make_panel('Command Console', self.console, self.root)
        self.root.setStretchFactor(1,0); self.left.setStretchFactor(0,0); self.left.setStretchFactor(1,1)

        self.status = QLabel('Ready - original archives are never modified.')
        self.statusBar().addWidget(self.status, 1)
        self.scan_progress_bar = QProgressBar()
        self.scan_progress_bar.setMaximumWidth(220)
        self.scan_progress_bar.setTextVisible(False)
        self.scan_progress_bar.setVisible(False)
        self.statusBar().addPermanentWidget(self.scan_progress_bar)
        menu = self.menuBar().addMenu('File')
        shortcuts = {'Open MBOX(s)': QKeySequence.StandardKey.Open,
                     'Export selected email': QKeySequence.StandardKey.Save}
        for label, handler in [('Open MBOX(s)', self.open_files), ('Open Managed Archive...', self.open_managed_archives), ('Import Emails / MBOX Archives...', self.import_emails),
                               ('Export MBOX (Exclude Trash)', self.export_cleaned),
                               ('Export selected email', self.export_message)]:
            action = QAction(label, self)
            if label in shortcuts: action.setShortcut(shortcuts[label])
            action.triggered.connect(handler)
            menu.addAction(action)
        find = QAction('Search', self)
        find.setShortcut(QKeySequence.StandardKey.Find)
        find.triggered.connect(lambda: (self.search.setFocus(), self.search.selectAll()))
        menu.addSeparator(); menu.addAction(find)
        quit_action = QAction('Quit', self)
        quit_action.setShortcut(QKeySequence.StandardKey.Quit)
        quit_action.triggered.connect(self.close)
        menu.addSeparator(); menu.addAction(quit_action)
        view_menu = self.menuBar().addMenu('View')
        for name in self.panels:
            action=view_menu.addAction(name); action.setCheckable(True); action.setChecked(True)
            action.triggered.connect(lambda checked,n=name:self.show_panel(n) if checked else self.hide_panel(n)); self.actions[name]=action
        view_menu.addAction("Dock All Panels", self.dock_all)
        view_menu.addSeparator()
        reset = QAction('Reset Layout', self)
        reset.triggered.connect(self.reset_layout)
        view_menu.addAction(reset)
        self.auto_action = view_menu.addAction('Auto-fit Columns')
        self.auto_action.setCheckable(True); self.auto_action.setChecked(True)
        self.auto_action.toggled.connect(self.toggle_columns)
        settings = self.menuBar().addMenu('Settings')
        settings.addAction('Manage Trusted Senders', self.manage_trusted)
        settings.addAction('Open Settings File Location', self.open_settings)
        menu.addAction('Open Managed Archives Folder', self.open_managed)
        self.update_actions()
        self.fit_timer = QTimer(self); self.fit_timer.setSingleShot(True); self.fit_timer.timeout.connect(self.apply_fit)
        self.log('Ready - original archives are never modified.')

    def open_files(self):
        if self.busy(): return
        paths, _ = QFileDialog.getOpenFileNames(self, 'Open MBOX archives', '', 'MBOX archives (*.mbox *.mbx);;All files (*)')
        if not paths: return
        self.pending = [str(Path(p).resolve()) for p in paths if str(Path(p).resolve()) not in self.archives]
        self.scan_next()

    def scan_next(self):
        if not self.pending:
            self.log('Archives loaded.'); return
        path = self.pending.pop(0)
        self.log(f'Indexing {Path(path).name} - please wait...')
        self.worker = ScanThread(path)
        self.worker.finished_scan.connect(self.scanned)
        self.worker.failed.connect(self.scan_failed)
        self.worker.progress.connect(self.scan_progress)
        self.scan_progress_bar.setRange(0, 0)
        self.scan_progress_bar.setVisible(True)
        self.worker.start()

    def scan_progress(self, path, done, total):
        self.scan_progress_bar.setRange(0, max(1, total))
        self.scan_progress_bar.setValue(done)
        self.status.setText(f'Indexing {Path(path).name}: {done:,} of {total:,} messages...')

    def scanned(self, path, ident, rows):
        self.scan_progress_bar.setVisible(False)
        try:
            box = mailbox.mbox(path, create=False)
            self.archives[path] = {'id': ident, 'rows': rows, 'box': box, 'fragments': fold_fragments(rows)}
            item = QTreeWidgetItem(self.tree, [Path(path).name]); item.setData(0, Qt.UserRole, (path, 'inbox'))
            inbox = QTreeWidgetItem(item, ['All Emails']); inbox.setData(0, Qt.UserRole, (path, 'inbox'))
            trash_item = QTreeWidgetItem(item, ['Trash']); trash_item.setData(0, Qt.UserRole, (path, 'trash'))
            self.archives[path]['item'] = item
            self.update_counts(path)
            if path in self.closed_archives:
                self.closed_archives.discard(path)
                self.save_state()
            item.setExpanded(True)
            if not self.tree.selectedItems(): self.tree.setCurrentItem(item)
            folded = len(self.archives[path]['fragments'])
            if self.body_toggle.isChecked(): QTimer.singleShot(0, self.ensure_index)
            self.log(f'Indexed {len(rows) - folded:,} messages from {Path(path).name}.'
                     + (f' Folded {folded:,} unescaped "From " line(s) back into their parent message.' if folded else ''))
            if not rows:
                QMessageBox.warning(self, 'No messages found',
                    f'{Path(path).name} was opened but contains no messages.\n\n'
                    'The file may be empty, or it may not be a real mbox archive '
                    '(a corrupt or partial download looks the same from here). '
                    'It has been opened read-only and nothing was changed.')
        except Exception as exc:
            QMessageBox.warning(self, 'Open error', str(exc))
        self.scan_next()

    def scan_failed(self, path, error):
        self.scan_progress_bar.setVisible(False)
        QMessageBox.warning(self, 'MBOX indexing failed', f'{path}\n\n{error}')
        self.scan_next()

    def selected_archive(self):
        items = self.tree.selectedItems()
        if not items: return None
        return items[0].data(0, Qt.UserRole)

    def toggle_body_search(self, checked):
        if checked: self.ensure_index()
        else: self.refresh_list()

    def ensure_index(self):
        choice = self.selected_archive()
        if not choice: self.refresh_list(); return
        path = choice[0]; archive = self.archives.get(path)
        if not archive: self.refresh_list(); return
        if self.index_ready.get(archive['id']): self.refresh_list(); return
        if self.index_thread is not None and self.index_thread.isRunning(): return
        SEARCH_DB.parent.mkdir(parents=True, exist_ok=True)
        self.index_thread = IndexThread(str(SEARCH_DB), archive['id'], path)
        self.index_thread.progress.connect(self.index_progress)
        self.index_thread.finished_index.connect(self.index_finished)
        self.index_thread.failed.connect(self.index_failed)
        self.scan_progress_bar.setRange(0, 0)
        self.scan_progress_bar.setVisible(True)
        self.status.setText(f'Indexing message bodies for {Path(path).name} - please wait...')
        self.index_thread.start()

    def index_progress(self, done, total):
        self.scan_progress_bar.setRange(0, max(1, total))
        self.scan_progress_bar.setValue(done)
        self.status.setText(f'Indexing message bodies: {done:,} of {total:,}...')

    def index_finished(self, archive_id):
        self.index_ready[archive_id] = True
        self.scan_progress_bar.setVisible(False)
        self.refresh_list()

    def index_failed(self, archive_id, message):
        self.scan_progress_bar.setVisible(False)
        self.body_toggle.setChecked(False)
        QMessageBox.critical(self, 'Body search unavailable', message)

    def body_match_keys(self, archive, query):
        """Keys matching the query in the body index, or None when not applicable."""
        if not query or not self.index_ready.get(archive['id']): return None
        terms = re.findall(r'\w+', query)
        if not terms: return None
        expression = ' AND '.join('"' + t.replace('"', '""') + '"' for t in terms)
        try:
            conn = sqlite3.connect(str(SEARCH_DB))
            try:
                found = {row[0] for row in conn.execute('SELECT key FROM bodies WHERE archive = ? AND bodies MATCH ?', (archive['id'], expression))}
            finally:
                conn.close()
        except sqlite3.Error: return set()
        return {int(k) for k in found if str(k).lstrip('-').isdigit()}

    def refresh_list(self, *_):
        self.table.blockSignals(True); self.model.set_rows([])
        self.current = None; self.message = None; self.attachments = []; self.current_extra = ''
        self.remote = False; self.interceptor.allow_images = False
        self.privacy_label.setText('External content blocked for privacy.')
        self.viewer.stop()
        self.image_button.setText("Load Images")
        self.viewer.setHtml(''); self.heading.setText('Select a message.'); self.attach_combo.clear()
        choice = self.selected_archive()
        if choice:
            path, mode = choice; archive = self.archives.get(path)
            if archive:
                text_query, date_bounds = parse_date_query(self.search.text())
                query = text_query.casefold()
                deleted = self.trash.get(archive['id'], set())
                fragments = archive.get('fragments', {})
                body_hits = self.body_match_keys(archive, text_query) if self.body_toggle.isChecked() else None
                rows = [(key, sender, recipient, subject, date, attached) for key, sender, recipient, subject, date, attached in archive['rows']
                        if key not in fragments
                        and (str(key) in deleted) == (mode == 'trash')
                        and date_in_bounds(date, date_bounds)
                        and (query in (sender+' '+recipient+' '+subject+' '+date).casefold() or (body_hits is not None and key in body_hits))]
                rows = sort_rows(rows, self.sort_specs)
                self.model.set_rows(rows)
                self.log(f'{len(rows):,} messages shown · {Path(path).name} · {mode}')
        self.table.blockSignals(False)
        self.update_actions()

    def show_message(self, *_):
        choice = self.selected_archive(); items = self.table.selectionModel().selectedRows()
        self.update_actions()
        if not choice or not items:
            self.current = None; self.message = None; self.attachments = []; self.viewer.stop(); self.viewer.setHtml(''); self.heading.setText('Select a message.'); self.attach_combo.clear(); return
        path, _ = choice; key = self.model.key_at(items[0].row())
        try:
            msg = self.archives[path]['box'].get_message(key)
            if msg is None: return
            self.current = (path, key); self.message = msg
            self.current_extra = self.fragment_text(path, key)
            self.remote = self.sender_address() in self.trusted and bool(self.sender_address())
            plain, rich, self.attachments = body_parts(msg)
            subject = decode(msg.get('Subject'))
            self.heading.setText(f'<b>{html.escape(subject)}</b><br>From: {html.escape(decode(msg.get("From")))}<br>To: {html.escape(decode(msg.get("To")))}<br>Date: {html.escape(decode(msg.get("Date")))}')
            self.render_current()
            self.attach_combo.clear()
            for i, part in enumerate(self.attachments):
                self.attach_combo.addItem(decode(part.get_filename()) or f'attachment_{i+1}', i)
        except Exception as exc:
            QMessageBox.warning(self, 'Message error', str(exc))

    def busy(self):
        if self.worker is not None and self.worker.isRunning():
            QMessageBox.information(self, 'Indexing', 'Please wait for indexing to finish.'); return True
        if self.import_thread is not None and self.import_thread.isRunning():
            QMessageBox.information(self, 'Importing', 'Please wait for the import to finish.'); return True
        if self.index_thread is not None and self.index_thread.isRunning():
            QMessageBox.information(self, 'Indexing', 'Please wait for body indexing to finish.'); return True
        return False

    def open_settings(self):
        self.save_state()
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(STATE.parent)))

    def open_managed(self):
        MANAGED.mkdir(parents=True, exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(MANAGED)))

    def load_managed(self):
        if self.busy(): return
        self.pending = [str(p.resolve()) for p in MANAGED.glob('*.mbox') if str(p.resolve()) not in self.archives and str(p.resolve()) not in self.closed_archives]
        if self.pending: self.scan_next()

    def open_managed_archives(self):
        if self.busy(): return
        paths = sorted({str(p.resolve()) for p in MANAGED.glob('*.mbox')
                        if p.is_file() and managed(p) and str(p.resolve()) not in self.archives},
                       key=lambda p: Path(p).name.casefold())
        if not paths:
            QMessageBox.information(self, 'Open Managed Archive', 'No closed managed archives are available.'); return
        dialog = QDialog(self)
        dialog.setWindowTitle('Open Managed Archive')
        dialog.resize(500, 360)
        layout = QVBoxLayout(dialog)
        layout.addWidget(QLabel('Select the managed archives you wish to reopen.'))
        choices = QListWidget(dialog)
        for path in paths:
            item = QListWidgetItem(Path(path).name, choices)
            item.setData(Qt.UserRole, path)
            item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
            item.setCheckState(Qt.Unchecked)
        layout.addWidget(choices)
        controls = QHBoxLayout()
        for label, state in [('Select All', Qt.Checked), ('Deselect All', Qt.Unchecked)]:
            button = QPushButton(label)
            button.clicked.connect(lambda checked=False, state=state: [choices.item(i).setCheckState(state) for i in range(choices.count())])
            controls.addWidget(button)
        controls.addStretch()
        layout.addLayout(controls)
        buttons = QDialogButtonBox(QDialogButtonBox.Open | QDialogButtonBox.Cancel)
        open_button = buttons.button(QDialogButtonBox.Open)
        open_button.setText('Open Selected')
        def selected_paths():
            return [choices.item(i).data(Qt.UserRole) for i in range(choices.count()) if choices.item(i).checkState() == Qt.Checked]
        open_button.setEnabled(False)
        choices.itemChanged.connect(lambda item: open_button.setEnabled(bool(selected_paths())))
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        if dialog.exec() == QDialog.Accepted:
            self.pending = selected_paths()
            if self.pending: self.scan_next()

    def import_emails(self):
        self.import_into()

    def import_into(self, destination=None):
        if self.busy(): return
        paths, _ = QFileDialog.getOpenFileNames(self, 'Import emails', '', 'Email archives (*.eml *.mbox *.mbx)')
        if not paths: return
        MANAGED.mkdir(parents=True, exist_ok=True)
        if destination is not None:
            dest = Path(destination)
            if not managed(dest) or not dest.is_file():
                QMessageBox.warning(self, 'Invalid destination', 'Select an existing managed archive.'); return
        else:
            existing = sorted(MANAGED.glob('*.mbox'))
            choice, ok = QInputDialog.getItem(self, 'Destination', 'Managed archive:', ['Create new archive'] + [p.name for p in existing], 0, False)
            if not ok: return
            if choice == 'Create new archive':
                name, ok = QInputDialog.getText(self, 'New archive', 'Archive name:')
                if not ok or not name.strip(): return
                dest = MANAGED / (safe_filename(Path(name).stem) + '.mbox')
                if dest.exists(): QMessageBox.warning(self, 'Archive exists', 'Choose the existing archive instead.'); return
            else: dest = MANAGED / choice
        if not managed(dest) or dest.is_symlink() or any(Path(p).resolve() == dest.resolve() for p in paths):
            QMessageBox.warning(self, 'Invalid destination', 'Cannot import an archive into itself or outside managed storage.'); return
        path = str(dest.resolve())
        deleted = set(self.trash.get(archive_id(path), set())) if dest.exists() else set()
        self.import_thread = ImportThread(path, paths, deleted)
        self.import_thread.built.connect(lambda temp, result: self.import_built(path, dest, temp, result))
        self.import_thread.failed.connect(lambda message: self.import_failed(message))
        self.scan_progress_bar.setRange(0, 0)
        self.scan_progress_bar.setVisible(True)
        self.status.setText(f'Importing into {dest.name} - please wait...')
        self.import_thread.start()

    def import_progress_done(self):
        self.scan_progress_bar.setVisible(False)

    def import_failed(self, message):
        self.import_progress_done()
        QMessageBox.critical(self, 'Import failed', message)

    def import_built(self, path, dest, temp, result):
        self.import_progress_done()
        added, skipped, errors = result['added'], result['skipped'], result['errors']
        summary = f'{added:,} new emails; {skipped:,} duplicates skipped; {len(errors)} source errors.'
        if errors: summary += '\n' + '\n'.join(errors)
        old = self.archives.get(path)
        if not added:
            Path(temp).unlink(missing_ok=True)
            self.log(summary)
            QMessageBox.information(self, 'Nothing imported', summary); return
        if QMessageBox.question(self, 'Confirm import', summary + f'\n\nImport into {dest.name}? Original sources remain unchanged.') != QMessageBox.Yes:
            Path(temp).unlink(missing_ok=True)
            self.log(summary); return
        if old: old['box'].close()
        try: os.replace(temp, path)
        except Exception as exc:
            if old: old['box'] = mailbox.mbox(path, create=False)
            Path(temp).unlink(missing_ok=True)
            QMessageBox.critical(self, 'Import failed', str(exc)); return
        self.trash[archive_id(path)] = result['deleted']
        if old:
            self.archives.pop(path); self.tree.takeTopLevelItem(self.tree.indexOfTopLevelItem(old['item']))
        self.save_state()
        self.pending = [path]; self.scan_next()
        self.log('Import complete: ' + summary)
        QMessageBox.information(self, 'Import complete', summary)

    def archive_menu(self, pos):
        item = self.tree.itemAt(pos)
        if item is None:
            menu = QMenu(self)
            menu.addAction('Open MBOX(s)...', self.open_files)
            menu.addAction('Open Managed Archive...', self.open_managed_archives)
            menu.addAction('Import Emails / MBOX Archives...', self.import_emails)
            menu.exec(self.tree.viewport().mapToGlobal(pos))
            return
        choice = item.data(0, Qt.UserRole)
        if not choice or choice[0] not in self.archives: return
        path = choice[0]
        menu = QMenu(self)
        imp = menu.addAction('Import Emails / MBOX Archives...')
        imp.setEnabled(managed(path))
        exp = menu.addAction('Export MBOX (Exclude Trash)...')
        menu.addSeparator()
        loc = menu.addAction('Open File Location')
        menu.addSeparator()
        close = menu.addAction('Close Archive')
        action = menu.exec(self.tree.viewport().mapToGlobal(pos))
        if action == imp: self.import_into(path)
        elif action == exp: self.export_archive(path)
        elif action == loc: QDesktopServices.openUrl(QUrl.fromLocalFile(str(Path(path).parent)))
        elif action == close: self.close_archive(path)

    def close_archive(self, path):
        if self.busy() or path not in self.archives: return
        if QMessageBox.question(self, 'Close Archive',
                f'Close {Path(path).name}?\n\nThe MBOX file will not be deleted or modified. Trash records will be retained.') != QMessageBox.Yes: return
        archive = self.archives[path]
        selected = self.selected_archive()
        self.closed_archives.add(path)
        try:
            self.save_state()
        except Exception as exc:
            self.closed_archives.discard(path)
            QMessageBox.warning(self, 'Close Archive', f'Could not save settings: {exc}'); return
        archive['box'].close()
        self.archives.pop(path)
        self.tree.blockSignals(True)
        try:
            self.tree.takeTopLevelItem(self.tree.indexOfTopLevelItem(archive['item']))
            if selected and selected[0] == path:
                self.tree.setCurrentItem(None)
                self.tree.clearSelection()
        finally:
            self.tree.blockSignals(False)
        if selected and selected[0] == path: self.refresh_list()
        self.log(f'Closed archive: {Path(path).name}. File and Trash records retained.')

    def update_counts(self, path):
        a = self.archives[path]; item = a['item']; total = len(a['rows']) - len(a.get('fragments', {}))
        deleted = self.trash.get(a['id'], set()); n = sum(str(r[0]) in deleted for r in a['rows'])
        item.setText(0, Path(path).name + (' [Managed]' if managed(path) else ' [Read-only]'))
        item.child(0).setText(0, f'All Emails ({total-n:,})'); item.child(1).setText(0, f'Trash ({n:,})')

    def update_actions(self):
        choice = self.selected_archive(); selected = bool(self.table.selectionModel().selectedRows())
        self.trash_action.setEnabled(bool(choice and selected and choice[1] == 'inbox'))
        self.restore_action.setEnabled(bool(choice and selected and choice[1] == 'trash'))

    def email_menu(self, pos):
        menu = QMenu(self); menu.addAction(self.trash_action); menu.addAction(self.restore_action)
        menu.exec(self.table.viewport().mapToGlobal(pos))

    def change_trash(self, restore):
        choice = self.selected_archive()
        if not choice or choice[1] != ('trash' if restore else 'inbox'): return
        path = choice[0]; keys = {str(self.model.key_at(i.row())) for i in self.table.selectionModel().selectedRows()}
        if not keys: return
        deleted = self.trash.setdefault(self.archives[path]['id'], set())
        if restore: deleted.difference_update(keys)
        else: deleted.update(keys)
        self.save_state(); self.update_counts(path); self.refresh_list()
        self.log(f'{len(keys):,} emails ' + ('restored.' if restore else 'moved to Trash.'))

    def move_to_trash(self): self.change_trash(False)
    def restore(self): self.change_trash(True)

    def quarantine(self, path):
        """Flag an extracted file as downloaded so Gatekeeper vets it before the first open."""
        if sys.platform != 'darwin': return
        value = f'0081;{int(datetime.now().timestamp()):x};{APP};'
        try:
            os.setxattr(path, 'com.apple.quarantine', value.encode('utf-8'))
        except (AttributeError, OSError):
            try: subprocess.run(['/usr/bin/xattr', '-w', 'com.apple.quarantine', value, str(path)], capture_output=True, timeout=5)
            except (OSError, subprocess.SubprocessError): pass

    def open_attachment(self):
        index = self.attach_combo.currentIndex()
        if not 0 <= index < len(self.attachments): return
        part = self.attachments[index]
        name = safe_filename(decode(part.get_filename()) or 'attachment.bin')
        data = attachment_bytes(part)
        suffix = Path(name).suffix or mimetypes.guess_extension(part.get_content_type()) or '.bin'
        folder = DATA_DIR / 'Opened Attachments'
        path = folder / f'{Path(name).stem}-{hashlib.sha1(data).hexdigest()[:8]}{suffix}'
        try:
            folder.mkdir(parents=True, exist_ok=True)
            if not path.exists(): path.write_bytes(data)
            self.quarantine(path)
            if QDesktopServices.openUrl(QUrl.fromLocalFile(str(path))):
                self.log(f'Opened attachment: {path}')
            else:
                QMessageBox.warning(self, 'Open failed', 'No application accepted this file. Use Save attachment instead.')
        except Exception as exc: QMessageBox.critical(self, 'Open failed', str(exc))

    def save_attachment(self):
        index = self.attach_combo.currentIndex()
        if not 0 <= index < len(self.attachments): return
        part = self.attachments[index]
        name = safe_filename(decode(part.get_filename()) or 'attachment.bin')
        path, _ = QFileDialog.getSaveFileName(self, 'Save attachment', name)
        if not path: return
        try:
            if Path(path).exists() and (Path(path).suffix.lower() in ('.mbox', '.mbx') or managed(path) or any(Path(path).resolve() == Path(a).resolve() for a in self.archives)):
                QMessageBox.warning(self, 'Protected archive', 'Choose a different output file.'); return
            if Path(path).exists() and QMessageBox.question(self, 'Overwrite?', 'Replace existing file?') != QMessageBox.Yes: return
            Path(path).write_bytes(attachment_bytes(part))
            self.log(f'Saved attachment: {path}')
        except Exception as exc: QMessageBox.critical(self, 'Save failed', str(exc))

    def fragment_text(self, path, key):
        """Text of any unescaped-From fragments that belong to this message."""
        archive = self.archives.get(path) or {}
        box = archive.get('box')
        if box is None: return ''
        pieces = []
        for frag_key, parent in archive.get('fragments', {}).items():
            if parent != key: continue
            try: frag = box.get_message(frag_key)
            except Exception: frag = None
            if frag is None: continue
            head = frag.get_unixfrom() or ''
            body = frag.get_payload()
            if not isinstance(body, str): body = ''
            text = (head + '\n' + body).strip('\n')
            if text: pieces.append(text)
        return '\n'.join(pieces)

    def message_text(self):
        if self.message is None: return ''
        plain, rich, _ = body_parts(self.message)
        headers = '\n'.join(f'{h}: {decode(self.message.get(h))}' for h in ('From', 'To', 'Date', 'Subject'))
        body = plain or plain_from_html(rich)
        if self.current_extra: body = (body + '\n' + self.current_extra).strip('\n')
        return headers+'\n\n'+body

    def export_message(self):
        if not self.current: return
        stem = safe_filename(decode(self.message.get('Subject')) or 'email')
        path, chosen = QFileDialog.getSaveFileName(self, 'Export selected email', stem+'.eml', 'Email (*.eml);;PDF (*.pdf);;Text (*.txt)')
        if not path: return
        suffix = {'Email (*.eml)': '.eml', 'PDF (*.pdf)': '.pdf', 'Text (*.txt)': '.txt'}.get(chosen, '.eml')
        if Path(path).suffix.lower() not in ('.eml', '.pdf', '.txt'): path += suffix
        try:
            if Path(path).exists() and (Path(path).suffix.lower() in ('.mbox', '.mbx') or managed(path) or any(Path(path).resolve() == Path(a).resolve() for a in self.archives)):
                QMessageBox.warning(self, 'Protected archive', 'Choose a different output file.'); return
            if Path(path).exists() and QMessageBox.question(self, 'Overwrite?', 'Replace existing file?') != QMessageBox.Yes: return
            if path.lower().endswith('.eml'):
                Path(path).write_bytes(self.message.as_bytes(policy=policy.default))
            elif path.lower().endswith('.txt'):
                Path(path).write_text(self.message_text(), encoding='utf-8')
            elif path.lower().endswith('.pdf'):
                self.export_pdf(path)
                return
            else:
                raise ValueError('Choose .eml, .txt or .pdf')
            self.log(f'Exported: {path}')
        except Exception as exc: QMessageBox.critical(self, 'Export failed', str(exc))

    def new_page(self, parent):
        page = OfflinePage(self.profile, parent)
        for name in ('JavascriptEnabled','LocalContentCanAccessRemoteUrls','LocalContentCanAccessFileUrls','PluginsEnabled','JavascriptCanOpenWindows'):
            page.settings().setAttribute(getattr(QWebEngineSettings.WebAttribute, name), False)
        return page

    def sender_address(self):
        return parseaddr(decode(self.message.get('From')))[1].casefold() if self.message else ''

    def load_images(self):
        if self.message is None: return
        if self.remote:
            self.remote = False; self.render_current(); return
        dialog = QMessageBox(self); dialog.setWindowTitle('Load external images?')
        dialog.setText('Sender: ' + (self.sender_address() or '(unknown)'))
        dialog.setInformativeText('Remote images can disclose your IP address and that you opened this email. Sender addresses can be forged. Only proceed if you accept this risk.')
        once = dialog.addButton('This message only', QMessageBox.AcceptRole)
        always = dialog.addButton('Always allow this sender', QMessageBox.AcceptRole)
        always.setEnabled(bool(self.sender_address()))
        dialog.addButton(QMessageBox.Cancel); dialog.exec()
        if dialog.clickedButton() not in (once, always): return
        if dialog.clickedButton() == always: self.trusted.add(self.sender_address()); self.save_state()
        self.remote = True; self.render_current()

    def manage_trusted(self):
        if not self.trusted:
            QMessageBox.information(self, 'Trusted senders', 'No trusted senders saved.'); return
        sender, ok = QInputDialog.getItem(self, 'Trusted senders', 'Select a sender to remove:', sorted(self.trusted), 0, False)
        if ok and QMessageBox.question(self, 'Remove trust?', sender) == QMessageBox.Yes:
            self.trusted.discard(sender); self.save_state()
            if sender == self.sender_address(): self.remote = False; self.render_current()

    def render_current(self, *_):
        if self.message is not None:
            self.render_generation += 1
            self.viewer.stop()
            self.interceptor.allow_images = self.remote
            self.privacy_label.setText('Remote images allowed for this message.' if self.remote else 'External content blocked for privacy.')
            self.image_button.setText('Block Images' if self.remote else 'Load Images')
            self.viewer.setUrl(self.handler.put(f'm{self.render_generation}', render_html(self.message, self.mode.currentText(), remote=self.remote, extra=self.current_extra)))

    def loaded_message(self, ok):
        if not ok: return
        self.viewer.page().runJavaScript('window.scrollTo(0,0)', 1)
        if self.fit_mode: self.fit_timer.start(100)

    def set_zoom(self, factor):
        self.viewer.setZoomFactor(max(.25, min(3., factor)))
        self.zoom_button.setText(f'{self.viewer.zoomFactor()*100:.0f}%')

    def zoom(self, delta):
        self.fit_mode = None
        self.set_zoom(round(self.viewer.zoomFactor()+delta, 2) if delta else 1.)

    def fit(self, mode):
        self.fit_mode = mode; self.apply_fit()

    def apply_fit(self):
        if not self.fit_mode or self.message is None: return
        generation = self.render_generation
        mode = self.fit_mode
        self.set_zoom(1.)
        def measure():
            if generation != self.render_generation or mode != self.fit_mode: return
            def measured(size):
                if generation != self.render_generation or mode != self.fit_mode or not size: return
                w,h = size
                factor = min(1., max(1,self.viewer.width()-18)/max(1,w))
                if mode == 'page': factor = min(factor, max(1,self.viewer.height()-18)/max(1,h))
                self.set_zoom(factor)
                self.viewer.page().runJavaScript('window.scrollTo(0,0)', 1)
            size = self.viewer.page().contentsSize()
            measured([size.width(), size.height()])
        QTimer.singleShot(100, measure)

    def toggle_columns(self, enabled):
        self.auto_columns = enabled
        self.resize_columns()

    def resize_columns(self):
        if not self.auto_columns: return
        width = self.table.viewport().width()
        if width <= 0: return
        weights = (.22,.34,.22,.14,.08)
        sizes = [max(35,int(width*w)) for w in weights]
        sizes[1] = max(35, sizes[1] + width - sum(sizes))
        for i, size in enumerate(sizes): self.table.setColumnWidth(i,size)

    def eventFilter(self, obj, event):
        from PySide6.QtCore import QEvent
        if event.type() == QEvent.Resize:
            if hasattr(self,'table') and obj == self.table.viewport(): QTimer.singleShot(0,self.resize_columns)
            if hasattr(self,'viewer') and obj == self.viewer and self.fit_mode and hasattr(self,'fit_timer'): self.fit_timer.start(150)
        return super().eventFilter(obj,event)

    def update_sort_indicator(self):
        col, desc = self.sort_specs[0]
        self.table.horizontalHeader().setSortIndicator(col, Qt.DescendingOrder if desc else Qt.AscendingOrder)
        self.table.horizontalHeader().setSortIndicatorShown(True)

    def header_sort(self, col):
        old, desc = self.sort_specs[0]
        self.sort_specs = [(col, not desc if old == col else col == 2)]
        self.update_sort_indicator(); self.refresh_list(); self.save_state()

    def sort_dialog(self):
        dialog = QDialog(self); dialog.setWindowTitle('Sort messages')
        layout = QFormLayout(dialog); fields = ['From','Subject','Date','To','Attachment']
        widgets = []
        for i in range(2):
            field = QComboBox(); field.addItems(fields if i == 0 else ['None']+fields)
            direction = QComboBox(); direction.addItems(['Ascending','Descending'])
            if i < len(self.sort_specs):
                col, desc = self.sort_specs[i]; field.setCurrentIndex(col+i); direction.setCurrentIndex(int(desc))
            layout.addRow('Primary' if i == 0 else 'Secondary', field); layout.addRow('Direction', direction)
            widgets.append((field,direction))
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(dialog.accept); buttons.rejected.connect(dialog.reject); layout.addRow(buttons)
        if dialog.exec():
            self.sort_specs = [(widgets[0][0].currentIndex(), bool(widgets[0][1].currentIndex()))]
            col = widgets[1][0].currentIndex()-1
            if col >= 0 and col != self.sort_specs[0][0]: self.sort_specs.append((col,bool(widgets[1][1].currentIndex())))
            self.update_sort_indicator(); self.refresh_list(); self.save_state()

    def export_pdf(self, path):
        self.render_pdf_job(path)

    def render_pdf_job(self, path=None, printer=None):
        page = self.new_page(self)
        self.print_jobs.append((page, printer))
        def finish(data):
            try:
                if not data: raise ValueError('Chromium returned no PDF data')
                Path(path).write_bytes(bytes(data)); self.log(f'Exported: {path}')
            except Exception as exc: QMessageBox.critical(self, 'PDF export failed', str(exc))
            finally:
                self.print_jobs.remove((page, printer)); page.deleteLater()
        def loaded(ok):
            if ok: page.printToPdf(finish)
            else: finish(QByteArray())
        page.loadFinished.connect(loaded)
        page.setUrl(self.handler.put(f'p{id(page)}', render_html(self.message, self.mode.currentText(), True, extra=self.current_extra)))

    def print_message(self):
        if self.message is None: return
        printer = QPrinter(QPrinter.HighResolution)
        if QPrintDialog(printer, self).exec() != QPrintDialog.Accepted: return
        view = QWebEngineView(self); view.setPage(self.new_page(view))
        self.print_jobs.append((view, printer))
        def done(ok):
            self.print_jobs.remove((view, printer)); view.deleteLater()
            if not ok: QMessageBox.warning(self, 'Print', 'Printing failed.')
        view.printFinished.connect(done)
        view.loadFinished.connect(lambda ok: getattr(view, "print_", getattr(view, "print", None))(printer) if ok else done(False))
        view.setUrl(self.handler.put(f'p{id(view)}', render_html(self.message, self.mode.currentText(), True, extra=self.current_extra)))

    def export_cleaned(self):
        choice = self.selected_archive()
        if not choice: return
        self.export_archive(choice[0])

    def export_archive(self, path):
        if self.busy() or path not in self.archives: return
        archive = self.archives[path]
        excluded = self.trash.get(archive['id'], set())
        n = sum(str(r[0]) in excluded for r in archive['rows'])
        if QMessageBox.question(self, 'Export MBOX (Exclude Trash)', f'Total: {len(archive["rows"]):,}\nExcluded: {n:,}\nExported: {len(archive["rows"])-n:,}\n\nOriginal archive remains unchanged. Continue?') != QMessageBox.Yes: return
        destination, _ = QFileDialog.getSaveFileName(self, 'Save cleaned MBOX (original unchanged)', Path(path).stem+'_cleaned.mbox', 'MBOX (*.mbox)')
        if not destination: return
        if Path(destination).exists() or managed(destination):
            QMessageBox.warning(self, 'Original protected', 'Choose a new filename outside managed storage. Existing archives cannot be overwritten.'); return
        temp = destination+'.partial'
        try:
            if Path(temp).exists(): raise FileExistsError(f'Temporary output already exists: {temp}')
            out = mailbox.mbox(temp, create=True)
            excluded = self.trash.get(archive['id'], set())
            kept = 0
            try:
                for key, *_ in archive['rows']:
                    if str(key) in excluded: continue
                    msg = archive['box'].get_message(key)
                    if msg is not None: out.add(msg); kept += 1
                out.flush()
            finally: out.close()
            os.replace(temp, destination)
            self.log(f'Exported {kept:,} emails to {destination}.')
            QMessageBox.information(self, 'Archive exported', f'Saved {kept:,} messages to:\n{destination}\n\nOriginal archive remains unchanged.')
        except Exception as exc:
            QMessageBox.critical(self, 'Export failed', str(exc))

    def closeEvent(self, event):
        if self.print_jobs:
            QMessageBox.information(self, "Export", "Wait for printing or PDF export to finish."); event.ignore(); return
        if self.worker is not None and self.worker.isRunning():
            QMessageBox.information(self, 'Indexing', 'Please wait for indexing to finish before closing.'); event.ignore(); return
        if self.import_thread is not None and self.import_thread.isRunning():
            QMessageBox.information(self, 'Importing', 'Please wait for the import to finish before closing.'); event.ignore(); return
        try:
            self.save_state()
        except Exception as exc:
            self.log(f'Settings not saved: {exc}')
        for name in list(self.floating): self.dock(name)
        for archive in self.archives.values(): archive['box'].close()
        event.accept()


if __name__ == '__main__':
    app = QApplication(sys.argv)
    try:
        migrate_settings()
    except Exception as exc:
        QMessageBox.critical(None, 'Settings migration failed', f'Existing settings were not changed.\n\n{exc}')
        sys.exit(1)
    window = Viewer(); window.show()
    sys.exit(app.exec())
