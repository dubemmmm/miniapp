import hashlib
import ipaddress
import json
import logging

from django import forms
from django.conf import settings
from django.core.cache import cache
from django.core.paginator import Paginator
from django.http import JsonResponse, StreamingHttpResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.views.decorators.http import require_POST
from django.views.generic import TemplateView

from crm.mixins import AdminOnlyMixin
from properties.models import Property

from .models import ChatConversation, ChatMessage

logger = logging.getLogger(__name__)

MAX_MESSAGE_CHARS = 1000
MAX_TURNS = 20              # visitor messages per conversation
PER_MINUTE = 8              # visitor messages per IP
PER_DAY = 40

TOO_LONG = f"That message is a bit long for me. Could you shorten it to under {MAX_MESSAGE_CHARS} characters?"
SLOW_DOWN = "You're sending messages faster than I can answer. Please wait a minute and try again."
DAY_LIMIT = (
    "You've reached today's limit for chat messages. To carry on, use \"Speak to an adviser\" "
    "below and a member of our team will pick this up."
)
BUSY = (
    "The assistant is very busy right now. Please use \"Speak to an adviser\" below, or the "
    "enquiry form on any property page, and a member of our team will get back to you."
)
CONVERSATION_FULL = "This chat has reached its length limit. Start a new chat to keep going."


def inapp_enabled():
    return settings.CHAT_BACKEND == 'inapp' and bool(settings.OPENROUTER_API_KEY)


def _from_our_proxy(address):
    """True when the connection came from nginx on this machine or network,
    not straight from the internet."""
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    return ip.is_loopback or ip.is_private


def _client_ip(request):
    """The visitor's address, for rate limits.

    X-Forwarded-For is only believed when the connection itself came from our
    own proxy. nginx appends the connecting address, so the last entry is the
    one a visitor cannot forge (the first is whatever they chose to send).
    A request that reaches gunicorn directly is counted under its real
    connecting address, whatever headers it carries."""
    remote = request.META.get('REMOTE_ADDR') or '0.0.0.0'
    if not _from_our_proxy(remote):
        return remote
    forwarded = request.META.get('HTTP_X_FORWARDED_FOR', '')
    parts = [p.strip() for p in forwarded.split(',') if p.strip()]
    return parts[-1] if parts else remote


def _hit(key, limit, seconds):
    """Count one event against a fixed window; True when over the limit.
    The cache is in-process memory, which is right for the single gunicorn
    process this site runs (see gunicorn.conf.py)."""
    if cache.add(key, 1, seconds):
        return limit < 1
    try:
        return cache.incr(key) > limit
    except ValueError:      # expired between add and incr
        cache.add(key, 1, seconds)
        return False


def _ndjson(events):
    for event in events:
        yield json.dumps(event, ensure_ascii=False) + '\n'


def _stream(events, status=200):
    response = StreamingHttpResponse(_ndjson(events), content_type='application/x-ndjson', status=status)
    response['Cache-Control'] = 'no-cache'
    response['X-Accel-Buffering'] = 'no'    # tell nginx to pass chunks straight through
    return response


def _notice(message, kind='error', status=200):
    """A one-line reply that never reached the model."""
    return _stream([{'type': kind, 'message': message}], status=status)


# ---------------------------------------------------------------------------
# POST /api/chat/
# ---------------------------------------------------------------------------

