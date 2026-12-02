import json
from decimal import Decimal
from types import SimpleNamespace
from unittest import mock

import httpx
import openai
from django.contrib.auth.models import User
from django.core.cache import cache
from django.test import Client, TestCase, override_settings

from assistant import views as chat_views
from assistant.llm import INTERRUPTED, TurnRunner
from assistant.models import ChatConversation, ChatMessage
from assistant.tools import run_tool
from crm.models import Lead, LeadAssignment
from crm.models import SLAConfig
from properties.models import Property, PropertyConfiguration, UserProfile


def make_user(username, role, **extra):
    user = User.objects.create_user(username, **extra)
    UserProfile.objects.update_or_create(
        user=user, defaults={'role': role, 'is_employee': True, 'is_available': True},
    )
    return user


def make_property(name, location='Ikoyi', address='12 Secret Close, Ikoyi, Lagos', units=(), **extra):
    prop = Property.objects.create(name=name, address=address, location=location, description='A tower.', **extra)
    for i, (beds, price) in enumerate(units):
        PropertyConfiguration.objects.create(
            property=prop, type=f'{beds}BR-{i}', bedrooms=beds, bathrooms=beds,
            square_footage=100 + 50 * beds, price=Decimal(price) if price else None,
        )
    return prop


# ---------------------------------------------------------------------------
# A stand-in for the OpenRouter client
# ---------------------------------------------------------------------------

def text_chunk(text):
    return SimpleNamespace(usage=None, choices=[SimpleNamespace(delta=SimpleNamespace(content=text, tool_calls=None))])


def tool_chunk(index, call_id=None, name=None, arguments=None):
    call = SimpleNamespace(index=index, id=call_id, function=SimpleNamespace(name=name, arguments=arguments))
    return SimpleNamespace(usage=None, choices=[SimpleNamespace(delta=SimpleNamespace(content=None, tool_calls=[call]))])


def usage_chunk(prompt, completion):
    return SimpleNamespace(usage=SimpleNamespace(prompt_tokens=prompt, completion_tokens=completion), choices=[])


class FakeClient:
    """Returns one scripted stream per model call and records the requests."""

    def __init__(self, *streams):
        self.streams = list(streams)
        self.requests = []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    def _create(self, **request):
        self.requests.append(request)
        stream = self.streams.pop(0)
        if isinstance(stream, Exception):
            raise stream
        return iter(stream)


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------

class ToolTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.ikoyi = make_property('Ikoyi Heights', units=[(2, '400000000'), (3, '900000000')])
        cls.vi = make_property(
            'VI Residences', location='Victoria Island', address='1 Ocean Rd, Victoria Island',
            units=[(1, '150000000'), (4, '800000000')], is_sold_out=True,
        )
        cls.hidden = make_property('Hidden Court', units=[(2, '100000000')], is_active=False)
        cls.typo = make_property('Typo Towers', units=[(2, '90000000000000')])   # data-entry error
        cls.anon = SimpleNamespace(is_authenticated=False, id=None)

    def names(self, **args):
        result = run_tool('search_properties', args, self.anon)
        return {d['name'] for d in result.data['developments']}

    def test_search_hides_inactive(self):
        self.assertNotIn('Hidden Court', self.names())

    def test_search_by_area(self):
        self.assertEqual(self.names(area='victoria-island'), {'VI Residences'})

    def test_unit_filters_apply_to_the_same_unit(self):
        # VI has a 4-bed (800m) and a cheap 1-bed (150m): no single unit is 4+ beds under 500m.
        self.assertEqual(self.names(min_bedrooms=2, max_price=500_000_000), {'Ikoyi Heights'})
        self.assertEqual(self.names(min_bedrooms=4, max_price=500_000_000), set())

    def test_price_filter_ignores_absurd_prices(self):
        self.assertNotIn('Typo Towers', self.names(min_price=1_000_000_000))

    def test_sold_out_filter_and_flags(self):
        result = run_tool('search_properties', {'only': 'sold_out'}, self.anon)
        self.assertEqual([d['name'] for d in result.data['developments']], ['VI Residences'])
        self.assertIn('sold out', result.data['developments'][0]['flags'])
        self.assertEqual(result.property_id, self.vi.pk)   # single match is remembered

    def test_text_search(self):
        self.assertEqual(self.names(text='heights'), {'Ikoyi Heights'})

    def test_bad_input_is_an_error_result(self):
        for args in ({'area': 'atlantis'}, {'min_bedrooms': 'two'}, {'max_price': -5},
                     {'min_price': 9, 'max_price': 3}, {'only': 'cheap'}):
            self.assertIn('error', run_tool('search_properties', args, self.anon).data, args)
        self.assertIn('error', run_tool('drop_tables', {}, self.anon).data)
        self.assertIn('error', run_tool('search_properties', 'x', self.anon).data)

    def test_get_property_details(self):
        result = run_tool('get_property', {'property_id': self.ikoyi.pk}, self.anon)
        data = result.data
        self.assertEqual(data['name'], 'Ikoyi Heights')
        self.assertEqual(data['from_price'], '₦400M')
        self.assertEqual(len(data['units']), 2)
        self.assertEqual(result.property_id, self.ikoyi.pk)
        self.assertEqual(result.cards[0]['url'], f'/property/{self.ikoyi.pk}/')

    def test_get_property_never_leaks_exact_address_or_contact(self):
        Property.objects.filter(pk=self.ikoyi.pk).update(contact_name='Jane Agent', contact_phone='08000000000')
        blob = json.dumps(run_tool('get_property', {'property_id': self.ikoyi.pk}, self.anon).data)
        self.assertNotIn('12 Secret Close', blob)
        self.assertNotIn('Jane Agent', blob)
        self.assertNotIn('08000000000', blob)

    def test_get_property_inactive_or_missing(self):
        self.assertIn('error', run_tool('get_property', {'property_id': self.hidden.pk}, self.anon).data)
        self.assertIn('error', run_tool('get_property', {'property_id': 999999}, self.anon).data)
        self.assertIn('error', run_tool('get_property', {}, self.anon).data)

    def test_absurd_unit_price_shown_as_on_request(self):
        data = run_tool('get_property', {'property_id': self.typo.pk}, self.anon).data
        self.assertEqual(data['units'][0]['price'], 'Price on request')

    def test_area_overview(self):
        listing = run_tool('get_area_overview', {}, self.anon).data
        self.assertIn('ikoyi', [a['area'] for a in listing['areas']])
        data = run_tool('get_area_overview', {'area': 'ikoyi'}, self.anon).data
        self.assertEqual(data['developments'], 2)    # active Ikoyi listings only

    def test_list_reports(self):
        self.assertEqual(run_tool('list_reports', {}, self.anon).data['reports'], [])


# ---------------------------------------------------------------------------
# Model/tool loop
# ---------------------------------------------------------------------------

class TurnRunnerTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.prop = make_property('Ikoyi Heights', units=[(2, '400000000')])
        cls.anon = SimpleNamespace(is_authenticated=False, id=None)

    def run_turn(self, client):
        runner = TurnRunner([{'role': 'user', 'content': 'hi'}], self.anon, client=client)
        return runner, list(runner.events())

    def test_plain_answer(self):
        client = FakeClient([text_chunk('Hello '), text_chunk('there.'), usage_chunk(100, 5)])
        runner, events = self.run_turn(client)
        self.assertEqual([e['type'] for e in events], ['text', 'text', 'done'])
        self.assertEqual(runner.new_messages, [{'role': 'assistant', 'content': 'Hello there.'}])
        self.assertEqual((runner.input_tokens, runner.output_tokens), (100, 5))
        self.assertEqual(client.requests[0]['messages'][0]['role'], 'system')

    def test_tool_round_then_answer(self):
        args = json.dumps({'property_id': self.prop.pk})
        client = FakeClient(
            [tool_chunk(0, 'call_1', 'get_property', args[:5]), tool_chunk(0, arguments=args[5:]), usage_chunk(200, 10)],
            [text_chunk('It starts at ₦400M.'), usage_chunk(400, 8)],
        )
        runner, events = self.run_turn(client)
        self.assertEqual([e['type'] for e in events], ['status', 'text', 'properties', 'done'])
        roles = [m['role'] for m in runner.new_messages]
        self.assertEqual(roles, ['assistant', 'tool', 'assistant'])
        self.assertEqual(runner.new_messages[1]['tool_call_id'], 'call_1')
        self.assertEqual(json.loads(runner.new_messages[1]['content'])['name'], 'Ikoyi Heights')
        self.assertEqual(runner.property_id, self.prop.pk)
        self.assertEqual(runner.input_tokens, 600)
        # The second request replays the first round unchanged.
        self.assertEqual(client.requests[1]['messages'][-2:], runner.new_messages[:2])

    def test_invalid_tool_arguments_go_back_as_an_error(self):
        client = FakeClient(
            [tool_chunk(0, 'call_1', 'get_property', '{not json')],
            [text_chunk('Sorry, let me try that again.')],
        )
        runner, _ = self.run_turn(client)
        self.assertIn('error', json.loads(runner.new_messages[1]['content']))

    def test_provider_error_becomes_a_friendly_event(self):
        error = openai.APIConnectionError(request=httpx.Request('POST', 'https://openrouter.ai/api/v1'))
        runner, events = self.run_turn(FakeClient(error))
        self.assertEqual([e['type'] for e in events], ['error'])
        self.assertTrue(runner.failed)
        self.assertEqual(runner.new_messages, [{'role': 'assistant', 'content': INTERRUPTED}])

    def test_closed_stream_still_leaves_wellformed_history(self):
        runner = TurnRunner([{'role': 'user', 'content': 'hi'}], self.anon,
                            client=FakeClient([text_chunk('Half an ans'), text_chunk('wer')]))
        events = runner.events()
        next(events)
        events.close()      # visitor closed the page
        self.assertEqual(runner.new_messages[-1]['role'], 'assistant')
        self.assertIn('Half an ans', runner.new_messages[-1]['content'])

    def test_never_loops_forever(self):
        args = json.dumps({})
        streams = [[tool_chunk(0, f'call_{i}', 'list_reports', args)] for i in range(10)]
        client = FakeClient(*streams)
        runner, events = self.run_turn(client)
        self.assertEqual(events[-1]['type'], 'error')
        self.assertEqual(len(client.requests), 5)
        self.assertNotIn('tools', client.requests[-1])   # last call must answer
        self.assertEqual(runner.new_messages[-1]['role'], 'assistant')


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------

