from unittest import mock
from datetime import timedelta
from decimal import Decimal

from django.contrib.auth.models import User
from django.core.cache import cache
from django.test import Client, override_settings
from django.utils import timezone
from rest_framework.test import APITestCase

from crm.models import ActivityLog, ClientActivity, FollowUp, Lead, LeadAssignment, SLAConfig
from properties.models import (
    ClientInvitation, Property, PropertyConfiguration, PropertyFavorite, UserProfile,
)

PASSWORD = 'correct-horse-battery'


def make_user(username, role=None, employee=False, **extra):
    user = User.objects.create_user(
        username, email=f'{username}@example.com', password=PASSWORD,
        first_name=username.title(), last_name='Tester',
    )
    UserProfile.objects.create(user=user, role=role, is_employee=employee, **extra)
    return user


def make_property(name='Ikoyi Heights', **extra):
    fields = dict(
        name=name, location='Ikoyi', address='12 Secret Close, Old Ikoyi, Ikoyi, Lagos',
        latitude=Decimal('6.4500'), longitude=Decimal('3.4300'),
        contact_name='Agent Tester', contact_phone='08030000000', is_active=True,
    )
    fields.update(extra)
    prop = Property.objects.create(**fields)
    PropertyConfiguration.objects.create(
        property=prop, type='2BR', bedrooms=2, bathrooms=2, square_footage=150,
        price=Decimal('400000000'),
    )
    PropertyConfiguration.objects.create(
        property=prop, type='4BR', bedrooms=4, bathrooms=4, square_footage=300,
        price=Decimal('900000000'),
    )
    return prop


@override_settings(SITE_URL='https://example.test')
class ApiTestCase(APITestCase):
    @classmethod
    def setUpTestData(cls):
        SLAConfig.get()
        cls.client_user = make_user('client')
        cls.agent = make_user('agent', role='agent', employee=True)
        cls.other_agent = make_user('other', role='agent', employee=True)
        cls.admin = make_user('boss', role='admin', employee=True)
        cls.prop = make_property()
        cls.hidden = make_property('Hidden Court', is_active=False)

    def setUp(self):
        cache.clear()  # throttle counters

    def login(self, user):
        response = self.client.post('/api/v1/auth/login/', {'username': user.username, 'password': PASSWORD})
        self.assertEqual(response.status_code, 200, response.content)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {response.data['access']}")
        return response.data

    def enquire(self, **overrides):
        body = {'first_name': 'Ada', 'last_name': 'Obi', 'email': 'ada@example.com',
                'message': 'Is the 2 bed still available?', 'consent': True}
        body.update(overrides)
        return self.client.post(f'/api/v1/properties/{self.prop.pk}/enquiries/', body)

    def make_lead(self, agent, **extra):
        fields = dict(
            related_property=self.prop, property_title_snapshot=self.prop.name,
            first_name='Lead', last_name='Person', email='lead@example.com', message='Hello',
            sla_deadline=timezone.now() + timedelta(hours=2),
        )
        fields.update(extra)
        lead = Lead.objects.create(**fields)
        LeadAssignment.objects.create(lead=lead, agent=agent, is_current=True)
        UserProfile.objects.filter(user=agent).update(current_open_leads=1)
        return lead