@require_POST
def chat(request):
    if not inapp_enabled():
        from properties.views import chat_proxy
        return chat_proxy(request)

    try:
        body = json.loads(request.body or b'{}')
    except ValueError:
        body = None
    if not isinstance(body, dict):
        return JsonResponse({'error': 'Invalid request.'}, status=400)

    message = str(body.get('message') or '').strip()
    client_id = str(body.get('chatId') or '').strip()[:64]
    if not message or not client_id:
        return JsonResponse({'error': 'Message is required.'}, status=400)
    if len(message) > MAX_MESSAGE_CHARS:
        return _notice(TOO_LONG)

    ip = _client_ip(request)
    ip_hash = hashlib.sha256(ip.encode()).hexdigest()
    if _hit(f'chat:m:{ip_hash}', PER_MINUTE, 60):
        return _notice(SLOW_DOWN, status=429)
    if _hit(f'chat:d:{ip_hash}', PER_DAY, 86400):
        return _notice(DAY_LIMIT, status=429)

    day_start = timezone.now().replace(hour=0, minute=0, second=0, microsecond=0)
    sent_today = ChatMessage.objects.filter(role=ChatMessage.Role.USER, created_at__gte=day_start).count()
    if sent_today >= settings.CHAT_DAILY_MESSAGE_CAP:
        logger.warning('Chat: daily message cap of %s reached', settings.CHAT_DAILY_MESSAGE_CAP)
        return _notice(BUSY, status=429)

    user = request.user
    conversation, _ = ChatConversation.objects.get_or_create(
        client_id=client_id,
        defaults={
            'user': user if user.is_authenticated else None,
            'ip_hash': ip_hash,
            'page_url': str(body.get('page') or '')[:300],
        },
    )
    if conversation.turn_count >= MAX_TURNS:
        return _notice(CONVERSATION_FULL, kind='limit')

    # Page context travels in the visitor's message so the system prompt (and
    # everything before this message) stays byte-for-byte the same.
    content = message
    viewing = None
    try:
        property_id = int(body.get('propertyId'))
    except (TypeError, ValueError):
        property_id = None
    if property_id:
        viewing = Property.objects.filter(pk=property_id, is_active=True).first()
    if viewing:
        content = f"[Visitor is viewing property #{viewing.pk}: {viewing.name}]\n{message}"

    history = [m.payload for m in conversation.messages.all()]
    user_payload = {'role': 'user', 'content': content}
    ChatMessage.objects.create(
        conversation=conversation, role=ChatMessage.Role.USER, content=message, payload=user_payload,
    )
    conversation.turn_count += 1
    if viewing and conversation.last_property_id is None:
        conversation.last_property = viewing
    conversation.save(update_fields=['turn_count', 'last_property', 'updated_at'])

    from .llm import TurnRunner
    runner = TurnRunner(history + [user_payload], user)
    return _stream(_run_and_store(runner, conversation))


def _run_and_store(runner, conversation):
    """Relay the runner's events, then store what it produced. The finally
    block also runs when the visitor closes the page mid-answer."""
    try:
        yield from runner.events()
    finally:
        try:
            ChatMessage.objects.bulk_create([
                ChatMessage(
                    conversation=conversation,
                    role=payload['role'],
                    content=payload.get('content') or '',
                    payload=payload,
                )
                for payload in runner.new_messages
            ])
            conversation.input_tokens += runner.input_tokens
            conversation.output_tokens += runner.output_tokens
            if runner.property_id:
                conversation.last_property_id = runner.property_id
            conversation.save(update_fields=['input_tokens', 'output_tokens', 'last_property', 'updated_at'])
        except Exception:
            logger.exception('Chat: could not store the reply for conversation %s', conversation.pk)


# ---------------------------------------------------------------------------
# POST /api/chat/lead/  ("Speak to an adviser")
# ---------------------------------------------------------------------------

class ChatLeadForm(forms.Form):
    first_name = forms.CharField(max_length=100)
    last_name = forms.CharField(max_length=100)
    email = forms.EmailField()
    phone = forms.CharField(max_length=30, required=False)
    consent = forms.BooleanField()

    def _one_line(self, field):
        # These values go into emails; a name or number is never several lines.
        return ' '.join((self.cleaned_data.get(field) or '').split())

    def clean_first_name(self):
        value = self._one_line('first_name')
        if not value:
            raise forms.ValidationError('This field is required.')
        return value

    def clean_last_name(self):
        value = self._one_line('last_name')
        if not value:
            raise forms.ValidationError('This field is required.')
        return value

    def clean_phone(self):
        return self._one_line('phone')