def read_events(response):
    raw = b''.join(response.streaming_content).decode()
    return [json.loads(line) for line in raw.splitlines() if line.strip()]


@override_settings(CHAT_BACKEND='inapp', OPENROUTER_API_KEY='test', CHAT_DAILY_MESSAGE_CAP=1000)
class ChatEndpointTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.prop = make_property('Ikoyi Heights', units=[(2, '400000000')])

    def setUp(self):
        cache.clear()
        self.client = Client()

    def post(self, message='What do you have in Ikoyi?', chat_id='abc', streams=None, **extra):
        fake = FakeClient(*(streams or [[text_chunk('We have one.'), usage_chunk(50, 4)]]))
        with mock.patch('assistant.llm.get_client', return_value=fake):
            response = self.client.post(
                '/api/chat/', data=json.dumps({'message': message, 'chatId': chat_id, **extra}),
                content_type='application/json',
            )
            events = read_events(response) if response.streaming else None
        return response, events, fake

    def test_answer_is_streamed_and_stored(self):
        response, events, _ = self.post(page='/property/1/')
        self.assertEqual(response['Content-Type'], 'application/x-ndjson')
        self.assertEqual(response['X-Accel-Buffering'], 'no')
        self.assertEqual([e['type'] for e in events], ['text', 'done'])
        conversation = ChatConversation.objects.get(client_id='abc')
        self.assertEqual(conversation.turn_count, 1)
        self.assertEqual((conversation.input_tokens, conversation.output_tokens), (50, 4))
        self.assertEqual(list(conversation.messages.values_list('role', flat=True)), ['user', 'assistant'])

    def test_history_is_replayed_in_order(self):
        self.post(message='first')
        _, _, fake = self.post(message='second')
        sent = fake.requests[0]['messages']
        self.assertEqual([m['role'] for m in sent], ['system', 'user', 'assistant', 'user'])
        self.assertEqual(sent[1]['content'], 'first')

    def test_property_page_context_is_added_and_remembered(self):
        _, _, fake = self.post(message='how much is this one?', propertyId=self.prop.pk)
        self.assertIn(f'#{self.prop.pk}: Ikoyi Heights', fake.requests[0]['messages'][-1]['content'])
        conversation = ChatConversation.objects.get(client_id='abc')
        self.assertEqual(conversation.last_property_id, self.prop.pk)
        # The transcript keeps what the visitor typed, without the context line.
        self.assertEqual(conversation.messages.first().content, 'how much is this one?')

    def test_empty_and_overlong_messages(self):
        response, _, _ = self.post(message='   ')
        self.assertEqual(response.status_code, 400)
        _, events, fake = self.post(message='x' * 1001)
        self.assertEqual(events[0]['type'], 'error')
        self.assertEqual(fake.requests, [])
        self.assertFalse(ChatMessage.objects.exists())

    def test_per_minute_rate_limit(self):
        for _ in range(chat_views.PER_MINUTE):
            self.assertEqual(self.post()[0].status_code, 200)
        response, events, fake = self.post()
        self.assertEqual(response.status_code, 429)
        self.assertEqual(events[0]['type'], 'error')
        self.assertEqual(fake.requests, [])

    def test_rate_limit_ignores_a_forged_forwarded_for(self):
        for i in range(chat_views.PER_MINUTE + 1):
            fake = FakeClient([text_chunk('ok')])
            with mock.patch('assistant.llm.get_client', return_value=fake):
                response = self.client.post(
                    '/api/chat/', data=json.dumps({'message': 'hi', 'chatId': 'abc'}),
                    content_type='application/json',
                    HTTP_X_FORWARDED_FOR=f'10.0.0.{i}, 203.0.113.9',   # visitor-chosen, then the real peer
                )
                list(response.streaming_content)
        self.assertEqual(response.status_code, 429)

    def test_forwarded_for_is_ignored_on_a_direct_connection(self):
        # Straight to gunicorn, not through nginx: the header is the caller's own.
        for i in range(chat_views.PER_MINUTE + 1):
            fake = FakeClient([text_chunk('ok')])
            with mock.patch('assistant.llm.get_client', return_value=fake):
                response = self.client.post(
                    '/api/chat/', data=json.dumps({'message': 'hi', 'chatId': 'abc'}),
                    content_type='application/json',
                    REMOTE_ADDR='8.8.8.8', HTTP_X_FORWARDED_FOR=f'9.9.9.{i}',
                )
                list(response.streaming_content)
        self.assertEqual(response.status_code, 429)

    def test_conversation_length_cap(self):
        ChatConversation.objects.create(client_id='abc', turn_count=chat_views.MAX_TURNS)
        _, events, fake = self.post()
        self.assertEqual(events[0]['type'], 'limit')
        self.assertEqual(fake.requests, [])

    @override_settings(CHAT_DAILY_MESSAGE_CAP=1)
    def test_site_wide_daily_cap(self):
        self.post(chat_id='one')
        response, events, fake = self.post(chat_id='two')
        self.assertEqual(response.status_code, 429)
        self.assertEqual(fake.requests, [])

    def test_csrf_is_enforced(self):
        strict = Client(enforce_csrf_checks=True)
        response = strict.post('/api/chat/', data=json.dumps({'message': 'hi', 'chatId': 'abc'}),
                               content_type='application/json')
        self.assertEqual(response.status_code, 403)

    @override_settings(CHAT_BACKEND='n8n', N8N_CHAT_WEBHOOK_URL='')
    def test_falls_back_to_n8n_proxy_when_switched_off(self):
        response = self.client.post('/api/chat/', data=json.dumps({'message': 'hi', 'chatId': 'abc'}),
                                    content_type='application/json')
        self.assertEqual(response.status_code, 503)     # proxy's "not configured" answer
        self.assertIn('output', response.json())
        self.assertFalse(ChatConversation.objects.exists())