class AuthTests(ApiTestCase):
    def test_login_with_username_or_email(self):
        for identifier in ('client', 'CLIENT@example.com'):
            response = self.client.post('/api/v1/auth/login/', {'username': identifier, 'password': PASSWORD})
            self.assertEqual(response.status_code, 200, response.content)
            self.assertEqual(response.data['user']['username'], 'client')
            self.assertEqual(response.data['user']['capabilities'],
                             {'crm': False, 'crm_admin': False, 'review_listings': False})

    def test_login_records_the_client_sign_in(self):
        self.login(self.client_user)
        self.assertTrue(ClientActivity.objects.filter(
            user=self.client_user, event=ClientActivity.Event.LOGIN).exists())
        self.client_user.refresh_from_db()
        self.assertIsNotNone(self.client_user.last_login)

    def test_wrong_password_and_inactive_account_are_refused(self):
        response = self.client.post('/api/v1/auth/login/', {'username': 'client', 'password': 'nope'})
        self.assertEqual(response.status_code, 401)
        User.objects.filter(pk=self.client_user.pk).update(is_active=False)
        response = self.client.post('/api/v1/auth/login/', {'username': 'client', 'password': PASSWORD})
        self.assertEqual(response.status_code, 401)

    def test_login_is_rate_limited(self):
        for _ in range(10):
            self.client.post('/api/v1/auth/login/', {'username': 'client', 'password': 'nope'})
        response = self.client.post('/api/v1/auth/login/', {'username': 'client', 'password': PASSWORD})
        self.assertEqual(response.status_code, 429)

    def test_capabilities_follow_the_role(self):
        self.assertEqual(self.login(self.agent)['user']['capabilities'],
                         {'crm': True, 'crm_admin': False, 'review_listings': True})
        self.assertEqual(self.login(self.admin)['user']['capabilities'],
                         {'crm': True, 'crm_admin': True, 'review_listings': True})

    def test_refresh_rotates_and_logout_revokes(self):
        tokens = self.login(self.client_user)
        refreshed = self.client.post('/api/v1/auth/refresh/', {'refresh': tokens['refresh']})
        self.assertEqual(refreshed.status_code, 200, refreshed.content)
        # The old refresh token is retired once it has been used.
        reused = self.client.post('/api/v1/auth/refresh/', {'refresh': tokens['refresh']})
        self.assertEqual(reused.status_code, 401)

        self.assertEqual(self.client.post('/api/v1/auth/logout/', {'refresh': refreshed.data['refresh']}).status_code, 204)
        after = self.client.post('/api/v1/auth/refresh/', {'refresh': refreshed.data['refresh']})
        self.assertEqual(after.status_code, 401)

    def test_website_session_is_not_accepted(self):
        self.client.force_login(self.client_user)
        self.assertEqual(self.client.get('/api/v1/me/').status_code, 401)

    def test_me_and_profile_update(self):
        self.login(self.client_user)
        response = self.client.patch('/api/v1/me/', {'first_name': 'Chioma', 'phone': '08031112222'})
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.data['first_name'], 'Chioma')
        self.assertEqual(self.client.get('/api/v1/me/').data['phone'], '08031112222')

    def test_staff_profile_is_for_staff_only(self):
        self.login(self.client_user)
        self.assertIsNone(self.client.get('/api/v1/me/').data['staff_profile'])
        response = self.client.patch('/api/v1/me/', {'bio': 'I sell flats.', 'first_name': 'Sneaky'})
        self.assertEqual(response.status_code, 400)
        self.assertIn('bio', response.data['errors'])
        self.client_user.refresh_from_db()
        self.assertEqual(self.client_user.first_name, 'Client')  # nothing was half-saved

        self.login(self.agent)
        response = self.client.patch('/api/v1/me/', {'bio': 'Ikoyi specialist.', 'whatsapp_number': '08030001111'})
        self.assertEqual(response.status_code, 200, response.content)
        staff = response.data['staff_profile']
        self.assertEqual((staff['bio'], staff['whatsapp_number']), ('Ikoyi specialist.', '08030001111'))
        self.assertEqual(staff['job_title'], 'Off-plan Specialist')
        self.assertIsNone(staff['public_url'])  # no headshot, so no public page yet
        self.assertEqual(staff['lead_stats']['open'], 0)

        # Fields that steer lead assignment are not editable from here.
        self.client.patch('/api/v1/me/', {'coverage_locations': 'Everywhere', 'job_title': 'CEO'})
        self.agent.profile.refresh_from_db()
        self.assertEqual((self.agent.profile.coverage_locations, self.agent.profile.job_title), ('', ''))

        self.login(self.admin)
        self.assertIsNone(self.client.get('/api/v1/me/').data['staff_profile']['lead_stats'])

    def test_password_change_signs_other_devices_out(self):
        old = self.login(self.client_user)
        response = self.client.post('/api/v1/auth/password/', {
            'current_password': PASSWORD, 'new_password': 'another-long-passphrase-9'})
        self.assertEqual(response.status_code, 200, response.content)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {old['access']}")
        self.assertEqual(self.client.get('/api/v1/me/').status_code, 401)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {response.data['access']}")
        self.assertEqual(self.client.get('/api/v1/me/').status_code, 200)

    def test_forgot_password_emails_a_reset_link(self):
        with mock.patch('crm.email_service.send_transactional_email', return_value=(True, 'id', None)) as send:
            known = self.client.post('/api/v1/auth/password/reset/', {'email': 'client@example.com'})
            self.assertEqual(known.status_code, 200, known.content)
            self.assertEqual(send.call_count, 1)
            sent = ' '.join(str(arg) for arg in list(send.call_args.args) + list(send.call_args.kwargs.values()))
            self.assertIn('client@example.com', sent)
            self.assertIn('/accounts/password/reset/key/', sent)

            # An address with no account gets the same answer.
            unknown = self.client.post('/api/v1/auth/password/reset/', {'email': 'nobody@example.com'})
            self.assertEqual((unknown.status_code, unknown.data), (known.status_code, known.data))

        bad = self.client.post('/api/v1/auth/password/reset/', {'email': 'not-an-email'})
        self.assertEqual(bad.status_code, 400)
        self.assertIn('email', bad.data['errors'])

    def test_weak_or_wrong_password_change_is_rejected(self):
        self.login(self.client_user)
        response = self.client.post('/api/v1/auth/password/', {'current_password': 'nope', 'new_password': 'x'})
        self.assertIn('current_password', response.data['errors'])
        response = self.client.post('/api/v1/auth/password/', {'current_password': PASSWORD, 'new_password': '123'})
        self.assertIn('new_password', response.data['errors'])


