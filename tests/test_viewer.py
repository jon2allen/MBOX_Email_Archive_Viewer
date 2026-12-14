"""Window-level behaviour: table model, search, Trash, attachments, import."""
import os
import subprocess
import unittest
from pathlib import Path

import support
import mbox_viewer as M
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QFileDialog, QInputDialog


class ViewerTest(unittest.TestCase):
    def setUp(self):
        self.data = support.TempData()
        self.root = self.data.__enter__()
        self.addCleanup(self.data.__exit__, None, None, None)
        self.dialogs = support.RecordedDialogs()
        self.dialogs.__enter__()
        self.addCleanup(self.dialogs.__exit__, None, None, None)
        self.window = M.Viewer()
        self.window.show()
        support.pump(300)
        self.addCleanup(self.shutdown)

    def shutdown(self):
        window = self.window
        support.wait_for(lambda: not self.busy(window), 30)
        window.close()
        support.pump(150)

    @staticmethod
    def busy(window):
        threads = (window.worker, window.import_thread, window.index_thread)
        return any(t is not None and t.isRunning() for t in threads)

    def open(self, *paths):
        support.open_archives(self.window, *paths)
        self.window.tree.setCurrentItem(self.window.tree.topLevelItem(0))
        support.pump(250)
        return list(self.window.archives)[0]

    def select(self, row=0):
        self.window.table.selectRow(row)
        support.wait_for(lambda: self.window.message is not None, 10)

    # --- listing and selection ------------------------------------------------

    def test_lists_messages_and_previews_selection(self):
        self.open(support.simple_mbox(self.root / 'a.mbox', 3))
        self.assertEqual(self.window.model.rowCount(), 3)
        self.assertEqual(self.window.model.columnCount(), 5)
        self.assertEqual(self.window.model.headerData(0, Qt.Horizontal), 'From')
        self.select(0)
        # default sort is Date descending, so the newest message is selected
        self.assertIn('note 2', self.window.heading.text())
        self.assertTrue(self.window.trash_action.isEnabled())
        self.assertFalse(self.window.restore_action.isEnabled())

    def test_header_click_sorts(self):
        self.open(support.simple_mbox(self.root / 'sort.mbox', 3))
        self.window.header_sort(1)
        support.pump(200)
        self.assertEqual(self.window.sort_specs, [(1, False)])
        self.assertEqual(self.window.model.data(self.window.model.index(0, 1)), 'note 0')

    def test_search_is_debounced_then_filters(self):
        self.open(support.simple_mbox(self.root / 'search.mbox', 3))
        self.window.search.setText('note 1')
        self.assertEqual(self.window.model.rowCount(), 3, 'should not filter before the debounce fires')
        self.assertTrue(support.wait_for(lambda: self.window.model.rowCount() == 1, 10))
        self.window.search.setText('')
        self.assertTrue(support.wait_for(lambda: self.window.model.rowCount() == 3, 10))

    # --- body search ----------------------------------------------------------

    def test_body_search_finds_words_that_headers_do_not_contain(self):
        self.open(support.simple_mbox(self.root / 'bodies.mbox', 3, body_word=True))
        self.window.search.setText('quasar')
        support.pump(500)
        self.assertEqual(self.window.model.rowCount(), 0)
        self.window.body_toggle.setChecked(True)
        self.assertTrue(support.wait_for(lambda: bool(self.window.index_ready), 40))
        self.window.search.setText('quasar')
        self.assertTrue(support.wait_for(lambda: self.window.model.rowCount() == 1, 10))

    def test_punctuation_only_query_degrades_to_header_matching(self):
        self.open(support.simple_mbox(self.root / 'punct.mbox', 3, body_word=True))
        self.window.body_toggle.setChecked(True)
        self.assertTrue(support.wait_for(lambda: bool(self.window.index_ready), 40))
        self.window.search.setText('+ - " *')
        support.pump(500)
        self.assertEqual(self.window.model.rowCount(), 0)

    def test_date_terms_filter_by_day_month_year_and_range(self):
        self.open(support.dated_mbox(self.root / 'dated.mbox'))
        self.assertEqual(self.window.model.rowCount(), 5)
        for query, expected in [('2024-01-01', 2), ('2024-01', 2), ('2024', 3), ('2023', 1),
                                ('2024-01-01..2024-02-01', 2), ('2024-03', 0)]:
            self.window.search.setText(query)
            self.assertTrue(support.wait_for(lambda n=expected: self.window.model.rowCount() == n, 10),
                            f'{query!r} left {self.window.model.rowCount()} rows, expected {expected}')

    def test_date_terms_combine_with_free_text(self):
        self.open(support.dated_mbox(self.root / 'dated2.mbox'))
        self.window.search.setText('message 2 2024-01')
        self.assertTrue(support.wait_for(lambda: self.window.model.rowCount() == 1, 10))
        self.window.search.setText('message 2 2024-02')
        self.assertTrue(support.wait_for(lambda: self.window.model.rowCount() == 0, 10))

    # --- Trash ----------------------------------------------------------------

    def test_trash_and_restore_round_trip(self):
        self.open(support.simple_mbox(self.root / 'trash.mbox', 3))
        root = self.window.tree.topLevelItem(0)
        self.select(0)
        self.window.change_trash(False)
        self.assertTrue(support.wait_for(lambda: self.window.model.rowCount() == 2, 10))
        self.window.tree.setCurrentItem(root.child(1))
        support.pump(250)
        self.assertEqual(self.window.model.rowCount(), 1)
        self.select(0)
        self.window.change_trash(True)
        self.window.tree.setCurrentItem(root.child(0))
        support.pump(250)
        self.assertEqual(self.window.model.rowCount(), 3)

    # --- damaged input --------------------------------------------------------

    def test_empty_archive_warns(self):
        self.open(support.garbage_mbox(self.root / 'garbage.mbox'))
        self.assertIn('No messages found', self.dialogs.titles())

    def test_fragments_are_hidden_and_folded_into_the_parent(self):
        self.open(support.phantom_mbox(self.root / 'phantom.mbox'))
        path = list(self.window.archives)[0]
        self.assertEqual(len(self.window.archives[path]['rows']), 2)
        self.assertEqual(len(self.window.archives[path]['fragments']), 1)
        self.assertEqual(self.window.model.rowCount(), 1)
        self.select(0)
        self.assertIn('From the desk of someone', self.window.message_text())

    # --- rendering ------------------------------------------------------------

    def test_large_html_body_renders_past_the_sethtml_limit(self):
        self.open(support.big_html_mbox(self.root / 'big.mbox', 2_500_000))
        loaded = []
        self.window.viewer.loadFinished.connect(lambda ok: loaded.append(ok))
        self.select(0)
        self.assertTrue(support.wait_for(lambda: loaded, 40))
        self.assertTrue(loaded[-1], 'document failed to load')
        captured = {}
        self.window.viewer.page().toHtml(lambda markup: captured.setdefault('html', markup))

        def done():
            return 'html' in captured

        self.assertTrue(support.wait_for(done, 40))
        self.assertGreater(len(captured['html']), 2_000_000)

    # --- attachments ----------------------------------------------------------

    def test_open_attachment_extracts_the_forwarded_mail(self):
        self.open(support.forwarded_mbox(self.root / 'fwd.mbox'))
        self.select(0)
        self.assertEqual(self.window.attach_combo.count(), 1)
        part = self.window.attachments[0]
        with support.patched(M, 'QDesktopServices', support.FakeDesktop):
            self.window.open_attachment()
        self.assertTrue(support.FakeDesktop.opened, 'nothing was handed to the desktop')
        extracted = Path(support.FakeDesktop.opened[-1])
        self.assertEqual(extracted.suffix, '.eml')
        self.assertEqual(extracted.read_bytes(), M.attachment_bytes(part))
        if os.access('/usr/bin/xattr', os.X_OK):
            result = subprocess.run(['/usr/bin/xattr', '-p', 'com.apple.quarantine', str(extracted)],
                                    capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, 'quarantine attribute missing')
            self.assertIn('0081;', result.stdout)

    def test_save_attachment_writes_payload_for_nested_message(self):
        self.open(support.forwarded_mbox(self.root / 'save.mbox'))
        self.select(0)
        target = self.root / 'saved.eml'
        with support.patched(QFileDialog, 'getSaveFileName', staticmethod(lambda *a, **k: (str(target), ''))):
            self.window.save_attachment()
        self.assertGreater(target.stat().st_size, 40, 'nested message saved as an empty file')
        self.assertIn(b'From: Inner', target.read_bytes())

    def test_attachment_actions_tolerate_an_empty_combo(self):
        self.open(support.forwarded_mbox(self.root / 'guard.mbox'))
        self.select(0)
        self.window.attach_combo.clear()
        calls = []
        with support.patched(QFileDialog, 'getSaveFileName',
                             staticmethod(lambda *a, **k: (calls.append(1), ('', ''))[1])):
            with support.patched(M, 'QDesktopServices', support.FakeDesktop):
                self.window.open_attachment()
                self.window.save_attachment()
        self.assertEqual(calls, [], 'a dialog was opened for an empty selection')
        self.assertNotIn('critical', [entry[0] for entry in self.dialogs.seen])

    # --- import ---------------------------------------------------------------

    def test_import_dedupes_into_a_managed_archive(self):
        source = support.simple_mbox(self.root / 'source.mbox', 2)
        import_dialogs = support.RecordedDialogs(question_answer=None)
        with import_dialogs:
            with support.patched(QFileDialog, 'getOpenFileNames', staticmethod(lambda *a, **k: ([str(source)], ''))), \
                 support.patched(QInputDialog, 'getItem', staticmethod(lambda *a, **k: ('Create new archive', True))), \
                 support.patched(QInputDialog, 'getText', staticmethod(lambda *a, **k: ('Imported', True))):
                self.window.import_into()
                managed = M.MANAGED / 'Imported.mbox'
                self.assertTrue(support.wait_for(lambda: managed.exists() and self.window.import_thread is not None
                                                 and not self.window.import_thread.isRunning(), 60),
                                'import never finished')
                self.assertEqual(support.count_messages(managed), 2)

                before = managed.read_bytes()
                import_dialogs.seen.clear()
                with support.patched(QInputDialog, 'getItem', staticmethod(lambda *a, **k: ('Imported.mbox', True))):
                    self.window.import_into()
                    self.assertTrue(support.wait_for(
                        lambda: 'Nothing imported' in import_dialogs.titles(), 60), 'duplicates were not reported')
                self.assertEqual(managed.read_bytes(), before, 'archive changed despite nothing being imported')


if __name__ == '__main__':
    unittest.main()
