import io
import shutil
import tempfile
from unittest import mock

from django.test import TestCase, override_settings
from PIL import Image

from properties import report_sync
from properties.models import Report


def _pdf():
    out = io.BytesIO()
    Image.new('RGB', (400, 300), 'navy').save(out, format='PDF')
    return out.getvalue()


def _jpg():
    out = io.BytesIO()
    Image.new('RGB', (40, 30), 'red').save(out, format='JPEG')
    return out.getvalue()


def _record(rid='rec1', **fields):
    base = {'Title': 'Banana Island Homes', 'File': [{'id': 'attF1', 'url': 'https://x/f1', 'filename': 'b.pdf'}],
            'Published': True}
    base.update(fields)
    return {'id': rid, 'fields': {k: v for k, v in base.items() if v is not None}}


class ReportSyncTests(TestCase):
    def setUp(self):
        self.media = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.media, ignore_errors=True)
        override = override_settings(MEDIA_ROOT=self.media)
        override.enable()
        self.addCleanup(override.disable)
        self.downloads = []
        self.pdf, self.jpg = _pdf(), _jpg()

        def fake(att):
            self.downloads.append(att['url'])
            return self.jpg if 'cover' in att['url'] else self.pdf
        patcher = mock.patch.object(report_sync, '_download', side_effect=fake)
        patcher.start()
        self.addCleanup(patcher.stop)

    def sync(self, records, **kwargs):
        return report_sync.sync_reports(records, write=lambda line: None, **kwargs)

    def test_new_row_becomes_a_report_with_a_cover_made_from_the_pdf(self):
        counts = self.sync([_record(Summary=' Eleven homes. ', **{'Published Date': '2026-12-11', 'Display Order': 2})])
        report = Report.objects.get()
        self.assertEqual(counts['created'], 1)
        self.assertEqual((report.title, report.summary, report.display_order), ('Banana Island Homes', 'Eleven homes.', 2))
        self.assertEqual(str(report.published_at), '2026-12-11')
        self.assertTrue(report.is_published)
        self.assertEqual(report.file.read(), self.pdf)
        self.assertEqual(Image.open(report.cover).format, 'JPEG')
        self.assertEqual(self.downloads, ['https://x/f1'])        # the cover came from the PDF, not a second download

    def test_second_run_downloads_nothing_and_text_edits_still_apply(self):
        self.sync([_record()])
        self.downloads.clear()
        self.assertEqual(self.sync([_record()])['unchanged'], 1)
        counts = self.sync([_record(Title='Banana Island Homes 2027', Published=None)])
        report = Report.objects.get()
        self.assertEqual(counts['updated'], 1)
        self.assertEqual(self.downloads, [])
        self.assertEqual(report.title, 'Banana Island Homes 2027')
        self.assertFalse(report.is_published)                      # unticked in Airtable hides it
        self.assertEqual(report.slug, 'banana-island-homes')       # the download address stays put

    def test_replaced_file_and_uploaded_cover_are_fetched(self):
        self.sync([_record()])
        first_file = Report.objects.get().file.name
        self.downloads.clear()
        self.sync([_record(File=[{'id': 'attF2', 'url': 'https://x/f2', 'filename': 'c.pdf'}],
                           Cover=[{'id': 'attC1', 'url': 'https://x/cover1', 'filename': 'c.png'}])])
        report = Report.objects.get()
        self.assertEqual(self.downloads, ['https://x/f2', 'https://x/cover1'])
        self.assertNotEqual(report.file.name, first_file)
        self.assertFalse(report.file.storage.exists(first_file))  # the replaced file is cleaned up
        self.assertEqual(report.cover.read(), self.jpg)

    def test_hand_added_report_with_the_same_title_is_adopted_not_doubled(self):
        from django.core.files.base import ContentFile
        manual = Report(title='banana island homes')
        manual.file.save('x.pdf', ContentFile(b'old'), save=True)
        self.sync([_record()])
        self.assertEqual(Report.objects.count(), 1)
        self.assertEqual(Report.objects.get().airtable_id, 'rec1')
        self.assertEqual(Report.objects.get().slug, manual.slug)

    def test_blank_rows_are_ignored_and_prune_only_removes_airtable_reports(self):
        from django.core.files.base import ContentFile
        manual = Report(title='Added In Admin')
        manual.file.save('x.pdf', ContentFile(b'old'), save=True)
        self.sync([_record(), {'id': 'recBlank', 'fields': {}}, _record('rec3', Title='No File', File=None)])
        self.assertEqual(Report.objects.count(), 2)
        self.sync([], prune=False)
        self.assertEqual(Report.objects.count(), 2)                # the hourly run never deletes
        counts = self.sync([], prune=True)
        self.assertEqual(counts['deleted'], 1)
        self.assertEqual(list(Report.objects.values_list('title', flat=True)), ['Added In Admin'])

    def test_one_bad_row_does_not_stop_the_others_or_trigger_deletes(self):
        self.sync([_record('recOld', Title='Older Report')])
        report_sync._download.side_effect = lambda att: (_ for _ in ()).throw(OSError('boom')) if 'bad' in att['url'] else self.pdf
        counts = self.sync([_record('recBad', Title='Bad', File=[{'id': 'a', 'url': 'https://x/bad'}]),
                            _record('recGood', Title='Good', File=[{'id': 'b', 'url': 'https://x/good'}])], prune=True)
        self.assertEqual((counts['failed'], counts['created'], counts['deleted']), (1, 1, 0))
        self.assertEqual(Report.objects.count(), 2)