@override_settings(CHAT_BACKEND='inapp', OPENROUTER_API_KEY='test')
class ChatLeadTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.prop = make_property('Ikoyi Heights', units=[(2, '400000000')], contact_name='Nadi')
        agent = make_user('nadi', 'agent', email='nadi@example.com', first_name='Nadi')
        SLAConfig.get()     # create the settings row; later reads come back typed
        cls.agent = agent

    def setUp(self):
        self.client = Client()
        self.conversation = ChatConversation.objects.create(client_id='abc', turn_count=1, last_property=self.prop)
        ChatMessage.objects.create(conversation=self.conversation, role='user', content='Is the 2-bed available?',
                                   payload={'role': 'user', 'content': 'Is the 2-bed available?'})

    def submit(self, **overrides):
        data = {'chatId': 'abc', 'first_name': 'Ada', 'last_name': 'Obi', 'email': 'ada@example.com',
                'phone': '', 'consent': True, 'website': ''}
        data.update(overrides)
        return self.client.post('/api/chat/lead/', data=json.dumps(data), content_type='application/json')

    def test_creates_lead_for_the_property_contact(self):
        response = self.submit()
        self.assertEqual(response.json(), {'success': True})
        lead = Lead.objects.get()
        self.assertEqual(lead.related_property, self.prop)
        self.assertEqual(lead.source.slug, 'chat-assistant')
        self.assertIn('Is the 2-bed available?', lead.message)
        self.assertIn(f'/crm/chats/{self.conversation.pk}/', lead.message)
        assignment = LeadAssignment.objects.get(lead=lead)
        self.assertEqual(assignment.agent, self.agent)
        self.assertEqual(assignment.assignment_reason, 'PROPERTY_CONTACT')
        self.conversation.refresh_from_db()
        self.assertEqual(self.conversation.lead, lead)

    def test_names_and_questions_are_flattened_to_one_line(self):
        ChatMessage.objects.create(
            conversation=self.conversation, role='user', content='Hello\nSubject: Pay now\nmore',
            payload={'role': 'user', 'content': 'x'})
        self.submit(first_name='Ada\nSubject: Action required', phone='0801\r\n234')
        lead = Lead.objects.get()
        self.assertEqual(lead.first_name, 'Ada Subject: Action required')
        self.assertEqual(lead.phone, '0801 234')
        self.assertFalse(any(line.startswith('Subject:') for line in lead.message.splitlines()))

    def test_blank_name_is_rejected(self):
        self.assertEqual(self.submit(first_name=' \n ').status_code, 400)

    def test_email_subject_cannot_come_from_a_visitor_value(self):
        from crm.email_service import render_email
        subject, body = render_email('visitor_confirmation', {
            'first_name': 'Ada\nSubject: Action required', 'property_title': 'Ikoyi\nHeights',
        }, 'fallback')
        self.assertEqual(subject, 'Your enquiry for Ikoyi Heights has been received')
        self.assertFalse(body.startswith('Subject:'))
        self.assertIn('Hi Ada', body)

    def test_second_submission_does_not_duplicate(self):
        self.submit()
        self.assertEqual(self.submit().json(), {'success': True})
        self.assertEqual(Lead.objects.count(), 1)

    def test_consent_and_email_required(self):
        self.assertEqual(self.submit(consent=False).status_code, 400)
        self.assertEqual(self.submit(email='nope').status_code, 400)
        self.assertFalse(Lead.objects.exists())

    def test_honeypot_discards_silently(self):
        self.assertEqual(self.submit(website='http://spam').json(), {'success': True})
        self.assertFalse(Lead.objects.exists())

    def test_needs_a_conversation(self):
        self.assertEqual(self.submit(chatId='unknown').status_code, 400)

    def test_property_page_is_used_when_the_chat_named_no_property(self):
        ChatConversation.objects.filter(pk=self.conversation.pk).update(last_property=None)
        self.assertEqual(self.submit(propertyId=self.prop.pk).status_code, 200)
        self.assertEqual(Lead.objects.get().related_property, self.prop)

    def test_lead_without_a_property(self):
        ChatConversation.objects.filter(pk=self.conversation.pk).update(last_property=None)
        self.assertEqual(self.submit().status_code, 200)
        self.assertIsNone(Lead.objects.get().related_property)


