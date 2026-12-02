"""Read-only lookups the model can call to answer from the live listings.

Each tool returns a ToolResult: `data` goes back to the model as JSON, `cards`
are shown by the widget as links, and `property_id` (when the call was about
one development) is remembered on the conversation so a hand-off lead can be
linked to it.

Privacy rules live here, not in the prompt: only active listings, no contact
person or phone, and the address always goes through the same exact/obscured
rule as the rest of the site.
"""
from dataclasses import dataclass, field

from django.db.models import Prefetch, Q
from django.urls import reverse

from properties.location_utils import get_property_location_data
from properties.markets import MARKETS, MARKET_BY_SLUG, market_properties
from properties.models import (
    NeighbourhoodProfile, Property, PropertyConfiguration, PropertyProgress, Report,
)

SEARCH_LIMIT = 8
DESCRIPTION_LIMIT = 1500
AREA_SLUGS = [m.slug for m in MARKETS]
ONLY_CHOICES = ('top_pick', 'fast_selling', 'sold_out', 'new_launch')


@dataclass
class ToolResult:
    data: dict
    cards: list = field(default_factory=list)
    property_id: int | None = None


class ToolInputError(ValueError):
    """The model sent arguments we won't run a query with."""


TOOL_SPECS = [
    {
        'type': 'function',
        'function': {
            'name': 'search_properties',
            'description': (
                "Search CW's active off-plan developments. Every filter is optional; combine them "
                "to narrow the search. Bedroom and price filters are matched against the same unit, "
                "so min_bedrooms=2 with max_price=500000000 finds developments that have a unit with "
                "at least 2 bedrooms priced at or under 500 million naira. Returns at most 8 "
                "developments plus total_matches."
            ),
            'parameters': {
                'type': 'object',
                'properties': {
                    'area': {
                        'type': 'string', 'enum': AREA_SLUGS,
                        'description': 'Area or sub-market to search in.',
                    },
                    'min_bedrooms': {'type': 'integer', 'minimum': 0, 'maximum': 10},
                    'max_bedrooms': {'type': 'integer', 'minimum': 0, 'maximum': 10},
                    'min_price': {'type': 'number', 'description': 'Minimum unit price in naira, e.g. 250000000.'},
                    'max_price': {'type': 'number', 'description': 'Maximum unit price in naira, e.g. 500000000.'},
                    'completion_by_year': {
                        'type': 'integer',
                        'description': 'Only developments due for completion in or before this year, e.g. 2027.',
                    },
                    'only': {
                        'type': 'string', 'enum': list(ONLY_CHOICES),
                        'description': (
                            "Restrict to a curated group: CW's top picks, fast-selling developments, "
                            "sold-out developments, or new launches (construction at foundation stage)."
                        ),
                    },
                    'text': {
                        'type': 'string',
                        'description': "Words to look for in the development's name, address or description.",
                    },
                },
                'additionalProperties': False,
            },
        },
    },
    {
        'type': 'function',
        'function': {
            'name': 'get_property',
            'description': (
                'Full details of one development: description, every unit type with price and size, '
                'amenities, construction progress and expected completion. Use the id from '
                'search_properties or from the page context.'
            ),
            'parameters': {
                'type': 'object',
                'properties': {'property_id': {'type': 'integer'}},
                'required': ['property_id'],
                'additionalProperties': False,
            },
        },
    },
    {
        'type': 'function',
        'function': {
            'name': 'get_area_overview',
            'description': (
                'Market figures and editorial notes for one area: number of developments, average '
                'price per square metre, price range, overview and common questions. Call it '
                'without an area to list every area with its number of developments.'
            ),
            'parameters': {
                'type': 'object',
                'properties': {'area': {'type': 'string', 'enum': AREA_SLUGS}},
                'additionalProperties': False,
            },
        },
    },
    {
        'type': 'function',
        'function': {
            'name': 'list_reports',
            'description': 'Market reports published on the Reports page, with title and summary.',
            'parameters': {'type': 'object', 'properties': {}, 'additionalProperties': False},
        },
    },
]


# ---------------------------------------------------------------------------
# Input checks
# ---------------------------------------------------------------------------

def _int(args, key, low, high):
    value = args.get(key)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or int(value) != value:
        raise ToolInputError(f"{key} must be a whole number.")
    value = int(value)
    if not low <= value <= high:
        raise ToolInputError(f"{key} must be between {low} and {high}.")
    return value


def _price(args, key):
    value = args.get(key)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
        raise ToolInputError(f"{key} must be a positive number of naira.")
    return value


