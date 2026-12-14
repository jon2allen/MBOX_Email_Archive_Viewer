"""Parsing, rendering and identity behaviour that does not need a window."""
import mailbox
import os
import shutil
import tempfile
import unittest
from pathlib import Path

from datetime import datetime

from email import policy as email_policy
from email.parser import BytesParser

import support
import mbox_viewer as M


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix='mboxviewer-parse-'))
        self.addCleanup(shutil.rmtree, self.dir, True)

    def msg(self, builder, name='archive.mbox'):
        """Parse a single-message fixture without keeping a mailbox open."""
        path = builder(self.dir / name)
        return BytesParser(policy=email_policy.default).parsebytes(path.read_bytes())


class BodyParts(Base):
    def test_forwarded_message_becomes_attachment(self):
        msg = self.msg(support.forwarded_mbox)
        plain, rich, attachments = M.body_parts(msg)
        self.assertEqual([a.get_filename() for a in attachments], ['original.eml'])
        self.assertNotIn('INNER BODY TEXT', plain)
        self.assertIn('outer body', plain)

    def test_forwarded_attachment_extracts_as_real_mail(self):
        msg = self.msg(support.forwarded_mbox)
        _, _, attachments = M.body_parts(msg)
        raw = M.attachment_bytes(attachments[0])
        self.assertIn(b'From: Inner', raw)
        self.assertGreater(len(raw), 40)

    def test_inline_forward_keeps_body_text(self):
        msg = self.msg(support.dsn_mbox)
        plain, _, attachments = M.body_parts(msg)
        self.assertEqual(attachments, [])
        self.assertIn('ORIGINAL TEXT', plain)

    def test_attachment_bytes_handles_nested_message(self):
        msg = self.msg(support.forwarded_mbox)
        _, _, attachments = M.body_parts(msg)
        self.assertIsNone(attachments[0].get_payload(decode=True))
        self.assertTrue(M.attachment_bytes(attachments[0]))


class Render(Base):
    def test_cid_image_is_inlined_and_script_is_csp_blocked(self):
        msg = self.msg(support.cid_mbox)
        html = M.render_html(msg, 'HTML View')
        self.assertIn('data:image/png;base64,', html)
        self.assertIn("default-src 'none'", html)

    def test_plain_text_mode_escapes_markup(self):
        msg = self.msg(support.cid_mbox)
        html = M.render_html(msg, 'Plain Text')
        self.assertIn('<pre>', html)
        self.assertNotIn('<h1>', html)

    def test_extra_text_is_appended_in_every_mode(self):
        msg = self.msg(lambda path: support.simple_mbox(path, 1))
        for mode in ('Plain Text', 'HTML View', 'View Source'):
            html = M.render_html(msg, mode, extra='FOLDED TAIL')
            self.assertIn('FOLDED TAIL', html, mode)

    def test_remote_images_are_opt_in(self):
        msg = self.msg(lambda path: support.simple_mbox(path, 1))
        blocked = M.render_html(msg, 'HTML View')
        allowed = M.render_html(msg, 'HTML View', remote=True)
        self.assertIn("img-src data:;", blocked)
        self.assertIn('img-src data: https: http:', allowed)


class FoldFragments(Base):
    def test_headerless_rows_map_to_previous_message(self):
        rows = [
            (0, 'A <a@x>', 'b@x', 'real', 'Mon, 1 Jan 2024 10:00:00 +0000', False),
            (1, '', '', '', '', False),
            (2, '', '', '', '', False),
            (3, 'C <c@x>', 'b@x', 'second', 'Mon, 1 Jan 2024 11:00:00 +0000', False),
        ]
        self.assertEqual(M.fold_fragments(rows), {1: 0, 2: 0})

    def test_well_formed_archive_folds_nothing(self):
        box = mailbox.mbox(str(support.simple_mbox(self.dir / 'ok.mbox')))
        try:
            rows = [(k, M.decode(box.get_message(k).get('From')), '', M.decode(box.get_message(k).get('Subject')), '', False)
                    for k in box.iterkeys()]
        finally:
            box.close()
        self.assertEqual(M.fold_fragments(rows), {})