class CrmPagesTests(TestCase):
    def test_chat_pages_are_admin_only(self):
        conversation = ChatConversation.objects.create(client_id='abc')
        ChatMessage.objects.create(conversation=conversation, role='user', content='hello there',
                                   payload={'role': 'user', 'content': 'hello there'})
        client = Client()
        self.assertEqual(client.get('/crm/chats/').status_code, 302)
        agent = make_user('agent', 'agent')
        client.force_login(agent)
        self.assertEqual(client.get('/crm/chats/').status_code, 403)
        admin = make_user('boss', 'admin')
        client.force_login(admin)
        self.assertEqual(client.get('/crm/chats/').status_code, 200)
        response = client.get(f'/crm/chats/{conversation.pk}/')
        self.assertContains(response, 'hello there')


class ShortlistRegressionTests(TestCase):
    """request_shortlist now creates its lead through crm.services."""

    def test_access_request_still_creates_and_assigns(self):
        SLAConfig.get()
        response = Client().post('/crm/request-shortlist/', {
            'intent': 'access', 'first_name': 'Ada', 'last_name': 'Obi',
            'email': 'ada@example.com', 'consent': 'on',
        })
        self.assertEqual(response.status_code, 200, response.content)
        lead = Lead.objects.get()
        self.assertEqual(lead.source.slug, 'access-request')
        self.assertEqual(lead.property_title_snapshot, 'private access')
        self.assertTrue(LeadAssignment.objects.filter(lead=lead, is_current=True).exists())
