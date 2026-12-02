"""
Provider-agnostic email sending layer.
Currently backed by SendGrid. Swap the implementation here without touching callers.
"""
import os
from pathlib import Path
from string import Template
from django.conf import settings

# Template directory relative to this file
TEMPLATE_DIR = Path(__file__).parent / 'email_templates'


def render_template(template_name: str, context: dict) -> str:
    """
    Load a .txt template from email_templates/ and substitute context vars.
    Uses Python's string.Template (${var} or $var syntax).
    """
    path = TEMPLATE_DIR / f'{template_name}.txt'
    with open(path, 'r') as f:
        content = f.read()
    # Use safe_substitute so missing keys don't raise errors
    return Template(content).safe_substitute(context)


def render_email(template_name: str, context: dict, fallback_subject: str = '') -> tuple[str, str]:
    """
    Render a template to (subject, body).

    The subject is the template's own first "Subject:" line. It is split off
    BEFORE any value is substituted, so text a visitor typed (a name, a
    message) can never supply or replace the subject, and values placed in
    the subject are flattened to one line.
    """
    path = TEMPLATE_DIR / f'{template_name}.txt'
    with open(path, 'r') as f:
        content = f.read()
    subject_template = ''
    first, _, rest = content.partition('\n')
    if first.startswith('Subject:'):
        subject_template = first[len('Subject:'):].strip()
        content = rest
    one_line = {k: ' '.join(str(v).split()) for k, v in context.items()}
    subject = Template(subject_template).safe_substitute(one_line).strip() or fallback_subject
    body = Template(content).safe_substitute(context).strip()
    return subject, body


def send_transactional_email(
    recipient_email: str,
    subject: str,
    body_text: str,
    body_html: str = None,
    from_email: str = None,
    reply_to: str = None,
    bcc: str | list[str] | None = None,
) -> tuple[bool, str | None, str | None]:
    """
    Send a transactional email via Resend.

    Sends from DEFAULT_FROM_EMAIL (a verified sender on the Resend-verified
    offplan.cwlagos.com domain) by default, with Reply-To set to
    DEFAULT_REPLY_TO_EMAIL, so replies land in a real monitored inbox even
    though the technical sender has to stay on an authenticated domain.
    Pass bcc (one address or a list) to blind-copy — the client confirmation
    BCCs the assigned agent, and lead emails add settings.EMAIL_BCC_ARCHIVE. Pass from_email/reply_to to override per call — e.g. a specific
    verified address like offplan@cwlagos.com for a particular flow.

    Returns:
        (success: bool, provider_message_id: str | None, error: str | None)

    Never raises — returns the error string instead so callers can handle it.
    """
    api_key = settings.RESEND_API_KEY
    from_email = from_email or settings.DEFAULT_FROM_EMAIL
    reply_to = reply_to or settings.DEFAULT_REPLY_TO_EMAIL

    if not api_key:
        return False, None, 'RESEND_API_KEY is not configured'

    try:
        import resend
        from resend.exceptions import ResendError

        resend.api_key = api_key

        params = {
            'from': from_email,
            'to': [recipient_email],
            'subject': subject,
            'text': body_text,
        }
        if reply_to:
            params['reply_to'] = reply_to
        # Never BCC an address that is already the recipient (e.g. the archive
        # inbox belongs to an admin who is also being notified), or twice.
        bcc_list = []
        for addr in ([bcc] if isinstance(bcc, str) else (bcc or [])):
            addr = (addr or '').strip()
            if (addr and addr.lower() != recipient_email.strip().lower()
                    and addr.lower() not in (a.lower() for a in bcc_list)):
                bcc_list.append(addr)
        if bcc_list:
            params['bcc'] = bcc_list
        if body_html:
            params['html'] = body_html

        response = resend.Emails.send(params)
        return True, response.get('id'), None

    except ResendError as exc:
        return False, None, exc.message
    except Exception as exc:
        return False, None, str(exc)