class RegistrationTests(ApiTestCase):
    def body(self, **overrides):
        body = {'first_name': 'Ngozi', 'last_name': 'Eze', 'email': 'ngozi@example.com',
                'password': PASSWORD, 'invitation_code': 'WELCOME123'}
        body.update(overrides)
        return body

    def setUp(self):
        super().setUp()
        self.invitation = ClientInvitation.objects.create(code='WELCOME123')

    def test_register_with_an_invitation(self):
        self.assertTrue(self.client.post('/api/v1/auth/invitation/', {'code': 'WELCOME123'}).data['valid'])
        response = self.client.post('/api/v1/auth/register/', self.body())
        self.assertEqual(response.status_code, 201, response.content)
        user = User.objects.get(email='ngozi@example.com')
        self.assertFalse(user.profile.is_employee)
        self.assertIsNone(user.profile.role)
        self.invitation.refresh_from_db()
        self.assertTrue(self.invitation.is_used)
        # The tokens work straight away, and the code can't be used twice.
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {response.data['access']}")
        self.assertEqual(self.client.get('/api/v1/me/').data['email'], 'ngozi@example.com')
        self.assertFalse(self.client.post('/api/v1/auth/invitation/', {'code': 'WELCOME123'}).data['valid'])

    def test_register_needs_a_valid_code_a_new_email_and_a_real_password(self):
        cases = [
            (self.body(invitation_code='NOPE'), 'invitation_code'),
            (self.body(invitation_code=''), 'invitation_code'),
            (self.body(email='client@example.com'), 'email'),
            (self.body(password='123'), 'password'),
        ]
        for body, field in cases:
            response = self.client.post('/api/v1/auth/register/', body)
            self.assertEqual(response.status_code, 400, body)
            self.assertIn(field, response.data['errors'], response.data)
        self.assertFalse(User.objects.filter(first_name='Ngozi').exists())
        self.invitation.refresh_from_db()
        self.assertFalse(self.invitation.is_used)