class ArchiveId(Base):
    def archive(self, name='id.mbox'):
        return support.simple_mbox(self.dir / name, 1)

    def test_stable_across_touch(self):
        path = self.archive()
        before = M.archive_id(path)
        os.utime(path, None)
        self.assertEqual(M.archive_id(path), before)

    def test_stable_across_copy(self):
        path = self.archive()
        copy = self.dir / 'copy.mbox'
        shutil.copy2(path, copy)
        self.assertEqual(M.archive_id(copy), M.archive_id(path))

    def test_changes_when_content_changes(self):
        path = self.archive()
        before = M.archive_id(path)
        path.write_bytes(path.read_bytes() + b"From a@x Mon Jan  1 00:00:01 2024\nFrom: B\n\nmore\n")
        self.assertNotEqual(M.archive_id(path), before)

    def test_distinguishes_archives_that_match_at_both_ends(self):
        head = b"From a@x Mon Jan  1 00:00:00 2024\nFrom: A\n\n"
        tail = b"tail" * 2000
        a = self.dir / 'a.mbox'; a.write_bytes(head + b'X' * 20000 + tail)
        b = self.dir / 'b.mbox'; b.write_bytes(head + b'X' * 10000 + b'Y' * 10000 + tail)
        self.assertEqual(a.stat().st_size, b.stat().st_size)
        self.assertNotEqual(M.archive_id(a), M.archive_id(b))


class DateQuery(unittest.TestCase):
    def test_text_and_date_terms_are_separated(self):
        text, bounds = M.parse_date_query('invoice 2024-01')
        self.assertEqual(text, 'invoice')
        self.assertEqual(bounds, [(datetime(2024, 1, 1), datetime(2024, 2, 1))])

    def test_year_month_and_day_spans(self):
        self.assertEqual(M.parse_date_query('2024')[1], [(datetime(2024, 1, 1), datetime(2025, 1, 1))])
        self.assertEqual(M.parse_date_query('2024-02')[1], [(datetime(2024, 2, 1), datetime(2024, 3, 1))])
        self.assertEqual(M.parse_date_query('2024-02-15')[1], [(datetime(2024, 2, 15), datetime(2024, 2, 16))])

    def test_december_month_rolls_over_the_year(self):
        self.assertEqual(M.parse_date_query('2024-12')[1], [(datetime(2024, 12, 1), datetime(2025, 1, 1))])

    def test_range_includes_whole_named_units_and_may_be_open_ended(self):
        # ..2024-02-01 covers all of 1 Feb, so the span ends on the 2nd
        self.assertEqual(M.parse_date_query('2024-01-01..2024-02-01')[1],
                         [(datetime(2024, 1, 1), datetime(2024, 2, 2))])
        self.assertEqual(M.parse_date_query('..2024-02-01')[1], [(None, datetime(2024, 2, 2))])
        self.assertEqual(M.parse_date_query('2024-02-01..')[1], [(datetime(2024, 2, 1), None)])
        # ..2024-02 covers the whole of February
        self.assertEqual(M.parse_date_query('2024-01..2024-02')[1],
                         [(datetime(2024, 1, 1), datetime(2024, 3, 1))])

    def test_invalid_iso_stays_free_text(self):
        self.assertEqual(M.parse_date_query('2024-13'), ('2024-13', []))

    def test_filter_uses_the_date_as_written(self):
        bounds = M.parse_date_query('2024-01-01')[1]
        # 23:30 on 1 Jan at -0500 is 2 Jan in UTC; the header says the 1st
        self.assertTrue(M.date_in_bounds('Mon, 1 Jan 2024 23:30:00 -0500', bounds))
        self.assertFalse(M.date_in_bounds('Tue, 2 Jan 2024 05:00:00 +0000', bounds))

    def test_unreadable_dates_never_match_a_date_term(self):
        bounds = M.parse_date_query('2024-01-01')[1]
        self.assertFalse(M.date_in_bounds('not a real date', bounds))
        self.assertFalse(M.date_in_bounds('', bounds))

    def test_no_date_terms_match_everything(self):
        self.assertTrue(M.date_in_bounds('not a real date', []))


class SafeFilename(unittest.TestCase):
    def test_strips_path_separators_and_leading_dots(self):
        self.assertEqual(M.safe_filename('../../etc/passwd'), '_.._etc_passwd')
        self.assertEqual(M.safe_filename('..'), 'attachment')
        self.assertEqual(M.safe_filename(''), 'attachment')


if __name__ == '__main__':
    unittest.main()