def _market(args):
    slug = args.get('area')
    if slug is None:
        return None
    market = MARKET_BY_SLUG.get(slug) if isinstance(slug, str) else None
    if market is None:
        raise ToolInputError(f"Unknown area. Use one of: {', '.join(AREA_SLUGS)}.")
    return market


# ---------------------------------------------------------------------------
# Shared shaping
# ---------------------------------------------------------------------------

def _views():
    # Imported lazily: properties.views is large and imports half the project.
    from properties import views
    return views


def _latest_progress_prefetch():
    return Prefetch('progress_updates', queryset=PropertyProgress.objects.filter(is_latest=True))


def _flags(prop):
    flags = []
    if prop.is_top_pick:
        flags.append('CW top pick')
    if prop.is_fast_selling:
        flags.append('fast selling')
    if prop.is_sold_out:
        flags.append('sold out')
    return flags


def _summary(prop):
    """Compact row for a search result. Expects configurations and the latest
    progress update to be prefetched."""
    views = _views()
    card = views._property_card_data(prop)
    bedrooms = sorted({c.bedrooms for c in prop.configurations.all() if c.is_available})
    return {
        'id': prop.pk,
        'name': prop.name,
        'area': prop.get_location_display(),
        'from_price': card['starting_price_display'] or 'Price on request',
        'bedroom_options': bedrooms,
        'expected_completion': views.format_date_as_quarter(prop.completion_date),
        'construction_stage': card['stage_label'],
        'flags': _flags(prop),
    }


def _card(prop, from_price):
    return {
        'id': prop.pk,
        'name': prop.name,
        'area': prop.get_location_display(),
        'price': from_price,
        'url': reverse('property_detail', args=[prop.pk]),
    }


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------

def search_properties(args, user):
    views = _views()
    market = _market(args)
    min_beds = _int(args, 'min_bedrooms', 0, 10)
    max_beds = _int(args, 'max_bedrooms', 0, 10)
    min_price = _price(args, 'min_price')
    max_price = _price(args, 'max_price')
    by_year = _int(args, 'completion_by_year', 2000, 2100)
    only = args.get('only')
    if only is not None and only not in ONLY_CHOICES:
        raise ToolInputError(f"only must be one of: {', '.join(ONLY_CHOICES)}.")
    text = args.get('text')
    if text is not None and not isinstance(text, str):
        raise ToolInputError('text must be a string.')
    if min_beds is not None and max_beds is not None and min_beds > max_beds:
        raise ToolInputError('min_bedrooms is larger than max_bedrooms.')
    if min_price is not None and max_price is not None and min_price > max_price:
        raise ToolInputError('min_price is larger than max_price.')

    qs = market_properties(market) if market else Property.objects.filter(is_active=True)

    if any(v is not None for v in (min_beds, max_beds, min_price, max_price)):
        # One unit has to satisfy every unit-level filter at once.
        units = PropertyConfiguration.objects.filter(is_available=True)
        if min_beds is not None:
            units = units.filter(bedrooms__gte=min_beds)
        if max_beds is not None:
            units = units.filter(bedrooms__lte=max_beds)
        if min_price is not None or max_price is not None:
            units = units.filter(price__gt=0, price__lte=views.PUBLIC_PRICE_MAX)
            if min_price is not None:
                units = units.filter(price__gte=min_price)
            if max_price is not None:
                units = units.filter(price__lte=max_price)
        qs = qs.filter(pk__in=units.values('property_id'))

    if by_year is not None:
        qs = qs.filter(completion_date__year__lte=by_year)
    if only == 'top_pick':
        qs = qs.filter(is_top_pick=True)
    elif only == 'fast_selling':
        qs = qs.filter(is_fast_selling=True)
    elif only == 'sold_out':
        qs = qs.filter(is_sold_out=True)
    elif only == 'new_launch':
        qs = qs.filter(pk__in=views._foundation_properties().values('pk'))

    for word in (text or '').split()[:6]:
        qs = qs.filter(
            Q(name__icontains=word) | Q(address__icontains=word) | Q(description__icontains=word)
        )

    qs = qs.distinct()
    total = qs.count()
    props = list(
        qs.order_by('-is_top_pick', '-created_at')
        .prefetch_related('configurations', _latest_progress_prefetch())[:SEARCH_LIMIT]
    )
    results = [_summary(p) for p in props]
    data = {'total_matches': total, 'showing': len(results), 'developments': results}
    if total == 0:
        data['note'] = 'No active development matches these filters.'
    return ToolResult(
        data=data,
        cards=[_card(p, r['from_price']) for p, r in zip(props, results)],
        property_id=props[0].pk if total == 1 else None,
    )