class BrowsingTests(ApiTestCase):
    def test_home_and_meta_are_public(self):
        Property.objects.filter(pk=self.prop.pk).update(is_top_pick=True, top_pick_reason='Waterfront plot.')
        home = self.client.get('/api/v1/home/')
        self.assertEqual(home.status_code, 200, home.content)
        self.assertEqual([p['name'] for p in home.data['top_picks']], ['Ikoyi Heights'])
        card = home.data['top_picks'][0]
        self.assertEqual(card['starting_price'], 400000000.0)
        self.assertEqual(card['starting_price_display'], '₦400M')
        self.assertEqual((card['min_bedrooms'], card['max_bedrooms']), (2, 4))
        self.assertNotIn('needs_review', card)
        self.assertEqual(home.data['stats']['total_developments'], 1)
        self.assertEqual(home.data['stats']['avg_price_per_sqm_display'], '₦2.83M')
        self.assertEqual(home.data['stats']['launch_count'], 0)
        self.assertIsNone(home.data['hero'])  # no listing has a photo yet
        self.assertIsNone(home.data['priciest_district'])  # two units is too small a sample

        meta = self.client.get('/api/v1/meta/')
        self.assertEqual(meta.status_code, 200, meta.content)
        self.assertEqual(meta.data['price_range']['min'], 400000000.0)
        self.assertIn({'value': 'NEW', 'label': 'New'}, meta.data['crm']['lead_statuses'])

    def test_portfolio_needs_sign_in(self):
        self.assertEqual(self.client.get('/api/v1/properties/').status_code, 401)
        self.assertEqual(self.client.get('/api/v1/properties/map/').status_code, 401)
        self.assertEqual(self.client.get('/api/v1/favorites/').status_code, 401)

    def test_portfolio_lists_active_listings_and_filters(self):
        make_property('Lekki Court', location='Lekki', address='Admiralty Way, Lekki, Lagos')
        self.login(self.client_user)
        response = self.client.get('/api/v1/properties/')
        self.assertEqual(response.data['count'], 2)
        self.assertNotIn('Hidden Court', [p['name'] for p in response.data['results']])

        def names(query):
            return [p['name'] for p in self.client.get(f'/api/v1/properties/?{query}').data['results']]

        self.assertEqual(names('location=Lekki'), ['Lekki Court'])
        self.assertEqual(names('search=ikoyi'), ['Ikoyi Heights'])
        self.assertEqual(names('min_bedrooms=5'), [])
        self.assertEqual(len(names('max_price=500000000')), 2)
        self.assertEqual(names('ordering=name'), ['Ikoyi Heights', 'Lekki Court'])
        self.assertEqual(len(names('min_price=abc')), 2)  # junk is ignored, as on the site

    def test_lists_do_not_query_per_listing(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        Property.objects.filter(pk=self.prop.pk).update(is_top_pick=True, agent=self.agent.profile)
        self.login(self.agent)

        def count(url):
            with CaptureQueriesContext(connection) as queries:
                self.assertEqual(self.client.get(url).status_code, 200)
            return len(queries)

        urls = ['/api/v1/properties/', '/api/v1/properties/map/', '/api/v1/crm/leads/']
        self.make_lead(self.agent)
        before = [count(url) for url in urls]
        for i in range(6):
            make_property(f'Tower {i}', is_top_pick=True, agent=self.agent.profile)
            self.make_lead(self.agent, email=f'l{i}@example.com')
        self.assertEqual([count(url) for url in urls], before)

    def test_detail_is_public_but_hides_the_exact_location(self):
        response = self.client.get(f'/api/v1/properties/{self.prop.pk}/')
        self.assertEqual(response.status_code, 200, response.content)
        location = response.data['location_detail']
        self.assertFalse(location['is_exact'])
        self.assertNotIn('Secret Close', location['address'])
        self.assertNotEqual(location['latitude'], 6.45)
        self.assertEqual(len(response.data['configurations']), 2)
        self.assertIn('wa.me/2348030000000', response.data['contact']['whatsapp_url'])
        self.assertEqual(response.data['web_url'], f'http://testserver/property/{self.prop.pk}/')
        self.assertEqual(self.client.get(f'/api/v1/properties/{self.hidden.pk}/').status_code, 404)

    def test_client_unlocks_the_exact_location(self):
        self.login(self.client_user)
        url = f'/api/v1/properties/{self.prop.pk}/'
        self.assertFalse(self.client.get(url).data['location_detail']['is_exact'])
        unlocked = self.client.post(f'{url}unlock/')
        self.assertTrue(unlocked.data['is_exact'])
        location = self.client.get(url).data['location_detail']
        self.assertEqual((location['is_exact'], location['latitude']), (True, 6.45))
        self.assertIn('Secret Close', location['address'])
        # Opening the listing shows up on the staff activity page.
        self.assertEqual(ClientActivity.objects.filter(
            user=self.client_user, event=ClientActivity.Event.PROPERTY_VIEW).count(), 1)

    def test_staff_see_exact_location_and_review_fields(self):
        self.login(self.agent)
        data = self.client.get(f'/api/v1/properties/{self.prop.pk}/').data
        self.assertTrue(data['location_detail']['is_exact'])
        self.assertIn('needs_review', data)
        pins = self.client.get('/api/v1/properties/map/').data
        self.assertEqual([(p['name'], p['is_exact']) for p in pins], [('Ikoyi Heights', True)])

    def test_map_pins_are_blurred_for_clients(self):
        self.login(self.client_user)
        pin = self.client.get('/api/v1/properties/map/').data[0]
        self.assertFalse(pin['is_exact'])
        self.assertNotEqual(pin['latitude'], 6.45)

    def test_favorites(self):
        self.login(self.client_user)
        url = f'/api/v1/properties/{self.prop.pk}/favorite/'
        self.assertTrue(self.client.put(url).data['is_favorite'])
        self.assertTrue(self.client.put(url).data['is_favorite'])  # repeat is harmless
        self.assertEqual(PropertyFavorite.objects.filter(user=self.client_user).count(), 1)
        listing = self.client.get('/api/v1/favorites/').data
        self.assertEqual([(p['name'], p['is_favorite']) for p in listing['results']], [('Ikoyi Heights', True)])
        self.assertTrue(self.client.get('/api/v1/properties/').data['results'][0]['is_favorite'])
        self.assertFalse(self.client.delete(url).data['is_favorite'])
        self.assertEqual(self.client.get('/api/v1/favorites/').data['count'], 0)

    def test_staff_only_listing_actions(self):
        self.login(self.client_user)
        self.assertEqual(self.client.post(f'/api/v1/properties/{self.prop.pk}/review/').status_code, 403)
        self.assertEqual(self.client.put(f'/api/v1/properties/{self.prop.pk}/featured/').status_code, 403)
        self.login(self.agent)
        self.assertEqual(self.client.post(f'/api/v1/properties/{self.prop.pk}/review/').status_code, 200)
        self.assertTrue(self.client.put(f'/api/v1/properties/{self.prop.pk}/featured/').data['is_featured'])
        self.prop.refresh_from_db()
        self.assertEqual(self.prop.reviewed_by, self.agent)
        self.assertTrue(self.prop.is_featured)
        self.assertFalse(self.client.delete(f'/api/v1/properties/{self.prop.pk}/featured/').data['is_featured'])


class MarketTests(ApiTestCase):
    """Neighbourhood pages and comparisons: the website's own figures as data."""

    def test_neighbourhood_list_needs_enough_projects(self):
        listing = self.client.get('/api/v1/neighbourhoods/')
        self.assertEqual(listing.status_code, 200, listing.content)
        self.assertEqual(listing.data, {'areas': [], 'subs': []})  # one project is too few

        make_property('Ikoyi Two')
        make_property('Ikoyi Three')
        listing = self.client.get('/api/v1/neighbourhoods/')
        self.assertEqual([area['slug'] for area in listing.data['areas']], ['ikoyi'])
        area = listing.data['areas'][0]
        self.assertEqual((area['label'], area['kind'], area['count']), ('Ikoyi', 'area', 3))
        self.assertEqual(area['avg_psqm_display'], '₦2.83M')

    def test_neighbourhood_detail_is_public(self):
        page = self.client.get('/api/v1/neighbourhoods/ikoyi/')
        self.assertEqual(page.status_code, 200, page.content)
        self.assertEqual(page.data['label'], 'Ikoyi')
        self.assertTrue(page.data['limited'])
        self.assertEqual(page.data['stats']['count'], 1)
        self.assertEqual(page.data['stats']['avg_psqm_display'], '₦2.83M')
        self.assertEqual(page.data['insights']['total_units'], 2)
        self.assertIn('Ikoyi has 1 off-plan development', page.data['overview'])
        self.assertTrue(page.data['faqs'][0]['question'].startswith('What is the average price'))
        self.assertTrue(all(link['slug'].count('-vs-') == 1 for link in page.data['compare_links']))
        self.assertEqual(page.data['listings'], [])  # cards need a photo
        self.assertNotIn('props', page.data)

        self.assertEqual(self.client.get('/api/v1/neighbourhoods/atlantis/').status_code, 404)

    def test_comparisons(self):
        chooser = self.client.get('/api/v1/compare/')
        self.assertEqual(chooser.status_code, 200, chooser.content)
        slugs = {option['slug'] for option in chooser.data['options']}
        self.assertLessEqual({'ikoyi', 'lekki', 'victoria-island'}, slugs)
        self.assertIn('ikoyi-vs-lekki', [pair['slug'] for pair in chooser.data['pairs']])

        make_property('Lekki Court', location='Lekki', address='4 Admiralty Way, Lekki, Lagos')
        for pair in ('ikoyi-vs-lekki', 'lekki-vs-ikoyi'):  # either order
            result = self.client.get(f'/api/v1/compare/{pair}/')
            self.assertEqual(result.status_code, 200, result.content)
            self.assertEqual(result.data['slug'], 'ikoyi-vs-lekki')
            self.assertEqual((result.data['a']['label'], result.data['b']['label']), ('Ikoyi', 'Lekki'))
            self.assertEqual(result.data['a']['psqm_share'], 1.0)
            self.assertEqual(result.data['rows'][0], {'label': 'Active developments', 'a': '1', 'b': '1', 'bars': False})
            self.assertIn('fewer than 10 verified prices', result.data['caveat'])

        for bad in ('ikoyi-vs-ikoyi', 'ikoyi-vs-atlantis', 'ikoyi'):
            self.assertEqual(self.client.get(f'/api/v1/compare/{bad}/').status_code, 404, bad)

    def test_website_pages_still_render(self):
        for path in ('/neighbourhoods/', '/neighbourhoods/ikoyi/', '/compare/', '/compare/ikoyi-vs-lekki/'):
            response = self.client.get(path, HTTP_HOST='localhost')
            self.assertEqual(response.status_code, 200, path)
        self.assertEqual(self.client.get('/compare/lekki-vs-ikoyi/', HTTP_HOST='localhost').status_code, 301)


class EnquiryTests(ApiTestCase):
    def test_enquiry_creates_and_assigns_a_lead(self):
        response = self.enquire()
        self.assertEqual(response.status_code, 201, response.content)
        lead = Lead.objects.get()
        self.assertEqual((lead.related_property, lead.source.slug), (self.prop, 'mobile-app'))
        self.assertEqual(lead.property_url_snapshot, f'http://testserver/property/{self.prop.pk}/')
        # "Agent Tester" on the listing is matched to the agent of that name.
        assignment = LeadAssignment.objects.get(lead=lead, is_current=True)
        self.assertEqual(assignment.agent, self.agent)
        self.agent.profile.refresh_from_db()
        self.assertEqual(self.agent.profile.current_open_leads, 1)

    def test_repeat_enquiry_is_a_duplicate_not_a_second_lead(self):
        self.enquire()
        self.assertEqual(self.enquire().status_code, 201)
        self.assertEqual(Lead.objects.filter(is_duplicate=False).count(), 1)
        self.assertEqual(Lead.objects.filter(is_duplicate=True).count(), 1)
        self.assertEqual(LeadAssignment.objects.count(), 1)

    def test_enquiry_validation(self):
        response = self.enquire(email='not-an-email', consent=False)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(set(response.data['errors']), {'email', 'consent'})
        self.assertEqual(Lead.objects.count(), 0)

    def test_signed_in_client_need_not_retype_their_details(self):
        self.login(self.client_user)
        response = self.client.post(f'/api/v1/properties/{self.prop.pk}/enquiries/', {'consent': True})
        self.assertEqual(response.status_code, 201, response.content)
        lead = Lead.objects.get()
        self.assertEqual((lead.first_name, lead.email), ('Client', 'client@example.com'))
        self.assertTrue(ClientActivity.objects.filter(
            user=self.client_user, event=ClientActivity.Event.ENQUIRY).exists())

    def test_enquiries_are_rate_limited(self):
        for i in range(10):
            self.assertEqual(self.enquire(email=f'p{i}@example.com').status_code, 201)
        self.assertEqual(self.enquire(email='p11@example.com').status_code, 429)

    def test_access_request(self):
        response = self.client.post('/api/v1/requests/', {
            'intent': 'access', 'first_name': 'Ada', 'last_name': 'Obi',
            'email': 'ada@example.com', 'consent': True})
        self.assertEqual(response.status_code, 201, response.content)
        lead = Lead.objects.get()
        self.assertEqual((lead.source.slug, lead.property_title_snapshot), ('access-request', 'private access'))
        bad = self.client.post('/api/v1/requests/', {'intent': 'shortlist', 'first_name': 'A',
                                                     'last_name': 'B', 'email': 'a@b.co', 'consent': True})
        self.assertIn('market', bad.data['errors'])


class CrmTests(ApiTestCase):
    def setUp(self):
        super().setUp()
        self.mine = self.make_lead(self.agent)
        self.theirs = self.make_lead(self.other_agent, email='theirs@example.com', first_name='Other')

    def test_clients_and_visitors_are_kept_out(self):
        urls = ['/api/v1/crm/leads/', '/api/v1/crm/summary/', f'/api/v1/crm/leads/{self.mine.pk}/',
                '/api/v1/crm/agents/']
        for url in urls:
            self.assertEqual(self.client.get(url).status_code, 401, url)
        self.login(self.client_user)
        for url in urls:
            self.assertEqual(self.client.get(url).status_code, 403, url)
        self.assertEqual(self.client.post(f'/api/v1/crm/leads/{self.mine.pk}/status/', {'status': 'WON'}).status_code, 403)

    def test_agent_sees_only_their_own_leads(self):
        self.login(self.agent)
        response = self.client.get('/api/v1/crm/leads/')
        self.assertEqual([lead['id'] for lead in response.data['results']], [str(self.mine.pk)])
        self.assertEqual(response.data['results'][0]['agent'], {'id': self.agent.pk, 'name': 'Agent Tester'})
        self.assertEqual(self.client.get('/api/v1/crm/summary/').data,
                         {'new': 1, 'open': 1, 'overdue': 0, 'won': 0})
        self.assertEqual(self.client.get(f'/api/v1/crm/leads/{self.mine.pk}/').status_code, 200)
        for method, path, body in [
            ('get', '', None), ('post', 'status/', {'status': 'WON'}),
            ('post', 'activity/', {'event_type': 'NOTE_ADDED', 'note': 'x'}),
            ('post', 'followups/', {'due_at': '2030-01-01T10:00:00Z'}),
        ]:
            response = getattr(self.client, method)(f'/api/v1/crm/leads/{self.theirs.pk}/{path}', body)
            self.assertEqual(response.status_code, 404, path)
        self.theirs.refresh_from_db()
        self.assertEqual(self.theirs.lead_status, 'NEW')
        self.assertEqual(self.client.get('/api/v1/crm/agents/').status_code, 403)
        self.assertEqual(self.client.post(f'/api/v1/crm/leads/{self.mine.pk}/reassign/',
                                          {'agent_id': self.other_agent.pk}).status_code, 403)

    def test_admin_sees_everything_and_can_filter(self):
        self.login(self.admin)
        self.assertEqual(self.client.get('/api/v1/crm/leads/').data['count'], 2)
        by_agent = self.client.get(f'/api/v1/crm/leads/?agent_id={self.other_agent.pk}').data
        self.assertEqual([lead['id'] for lead in by_agent['results']], [str(self.theirs.pk)])
        self.assertEqual(self.client.get('/api/v1/crm/leads/?search=theirs@').data['count'], 1)
        self.assertEqual(self.client.get('/api/v1/crm/leads/?date_from=nonsense&status=NEW').data['count'], 2)
        workload = self.client.get('/api/v1/crm/agents/').data
        self.assertEqual({a['name'] for a in workload}, {'Agent Tester', 'Other Tester'})

    def test_closing_a_lead_releases_the_agent(self):
        self.login(self.agent)
        response = self.client.post(f'/api/v1/crm/leads/{self.mine.pk}/status/', {'status': 'WON'})
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual((response.data['lead_status'], response.data['followup_status']), ('WON', 'COMPLETED'))
        self.assertEqual(response.data['activity'][0]['event_type'], 'STATUS_CHANGED')
        profile = UserProfile.objects.get(user=self.agent)
        self.assertEqual((profile.current_open_leads, profile.total_leads_won), (0, 1))
        bad = self.client.post(f'/api/v1/crm/leads/{self.mine.pk}/status/', {'status': 'MAYBE'})
        self.assertEqual(bad.status_code, 400)

    def test_logging_contact_starts_the_follow_up(self):
        self.login(self.agent)
        url = f'/api/v1/crm/leads/{self.mine.pk}/activity/'
        response = self.client.post(url, {'event_type': 'CALL_LOGGED', 'contact_method': 'PHONE', 'note': 'Rang twice'})
        self.assertEqual(response.status_code, 201, response.content)
        self.mine.refresh_from_db()
        self.assertEqual(self.mine.followup_status, 'IN_PROGRESS')
        # System events can't be forged by hand.
        self.assertEqual(self.client.post(url, {'event_type': 'ESCALATED'}).status_code, 400)

    def test_follow_up(self):
        self.login(self.agent)
        url = f'/api/v1/crm/leads/{self.mine.pk}/followups/'
        response = self.client.post(url, {'due_at': '2030-01-01T10:00:00Z', 'followup_type': 'MEETING'})
        self.assertEqual(response.status_code, 201, response.content)
        followup = FollowUp.objects.get()
        self.assertEqual((followup.agent, followup.followup_type, followup.created_by),
                         (self.agent, 'MEETING', self.agent))
        self.assertTrue(ActivityLog.objects.filter(lead=self.mine, event_type='FOLLOWUP_SCHEDULED').exists())
        self.assertEqual(self.client.post(url, {'due_at': 'tomorrow'}).status_code, 400)

    def test_admin_reassigns(self):
        self.login(self.admin)
        url = f'/api/v1/crm/leads/{self.mine.pk}/reassign/'
        self.assertEqual(self.client.post(url, {'agent_id': self.client_user.pk}).status_code, 400)
        response = self.client.post(url, {'agent_id': self.other_agent.pk, 'note': 'Covering'})
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.data['agent']['id'], self.other_agent.pk)
        self.assertEqual(LeadAssignment.objects.filter(lead=self.mine, is_current=True).count(), 1)
        self.assertEqual(UserProfile.objects.get(user=self.agent).current_open_leads, 0)
        self.assertEqual(UserProfile.objects.get(user=self.other_agent).current_open_leads, 2)

    def test_agent_availability(self):
        self.login(self.agent)
        response = self.client.put('/api/v1/crm/availability/', {'is_available': False})
        self.assertEqual(response.data, {'is_available': False})
        self.assertFalse(self.client.get('/api/v1/me/').data['is_available'])
        self.assertEqual(self.client.put('/api/v1/crm/availability/', {'is_available': 'no'}).status_code, 400)
        self.login(self.admin)
        self.assertEqual(self.client.put('/api/v1/crm/availability/', {'is_available': False}).status_code, 403)