@require_POST
def chat_lead(request):
    """Turn a conversation into a CRM lead. Same pipeline as the other public
    forms: honeypot, session rate limit, assignment, visitor and agent emails."""
    from crm.activity import log_activity
    from crm.models import ClientActivity, LeadSource, SLAConfig
    from crm.services import create_and_assign_lead

    try:
        body = json.loads(request.body or b'{}')
    except ValueError:
        body = None
    if not isinstance(body, dict):
        return JsonResponse({'error': 'Invalid request.'}, status=400)

    if body.get('website'):     # honeypot: report success so bots learn nothing
        return JsonResponse({'success': True})

    now_ts = timezone.now().timestamp()
    if now_ts - request.session.get('enquiry_rate_window', now_ts) > 600:
        request.session['enquiry_rate'] = 0
        request.session['enquiry_rate_window'] = now_ts
    if request.session.get('enquiry_rate', 0) >= 3:
        return JsonResponse(
            {'error': 'Too many submissions. Please wait a few minutes and try again.'}, status=429,
        )

    form = ChatLeadForm(body)
    if not form.is_valid():
        return JsonResponse({'errors': form.errors}, status=400)
    data = form.cleaned_data

    conversation = (
        ChatConversation.objects.select_related('last_property')
        .filter(client_id=str(body.get('chatId') or '')[:64]).first()
    )
    if conversation is None:
        return JsonResponse({'error': 'Please ask a question first, then try again.'}, status=400)
    if conversation.lead_id:
        return JsonResponse({'success': True})

    prop = conversation.last_property
    if prop is None:
        # Nothing specific came up in the chat, but the form was sent from a
        # property page: that listing is what the visitor is looking at.
        try:
            prop = Property.objects.filter(pk=int(body.get('propertyId')), is_active=True).first()
        except (TypeError, ValueError):
            prop = None
    if prop is not None and not prop.is_active:
        prop = None
    questions = list(
        conversation.messages.filter(role=ChatMessage.Role.USER).values_list('content', flat=True)
    )
    transcript_url = request.build_absolute_uri(f'/crm/chats/{conversation.pk}/')
    lines = ['Asked to speak to an adviser from the website chat.', '', 'Their questions:']
    lines += [f"- {' '.join(q.split())}" for q in questions[-10:]]     # one line per question
    message = '\n'.join(lines)[:1700] + f"\n\nFull conversation: {transcript_url}"

    source, _ = LeadSource.objects.get_or_create(
        slug='chat-assistant', defaults={'name': 'Website chat assistant'},
    )
    lead = create_and_assign_lead(
        request=request, sla_config=SLAConfig.get(),
        created_note=(
            f"Lead created from the chat assistant, about {prop.name}." if prop
            else 'Lead created from the chat assistant (no single property).'
        ),
        related_property=prop,
        property_title_snapshot=prop.name if prop else 'CW off-plan properties',
        property_location_snapshot=prop.address if prop else 'Lagos',
        property_url_snapshot=request.build_absolute_uri(f'/property/{prop.pk}/' if prop else '/'),
        first_name=data['first_name'], last_name=data['last_name'],
        email=data['email'], phone=data.get('phone', ''),
        message=message,
        source=source,
        ip_address_hash=hashlib.sha256(_client_ip(request).encode()).hexdigest(),
        consent_given=True,
    )
    conversation.lead = lead
    conversation.save(update_fields=['lead', 'updated_at'])

    if prop:
        log_activity(request.user, ClientActivity.Event.ENQUIRY, related_property=prop, detail='Chat assistant')
    request.session['enquiry_rate'] = request.session.get('enquiry_rate', 0) + 1
    return JsonResponse({'success': True})


# ---------------------------------------------------------------------------
# CRM: conversations (admin only)
# ---------------------------------------------------------------------------

class ChatListView(AdminOnlyMixin, TemplateView):
    template_name = 'crm/chat_list.html'

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        conversations = ChatConversation.objects.select_related('user', 'lead', 'last_property')
        paginator = Paginator(conversations, 50)
        ctx['conversations'] = paginator.get_page(self.request.GET.get('page'))
        ctx['total_conversations'] = paginator.count
        ctx['is_admin'] = True
        return ctx


class ChatDetailView(AdminOnlyMixin, TemplateView):
    template_name = 'crm/chat_detail.html'

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        conversation = get_object_or_404(
            ChatConversation.objects.select_related('user', 'lead', 'last_property'), pk=kwargs['pk'],
        )
        ctx['conversation'] = conversation
        # Lookups are shown as one line each; the visitor never saw their contents.
        ctx['chat_messages'] = [
            {
                'role': m.role,
                'content': m.content,
                'created_at': m.created_at,
                'lookups': [
                    c['function']['name'] for c in (m.payload.get('tool_calls') or [])
                ] if m.role == ChatMessage.Role.ASSISTANT else [],
            }
            for m in conversation.messages.all() if m.role != ChatMessage.Role.TOOL
        ]
        ctx['is_admin'] = True
        return ctx