def get_property(args, user):
    views = _views()
    property_id = _int(args, 'property_id', 1, 2_147_483_647)
    if property_id is None:
        raise ToolInputError('property_id is required.')
    prop = (
        Property.objects.filter(pk=property_id, is_active=True)
        .prefetch_related('configurations', 'amenities', _latest_progress_prefetch())
        .first()
    )
    if prop is None:
        return ToolResult(data={'error': 'No active development has this id.'})

    units = []
    for c in prop.configurations.all():
        unit = {
            'type': c.type,
            'bedrooms': c.bedrooms,
            'bathrooms': c.bathrooms,
            'available': c.is_available,
            'price': (
                views._format_naira_compact(c.price)
                if c.price and 0 < c.price <= views.PUBLIC_PRICE_MAX else 'Price on request'
            ),
        }
        if c.square_footage and views.PUBLIC_SQM_MIN <= c.square_footage <= views.PUBLIC_SQM_MAX:
            unit['size_sqm'] = c.square_footage
        units.append(unit)

    summary = _summary(prop)
    progress = next(iter(prop.progress_updates.all()), None)
    description = (prop.description or '').strip()
    if len(description) > DESCRIPTION_LIMIT:
        description = description[:DESCRIPTION_LIMIT].rsplit(' ', 1)[0] + '…'

    data = {
        **summary,
        # Exact for staff and clients who unlocked it, general area otherwise.
        'location': get_property_location_data(prop, user)['address'],
        'description': description,
        'units': units,
        'amenities': [a.name for a in prop.amenities.all()][:25],
        'has_brochure': bool(prop.brochure),
    }
    if progress:
        data['construction_progress'] = {
            'stage': progress.get_stage_display(),
            'percent_complete': progress.progress_percentage,
            'updated': progress.update_date.isoformat() if progress.update_date else None,
        }
    if prop.is_top_pick and prop.top_pick_reason:
        data['why_cw_picked_it'] = prop.top_pick_reason
    return ToolResult(data=data, cards=[_card(prop, summary['from_price'])], property_id=prop.pk)


def get_area_overview(args, user):
    views = _views()
    market = _market(args)
    if market is None:
        return ToolResult(data={'areas': [
            {'area': m.slug, 'name': m.label, 'developments': market_properties(m).count()}
            for m in MARKETS
        ]})

    stats = views._market_stats(market_properties(market))
    data = {
        'area': market.slug,
        'name': market.label,
        'developments': stats['count'],
        'unit_types_tracked': stats['unit_count'],
        'lowest_unit_price': stats['min_price_display'],
        'highest_unit_price': stats['max_price_display'],
        'page': reverse('neighbourhood_detail', args=[market.slug]),
    }
    # Same rule as the public pages: no average from a handful of data points.
    if stats['sample_size'] and stats['sample_size'] >= views.MIN_SAMPLE:
        data['average_price_per_sqm'] = stats['avg_psqm_display']
    profile = NeighbourhoodProfile.objects.filter(market_slug=market.slug).prefetch_related('faqs').first()
    if profile:
        if profile.overview:
            data['overview'] = profile.overview[:DESCRIPTION_LIMIT]
        if profile.commentary:
            data['market_commentary'] = profile.commentary[:DESCRIPTION_LIMIT]
        faqs = [{'question': f.question, 'answer': f.answer} for f in profile.faqs.all()[:8]]
        if faqs:
            data['common_questions'] = faqs
    return ToolResult(data=data)


def list_reports(args, user):
    reports = [
        {
            'title': r.title,
            'summary': r.summary,
            'published': r.published_at.isoformat() if r.published_at else None,
        }
        for r in Report.objects.filter(is_published=True)[:12]
    ]
    return ToolResult(data={
        'reports': reports,
        'page': reverse('reports'),
        'note': 'Reports are downloaded from the Reports page after leaving a name and email.',
    })


TOOLS = {
    'search_properties': search_properties,
    'get_property': get_property,
    'get_area_overview': get_area_overview,
    'list_reports': list_reports,
}


def run_tool(name, args, user):
    """Run one tool call. Bad input comes back as an error result for the model
    to correct, never as an exception."""
    handler = TOOLS.get(name)
    if handler is None:
        return ToolResult(data={'error': f"Unknown tool '{name}'."})
    if not isinstance(args, dict):
        return ToolResult(data={'error': 'Arguments must be a JSON object.'})
    try:
        return handler(args, user)
    except ToolInputError as exc:
        return ToolResult(data={'error': str(exc)})
