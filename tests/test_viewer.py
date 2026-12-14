"""Window-level behaviour: table model, search, Trash, attachments, registration."""
import os
import subprocess
import unittest
from pathlib import Path

import support
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QFileDialog, QInputDialog

import mbox_viewer as M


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
        threads = (window.worker, window.index_thread)
        return any(t is not None and t.isRunning() for t in threads)

    def open(self, *paths):
        support.open_archives(self.window, *paths)
        self.window.tree.setCurrentItem(self.window.tree.topLevelItem(0))
        support.pump(250)
        return next(iter(self.window.archives))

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
        path = next(iter(self.window.archives))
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
                                    capture_output=True, text=True, check=False)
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
                             staticmethod(lambda *a, **k: (calls.append(1), ('', ''))[1])), \
             support.patched(M, 'QDesktopServices', support.FakeDesktop):
            self.window.open_attachment()
            self.window.save_attachment()
        self.assertEqual(calls, [], 'a dialog was opened for an empty selection')
        self.assertNotIn('critical', [entry[0] for entry in self.dialogs.seen])

    # --- registration ---------------------------------------------------------

    def register(self, source):
        self.window.register_paths([str(source)])
        manifest = M.manifest_file(Path(source).resolve())
        self.assertTrue(support.wait_for(manifest.exists, 60), 'no registration was written')
        return manifest

    def test_register_records_metadata_beside_the_archive(self):
        source = support.simple_mbox(self.root / 'kept.mbox', 3)
        before = source.read_bytes()
        manifest = self.register(source)
        data = M.read_manifest(manifest)
        self.assertEqual(manifest.name, 'kept.mbox.json')
        self.assertEqual(data['archive'], 'kept.mbox')
        self.assertEqual(data['registered_path'], str(source.resolve()))
        self.assertEqual(data['message_count'], 3)
        self.assertEqual(data['first_date'], '2024-01-01')
        self.assertEqual(data['last_date'], '2024-01-01')
        self.assertEqual(data['size'], source.stat().st_size)
        self.assertEqual(source.read_bytes(), before, 'the archive itself was rewritten')
        self.assertFalse((M.DATA_DIR / 'Managed Archives').exists(), 'a copy was made in the application folder')
        self.assertIn(str(manifest), self.window.registered_manifests)
        self.assertEqual(self.window.archives[str(source.resolve())]['id'], data['id'])

    def test_registered_archive_is_labelled_in_the_tree(self):
        source = support.simple_mbox(self.root / 'labelled.mbox', 1)
        self.register(source)
        item = self.window.tree.topLevelItem(0)
        self.assertEqual(item.text(0), 'labelled.mbox [Library]')

    def test_registration_survives_reopening_the_window(self):
        source = support.simple_mbox(self.root / 'reopen.mbox', 2)
        self.register(source)
        second = M.Viewer()
        second.show()
        self.addCleanup(second.close)
        try:
            self.assertTrue(support.wait_for(lambda: str(source.resolve()) in second.archives, 60),
                            'the registered archive did not reopen from its manifest')
            self.assertEqual(len(second.archives[str(source.resolve())]['rows']), 2)
        finally:
            support.wait_for(lambda: not self.busy(second), 30)

    def test_trash_records_are_written_into_the_registration(self):
        source = support.simple_mbox(self.root / 'trashed.mbox', 3)
        manifest = self.register(source)
        path = str(source.resolve())
        self.select(0)
        self.window.change_trash(False)
        data = M.read_manifest(manifest)
        self.assertEqual(len(data['trash']), 1, 'the Trash record did not reach the manifest')
        self.assertTrue(data['trash'][0].startswith('id:'))
        self.assertEqual(self.window.trash[self.window.archives[path]['id']], set(data['trash']))
        self.assertEqual(self.window.model.rowCount(), 2)

    def test_verify_reports_unchanged_then_changed_archives(self):
        source = support.simple_mbox(self.root / 'verify.mbox', 2)
        self.register(source)
        self.dialogs.seen.clear()
        self.window.verify_registrations()
        self.assertIn('unchanged', ' '.join(text for _, _, text in self.dialogs.seen))
        source.write_bytes(source.read_bytes() + b"From a@x Mon Jan  1 00:00:02 2024\nFrom: C\n\nlate\n")
        self.dialogs.seen.clear()
        self.window.verify_registrations()
        self.assertIn('changed on disk', ' '.join(text for _, _, text in self.dialogs.seen))

    def test_verify_flags_a_registration_whose_archive_is_gone(self):
        source = support.simple_mbox(self.root / 'gone.mbox', 1)
        self.register(source)
        source.unlink()
        self.dialogs.seen.clear()
        self.window.verify_registrations()
        self.assertIn('missing', ' '.join(text for _, _, text in self.dialogs.seen))

    def test_forget_removes_the_registration_only(self):
        source = support.simple_mbox(self.root / 'forget.mbox', 1)
        manifest = self.register(source)
        label = f'{source.name}  -  {self.window.registered_manifests[0]}'
        with support.patched(QInputDialog, 'getItem', staticmethod(lambda *a, **k: (label, True))):
            self.window.forget_registration()
        self.assertFalse(manifest.exists())
        self.assertTrue(source.exists(), 'forgetting deleted the archive')
        self.assertNotIn(str(source.resolve()), self.window.registrations)
        self.assertEqual(self.window.registered_manifests, [])

    def test_registering_an_already_registered_archive_is_ignored(self):
        source = support.simple_mbox(self.root / 'twice.mbox', 1)
        manifest = self.register(source)
        before = manifest.read_bytes()
        self.window.register_paths([str(source)])
        support.pump(300)
        self.assertEqual(manifest.read_bytes(), before, 're-registering rewrote the manifest')
        self.assertEqual(len(self.window.registered_manifests), 1)

    # --- teardown -------------------------------------------------------------

    def test_closing_releases_the_page_before_the_profile(self):
        self.open(support.simple_mbox(self.root / 'teardown.mbox', 1))
        self.select(0)
        self.window.close()
        support.pump(250)
        self.assertTrue(self.window.released, 'closeEvent did not release the WebEngine page')
        with self.assertRaises(RuntimeError):
            self.window.profile.httpUserAgent()


if __name__ == '__main__':
    unittest.main()
