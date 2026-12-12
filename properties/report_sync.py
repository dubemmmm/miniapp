"""Airtable "Reports" table -> Report rows on the public Reports page.

Kept apart from the property sync on purpose: it runs after it, outside its
transaction, and a problem here (table missing, a bad attachment) is logged and
skipped rather than failing the property sync.

The table is small, so every run reads all of it; no "Last Modified" watermark
is needed. A file is only downloaded again when its Airtable attachment changed.
"""
import io
import logging

import requests
from django.core.files.base import ContentFile

from .models import Report

log = logging.getLogger(__name__)

UNORDERED = 1000          # Display Order left blank: after the numbered ones
MAX_FILE_BYTES = 60 * 1024 * 1024
COVER_WIDTH = 1400


def _fields(rec):
    return {str(name).strip(): value for name, value in (rec.get('fields') or {}).items()}


def _attachment(value):
    return value[0] if isinstance(value, list) and value and isinstance(value[0], dict) else None


def _download(att):
    response = requests.get(att['url'], timeout=120)
    response.raise_for_status()
    if len(response.content) > MAX_FILE_BYTES:
        raise ValueError(f"attachment is over {MAX_FILE_BYTES // (1024 * 1024)} MB")
    return response.content


def _extension(att, default):
    name = att.get('filename') or ''
    return name.rsplit('.', 1)[-1].lower() if '.' in name else default


def cover_from_pdf(pdf_bytes):
    """JPEG bytes of the PDF's first page, or None when it can't be rendered
    (library missing, damaged file). The card falls back to its plain tile."""
    try:
        import pypdfium2
        pdf = pypdfium2.PdfDocument(pdf_bytes)
        try:
            page = pdf[0]
            image = page.render(scale=COVER_WIDTH / page.get_width()).to_pil().convert('RGB')
        finally:
            pdf.close()
        out = io.BytesIO()
        image.save(out, format='JPEG', quality=80)
        return out.getvalue()
    except Exception as exc:
        log.warning("Could not make a report cover from the PDF: %s", exc)
        return None


def _replace(field, name, content):
    """Save new content on a file field and remove the file it replaces."""
    old = field.name
    storage = field.storage
    field.save(name, ContentFile(content), save=False)
    return (storage, old) if old else None


def shape(records):
    """Airtable records -> dicts. Rows without a title or a file are left out
    (Airtable keeps blank rows around)."""
    rows = []
    for rec in records:
        f = _fields(rec)
        title = ' '.join(str(f.get('Title') or '').split())
        file_att = _attachment(f.get('File'))
        if not rec.get('id') or not title or not file_att:
            continue
        order = f.get('Display Order')
        rows.append({
            'airtable_id': rec['id'],
            'title': title[:200],
            'summary': str(f.get('Summary') or '').strip(),
            'published_at': f.get('Published Date') or None,
            'is_published': bool(f.get('Published')),
            'display_order': int(order) if isinstance(order, (int, float)) and order >= 0 else UNORDERED,
            'file': file_att,
            'cover': _attachment(f.get('Cover')),
        })
    return rows


def sync_reports(records, *, prune=False, no_files=False, write=print):
    """Upsert reports from Airtable records. With prune=True, reports that came
    from Airtable and are no longer there are deleted; reports added by hand in
    the admin (no Airtable id) are never touched. Returns counts."""
    from datetime import date

    rows = shape(records)
    counts = {'created': 0, 'updated': 0, 'unchanged': 0, 'failed': 0, 'deleted': 0}

    for row in rows:
        try:
            report = Report.objects.filter(airtable_id=row['airtable_id']).first()
            if report is None:
                # Adopt a report added by hand under the same title, rather than doubling it.
                report = Report.objects.filter(airtable_id__isnull=True, title__iexact=row['title']).first()
            created = report is None
            if created:
                if no_files:
                    continue
                report = Report()

            before = (report.airtable_id, report.title, report.summary, report.published_at,
                      report.is_published, report.display_order, report.file_key, report.cover_key)
            report.airtable_id = row['airtable_id']
            report.title = row['title']
            report.summary = row['summary']
            report.is_published = row['is_published']
            report.display_order = row['display_order']
            if row['published_at']:
                report.published_at = date.fromisoformat(row['published_at'])

            stale = []
            if not no_files:
                file_key = row['file'].get('id') or row['file'].get('url')
                cover_att = row['cover']
                cover_key = (cover_att.get('id') or cover_att.get('url')) if cover_att else f"pdf:{file_key}"
                pdf_bytes = None
                if created or report.file_key != file_key or not report.file:
                    pdf_bytes = _download(row['file'])
                    stale.append(_replace(report.file, f"report.{_extension(row['file'], 'pdf')}", pdf_bytes))
                    report.file_key = file_key
                if report.cover_key != cover_key:
                    if cover_att:
                        cover_bytes, ext = _download(cover_att), _extension(cover_att, 'jpg')
                    else:
                        cover_bytes, ext = cover_from_pdf(pdf_bytes or _download(row['file'])), 'jpg'
                    if cover_bytes:
                        stale.append(_replace(report.cover, f"cover.{ext}", cover_bytes))
                    # Recorded even when no cover could be made, so a PDF that
                    # won't render isn't downloaded again every hour.
                    report.cover_key = cover_key

            after = (report.airtable_id, report.title, report.summary, report.published_at,
                     report.is_published, report.display_order, report.file_key, report.cover_key)
            if created or before != after:
                report.save()
                for item in stale:
                    if item:
                        try:
                            item[0].delete(item[1])
                        except Exception as exc:   # a leftover file is harmless
                            log.warning("Could not remove replaced report file %s: %s", item[1], exc)
                counts['created' if created else 'updated'] += 1
                write(f"  {'added' if created else 'updated'} report: {report.title}")
            else:
                counts['unchanged'] += 1
        except Exception as exc:
            counts['failed'] += 1
            log.exception("Report sync failed for Airtable row %s", row['airtable_id'])
            write(f"  could not sync report '{row['title']}': {exc}")

    if prune and not counts['failed']:
        present = {row['airtable_id'] for row in rows}
        for report in Report.objects.filter(airtable_id__isnull=False).exclude(airtable_id__in=present):
            write(f"  removed report no longer in Airtable: {report.title}")
            report.delete()
            counts['deleted'] += 1
    return counts