class WebsiteCrmStillWorksTests(ApiTestCase):
    """The website's CRM endpoints now run through the same crm.services code."""

    def post_json(self, client, path, body):
        return client.post(path, body, content_type='application/json')

    def test_web_endpoints(self):
        mine = self.make_lead(self.agent)
        theirs = self.make_lead(self.other_agent, email='theirs@example.com')
        web = Client()
        web.force_login(self.agent)

        response = self.post_json(web, f'/crm/leads/{mine.pk}/log-activity/', {'event_type': 'CALL_LOGGED'})
        self.assertEqual(response.json(), {'success': True})
        response = self.post_json(web, f'/crm/leads/{mine.pk}/add-followup/', {'due_at': '2030-01-01T10:00'})
        self.assertTrue(response.json()['success'])
        response = self.post_json(web, f'/crm/leads/{mine.pk}/update-status/', {'status': 'LOST'})
        self.assertEqual(response.json(), {'success': True, 'new_status': 'LOST'})
        mine.refresh_from_db()
        self.assertEqual((mine.lead_status, mine.followup_status), ('LOST', 'COMPLETED'))
        self.assertEqual(self.post_json(web, f'/crm/leads/{mine.pk}/update-status/', {'status': 'X'}).status_code, 400)

        # Another agent's lead is off limits, follow-ups included.
        for path, body in [('update-status/', {'status': 'WON'}), ('log-activity/', {'event_type': 'NOTE_ADDED'}),
                           ('add-followup/', {'due_at': '2030-01-01T10:00'})]:
            self.assertEqual(self.post_json(web, f'/crm/leads/{theirs.pk}/{path}', body).status_code, 403, path)
        self.assertEqual(self.post_json(web, f'/crm/leads/{mine.pk}/reassign/', {'agent_id': self.other_agent.pk}).status_code, 403)

        admin = Client()
        admin.force_login(self.admin)
        response = self.post_json(admin, f'/crm/leads/{theirs.pk}/reassign/', {'agent_id': self.agent.pk, 'note': 'n'})
        self.assertEqual(response.json(), {'success': True})
        self.assertEqual(LeadAssignment.objects.get(lead=theirs, is_current=True).agent, self.agent)

    def test_web_enquiry_form(self):
        response = Client().post(f'/crm/enquire/{self.prop.pk}/', {
            'first_name': 'Ada', 'last_name': 'Obi', 'email': 'ada@example.com', 'consent': 'on'})
        self.assertEqual(response.json(), {'success': True})
        lead = Lead.objects.get()
        self.assertIsNone(lead.source)
        self.assertEqual(LeadAssignment.objects.get(lead=lead).agent, self.agent)
        self.assertTrue(ActivityLog.objects.filter(
            lead=lead, note=f'Lead created from property detail page for {self.prop.name}').exists())
