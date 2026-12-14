"""Property lookups shared by the website views and the mobile API."""
import urllib.parse
from datetime import datetime

from django.db.models import Q

QUARTER_DATES = {
    1: (1, 1, 3, 31),    # Q1: Jan 1 - Mar 31
    2: (4, 1, 6, 30),    # Q2: Apr 1 - Jun 30
    3: (7, 1, 9, 30),    # Q3: Jul 1 - Sep 30
    4: (10, 1, 12, 31),  # Q4: Oct 1 - Dec 31
}

# (filter key, lookup on an available configuration, cast)
_CONFIG_FILTERS = (
    ('min_price', 'configurations__price__gte', float),
    ('max_price', 'configurations__price__lte', float),
    ('min_bedrooms', 'configurations__bedrooms__gte', int),
    ('max_bedrooms', 'configurations__bedrooms__lte', int),
    ('min_bathrooms', 'configurations__bathrooms__gte', int),
    ('max_bathrooms', 'configurations__bathrooms__lte', int),
    ('min_square_footage', 'configurations__square_footage__gte', int),
    ('max_square_footage', 'configurations__square_footage__lte', int),
)


def filter_properties(properties, filters):
    """Apply the portfolio filters (a dict of raw query-string values) to a
    Property queryset. Blank or unparseable values are ignored. The caller
    should finish with .distinct(): the configuration filters join a
    one-to-many table."""
    search = (filters.get('search') or '').strip()
    if search:
        properties = properties.filter(
            Q(name__icontains=search) |
            Q(address__icontains=search) |
            Q(description__icontains=search)
        )

    if filters.get('luxury_status'):
        properties = properties.filter(luxury_status=filters['luxury_status'])

    for key, lookup, cast in _CONFIG_FILTERS:
        raw = filters.get(key)
        if not raw:
            continue
        try:
            value = cast(raw)
        except (TypeError, ValueError):
            continue
        properties = properties.filter(**{lookup: value, 'configurations__is_available': True})

    if filters.get('completion_quarter') and filters.get('completion_year'):
        try:
            quarter = int(filters['completion_quarter'])
            year = int(filters['completion_year'])
            if quarter in QUARTER_DATES:
                start_month, start_day, end_month, end_day = QUARTER_DATES[quarter]
                properties = properties.filter(
                    completion_date__gte=datetime(year, start_month, start_day).date(),
                    completion_date__lte=datetime(year, end_month, end_day).date(),
                )
        except (ValueError, TypeError):
            pass

    return properties


def whatsapp_number(raw_phone):
    """Digits for a wa.me link; a local 0803... number becomes 234803..."""
    digits = ''.join(c for c in (raw_phone or '') if c.isdigit())
    if digits.startswith('0'):
        digits = '234' + digits[1:]
    return digits


def property_whatsapp_url(prop, min_price, page_url):
    """Prefilled WhatsApp enquiry link to a listing's contact, or ''."""
    if not prop.contact_phone:
        return ''
    loc = prop.address.split(',')[0].strip() if prop.address else ''
    price_str = f"₦{min_price:,.0f}" if min_price else "Price on Request"
    greeting = prop.contact_name or 'there'
    message = (
        f"Hi {greeting}, I'm interested in {prop.name}"
        f"{f' in {loc}' if loc else ''} listed at {price_str}. "
        f"Please send me more details. {page_url}"
    )
    return f"https://wa.me/{whatsapp_number(prop.contact_phone)}?text={urllib.parse.quote(message)}"


def agent_whatsapp_url(profile, display_name):
    """Prefilled WhatsApp link to an agent, or '' when they list no number."""
    raw_phone = profile.whatsapp_number or profile.phone
    if not raw_phone:
        return ''
    message = f"Hi {display_name}, I found your profile on CW Offplan Real Estate and would like to get in touch."
    return f"https://wa.me/{whatsapp_number(raw_phone)}?text={urllib.parse.quote(message)}"
