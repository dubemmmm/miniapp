"""Search-engine plumbing for the public site: robots.txt, sitemap.xml and the
structured data printed on property pages. Only public, indexable pages are
listed; everything behind a login is disallowed in robots.txt."""
import json
from itertools import combinations
from xml.sax.saxutils import escape

from django.conf import settings
from django.core.cache import cache
from django.http import HttpResponse
from django.urls import reverse
from django.views.decorators.http import require_GET

from .location_utils import TRACKED_LOCATION_SLUGS, pair_slug
from .markets import qualifying_markets
from .models import Property, UserProfile

SITEMAP_CACHE_SECONDS = 3600

# Signed-in areas, form endpoints and per-visitor pages: nothing to index.
DISALLOWED = (
    '/admin/', '/crm/', '/api/', '/accounts/', '/login/', '/logout/', '/register/',
    '/employee-register/', '/google-oauth-signup/', '/dashboard/', '/portfolio/',
    '/temp2/', '/favorites/', '/manage-shares/', '/shared/', '/property/*/pdf/',
    '/reports/*/download/',
)


def site_base(request):
    """Scheme and host for absolute links. SITE_URL is the public address in
    production; locally it is a localhost default, so use the request then."""
    configured = (settings.SITE_URL or '').rstrip('/')
    if configured and 'localhost' not in configured and '127.0.0.1' not in configured:
        return configured
    return request.build_absolute_uri('/').rstrip('/')


@require_GET
def robots_txt(request):
    lines = ['User-agent: *']
    lines += [f'Disallow: {path}' for path in DISALLOWED]
    lines += ['', f'Sitemap: {site_base(request)}/sitemap.xml', '']
    return HttpResponse('\n'.join(lines), content_type='text/plain; charset=utf-8')


# Google Search Console ownership check (the "HTML file" method): Google asks
# for this exact file at the site root and expects this exact line back. It
# must stay in place for as long as the property is verified this way.
GOOGLE_VERIFICATION_FILE = 'google03b429ed18c038fe.html'


@require_GET
def google_site_verification(request):
    return HttpResponse(f'google-site-verification: {GOOGLE_VERIFICATION_FILE}', content_type='text/html; charset=utf-8')


def _sitemap_entries():
    """(path, lastmod date or None, priority) for every public page."""
    entries = [
        (reverse('home'), None, '1.0'),
        (reverse('neighbourhood_index'), None, '0.8'),
        (reverse('compare_neighbourhoods_index'), None, '0.6'),
        (reverse('reports'), None, '0.7'),
        (reverse('agents_index'), None, '0.5'),
    ]
    # Same rule the market pages use to decide whether they are indexable.
    for market in qualifying_markets():
        entries.append((reverse('neighbourhood_detail', args=[market.slug]), None, '0.8'))
    for a, b in combinations(TRACKED_LOCATION_SLUGS, 2):
        entries.append((reverse('compare_neighbourhoods', args=[pair_slug(a, b)]), None, '0.5'))
    agents = (
        UserProfile.objects.filter(is_employee=True, slug__isnull=False)
        .exclude(slug='').exclude(photo='').exclude(photo__isnull=True)
        .values_list('slug', flat=True)
    )
    for slug in agents:
        entries.append((reverse('agent_detail', args=[slug]), None, '0.4'))
    for pk, updated_at in Property.objects.filter(is_active=True).values_list('pk', 'updated_at'):
        entries.append((reverse('property_detail', args=[pk]), updated_at.date() if updated_at else None, '0.7'))
    return entries


@require_GET
def sitemap_xml(request):
    base = site_base(request)
    cache_key = f'seo:sitemap:{base}'
    xml = cache.get(cache_key)
    if xml is None:
        rows = []
        for path, lastmod, priority in _sitemap_entries():
            row = f'<url><loc>{escape(base + path)}</loc>'
            if lastmod:
                row += f'<lastmod>{lastmod.isoformat()}</lastmod>'
            rows.append(row + f'<priority>{priority}</priority></url>')
        xml = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
            + '\n'.join(rows) + '\n</urlset>\n'
        )
        cache.set(cache_key, xml, SITEMAP_CACHE_SECONDS)
    return HttpResponse(xml, content_type='application/xml; charset=utf-8')


def jsonld(data):
    """JSON for a <script type="application/ld+json"> block. '<' is escaped so
    listing text can never close the script tag."""
    return json.dumps(data, ensure_ascii=False).replace('<', '\\u003c')


def property_meta_description(prop, min_price, bedrooms, completion_label):
    """One sentence for the page description and link previews."""
    area = prop.get_location_display()
    parts = [f"{prop.name} is an off-plan development in {area}, Lagos"]
    if bedrooms:
        beds = sorted(set(bedrooms))
        label = 'studio' if beds == [0] else (
            f"{beds[0]}-bedroom" if len(beds) == 1 else f"{beds[0] or 'studio'} to {beds[-1]}-bedroom"
        )
        parts[0] += f" with {label} units"
    if min_price:
        parts.append(f"Prices from ₦{min_price:,.0f}")
    if completion_label:
        parts.append(f"Completion {completion_label}")
    return '. '.join(parts) + '. View units, amenities and construction progress, or enquire with CW Offplan Real Estate.'


def property_jsonld(prop, url, image_url, description, min_price):
    """Schema.org listing for a property page. Area only, never the street
    address: the public page does not show it either."""
    data = {
        '@context': 'https://schema.org',
        '@type': 'RealEstateListing',
        'name': prop.name,
        'url': url,
        'description': description,
        'datePosted': prop.created_at.date().isoformat(),
        'about': {
            '@type': 'ApartmentComplex',
            'name': prop.name,
            'address': {
                '@type': 'PostalAddress',
                'addressLocality': prop.get_location_display(),
                'addressRegion': 'Lagos',
                'addressCountry': 'NG',
            },
        },
    }
    if image_url:
        data['image'] = image_url
    if min_price:
        data['offers'] = {
            '@type': 'Offer',
            'price': str(int(min_price)),
            'priceCurrency': 'NGN',
            'availability': 'https://schema.org/SoldOut' if prop.is_sold_out else 'https://schema.org/InStock',
            'url': url,
        }
    return jsonld(data)


def organization_jsonld(base):
    return jsonld({
        '@context': 'https://schema.org',
        '@graph': [
            {
                '@type': 'RealEstateAgent',
                '@id': f'{base}/#organization',
                'name': 'CW Offplan Real Estate',
                'url': f'{base}/',
                'areaServed': {'@type': 'City', 'name': 'Lagos'},
            },
            {
                '@type': 'WebSite',
                '@id': f'{base}/#website',
                'url': f'{base}/',
                'name': 'CW Offplan Real Estate',
                'publisher': {'@id': f'{base}/#organization'},
            },
        ],
    })
