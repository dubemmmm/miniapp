import json
from datetime import date
from decimal import Decimal

from django.core.cache import cache
from django.test import TestCase, override_settings

from properties.models import Property, PropertyConfiguration


@override_settings(SITE_URL='https://example.test')
class SeoTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.prop = Property.objects.create(
            name='Ikoyi </script> Heights', location='Ikoyi', address='12 Secret Close, Ikoyi, Lagos',
            is_active=True, is_top_pick=True, top_pick_reason='Waterfront plot.', is_fast_selling=True,
            completion_date=date(2028, 6, 30),
        )
        PropertyConfiguration.objects.create(
            property=cls.prop, bedrooms=2, bathrooms=2, square_footage=1500, price=Decimal('400000000'),
        )
        cls.hidden = Property.objects.create(name='Hidden Court', location='Ikoyi', address='x', is_active=False)

    def setUp(self):
        cache.clear()

    def test_robots_points_at_the_sitemap_and_blocks_private_areas(self):
        body = self.client.get('/robots.txt').content.decode()
        self.assertIn('Sitemap: https://example.test/sitemap.xml', body)
        self.assertIn('Disallow: /crm/', body)
        self.assertIn('Disallow: /portfolio/', body)
        self.assertNotIn('Disallow: /property/\n', body)

    def test_sitemap_lists_public_pages_and_active_properties_only(self):
        response = self.client.get('/sitemap.xml')
        self.assertEqual(response['Content-Type'], 'application/xml; charset=utf-8')
        body = response.content.decode()
        self.assertIn('<loc>https://example.test/</loc>', body)
        self.assertIn(f'<loc>https://example.test/property/{self.prop.pk}/</loc>', body)
        self.assertNotIn(f'/property/{self.hidden.pk}/', body)
        self.assertIn('<loc>https://example.test/reports/</loc>', body)
        self.assertNotIn('/crm/', body)

    def test_property_page_head(self):
        body = self.client.get(f'/property/{self.prop.pk}/?from_agent=x').content.decode()
        self.assertIn(f'<link rel="canonical" href="https://example.test/property/{self.prop.pk}/">', body)
        self.assertIn('<meta name="description" content="Ikoyi', body)
        block = body.split('<script type="application/ld+json">')[1].split('</script>')[0]
        data = json.loads(block)      # the name's own </script> did not end the block
        self.assertEqual(data['name'], self.prop.name)
        self.assertEqual(data['offers']['price'], '400000000')
        self.assertEqual(data['about']['address']['addressLocality'], 'Ikoyi')
        self.assertNotIn('Secret Close', block)

    def test_homepage_has_no_fast_selling_section_but_keeps_the_tag(self):
        body = self.client.get('/').content.decode()
        self.assertNotIn('Fast-Selling Properties', body)
        self.assertIn('Selling fast', body)
        self.assertIn('<link rel="canonical" href="https://example.test/">', body)

    def test_homepage_completed_section_lists_delivered_buildings_only(self):
        from properties.models import PropertyProgress
        by_date = Property.objects.create(
            name='Delivered By Date', location='Ikoyi', address='x', is_active=True, completion_date=date(2024, 3, 31),
        )
        by_stage = Property.objects.create(name='Delivered By Stage', location='Ikoyi', address='x', is_active=True)
        PropertyProgress.objects.create(
            property=by_stage, stage='completed', progress_percentage=100, update_date=date(2025, 1, 1), is_latest=True,
        )
        section = self.client.get('/').content.decode().split('id="completed"')[1].split('</section>')[0]
        self.assertIn(by_date.name, section)
        self.assertIn(by_stage.name, section)
        self.assertNotIn('Heights', section)           # completes in 2028
        self.assertEqual(section.count('class="cw-card"'), 2)

    def test_google_verification_file_is_served_at_the_root(self):
        response = self.client.get('/google03b429ed18c038fe.html')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content.decode(), 'google-site-verification: google03b429ed18c038fe.html')
