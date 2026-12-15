"""Neighbourhood pages and neighbourhood comparisons for the app.

Every figure and sentence comes from the functions behind the website's own
pages (properties/views.py), so the app and the site always agree."""
from django.db.models import prefetch_related_objects
from django.http import Http404
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from properties.location_utils import TRACKED_LOCATION_SLUGS, pair_slug, parse_pair_slug
from properties.markets import market_from_slug
from properties.views import (
    _card_queryset, comparison_options, comparison_pairs,
    neighbourhood_comparison, neighbourhood_index_items, neighbourhood_market_data,
    neighbourhood_visitor_preview,
)

from .serializers import PropertyCardSerializer, file_url
from .views_properties import card_context

# Signed-in users get this many listings on a neighbourhood page (the website's page size).
LISTING_PAGE = 24

STAT_FIELDS = ('count', 'avg_psqm_display', 'sample_size', 'unit_count', 'min_price_display', 'max_price_display')


def _stats(stats):
    return {field: stats[field] for field in STAT_FIELDS}


def _image(request, prop):
    return file_url(request, prop.thumbnail) if prop else None


def _cards(request, props):
    props = list(props)
    prefetch_related_objects(props, 'agent__user')
    return PropertyCardSerializer(props, many=True, context=card_context(request)).data


class NeighbourhoodListView(APIView):
    """Every market with enough tracked projects: broad areas, then sub-markets."""
    permission_classes = [AllowAny]

    def get(self, request):
        def item(entry):
            market = entry['market']
            return {
                'slug': market.slug, 'label': market.label, 'kind': market.kind,
                'parent_label': entry['parent_label'],
                'count': entry['stats']['count'],
                'avg_psqm_display': entry['stats']['avg_psqm_display'],
                'image': _image(request, entry['rep_property']),
            }

        areas, subs = neighbourhood_index_items()
        return Response({'areas': [item(e) for e in areas], 'subs': [item(e) for e in subs]})


class NeighbourhoodDetailView(APIView):
    """One market's page. Visitors get the selected projects and a short
    preview of the rest; signed-in users get the newest listings."""
    permission_classes = [AllowAny]

    def get(self, request, slug):
        market = market_from_slug(slug)
        if market is None:
            raise Http404('Unknown neighbourhood')

        data = neighbourhood_market_data(market)
        listing_qs = _card_queryset(data['props']).order_by('-created_at')
        if request.user.is_authenticated:
            listings = list(listing_qs[:LISTING_PAGE])
            remaining = max(listing_qs.count() - len(listings), 0)
        else:
            selected = data['selected']
            preview, remaining = neighbourhood_visitor_preview(listing_qs, selected)
            listings = [card['property'] for card in selected + preview]

        insights = data['insights']
        return Response({
            'slug': market.slug,
            'label': market.label,
            'kind': market.kind,
            'parent': ({'slug': market.parent, 'label': market_from_slug(market.parent).label}
                       if market.parent and market_from_slug(market.parent) else None),
            # Too few projects for the figures to mean much.
            'limited': data['limited'],
            'image': _image(request, data['rep_property']),
            'stats': _stats(data['stats']),
            'insights': {
                key: insights[key] for key in (
                    'total_units', 'available_units', 'typical', 'avg_size', 'unit_mix',
                    'pipeline', 'pipeline_max', 'dated_count', 'undated_count', 'stages',
                )
            },
            'overview': data['overview'],
            'commentary': data['editorial_commentary'],
            'points': data['commentary_points'],
            'faqs': [{'question': question, 'answer': answer} for question, answer in data['faqs']],
            # The file comes from POST /requests/ with intent=guide, as on the site.
            'guide': data['guide'],
            'nearby': [
                {
                    'slug': row['market'].slug, 'label': row['market'].label, 'count': row['count'],
                    'avg_psqm_display': row['avg'], 'sample_size': row['sample'],
                    # How much dearer (+) or cheaper (-) than this market, in percent.
                    'delta': row['delta'], 'compare_slug': row['compare_slug'],
                }
                for row in data['nearby']
            ],
            'compare_links': data['compare_links'],
            'listings': _cards(request, listings),
            # Visitors: how many more sit behind sign-in. Signed in: how many more the portfolio holds.
            'remaining': remaining,
        })


class ComparisonListView(APIView):
    """The neighbourhoods that can be compared, and every pairing of them."""
    permission_classes = [AllowAny]

    def get(self, request):
        return Response({
            'options': comparison_options(),
            'pairs': [
                {
                    'slug': pair['slug'],
                    'a': {**pair['a'], 'avg_psqm_display': pair['a_psqm']},
                    'b': {**pair['b'], 'avg_psqm_display': pair['b_psqm']},
                }
                for pair in comparison_pairs()
            ],
        })


class ComparisonDetailView(APIView):
    """Two neighbourhoods side by side. Either order of the pair is accepted."""
    permission_classes = [AllowAny]

    def get(self, request, pair):
        parsed = parse_pair_slug(pair)
        if not parsed or parsed[0] == parsed[1] or not all(slug in TRACKED_LOCATION_SLUGS for slug in parsed):
            raise Http404('Unknown comparison')
        # One canonical order per pair, the same as the website's URL.
        slug_a, slug_b = parse_pair_slug(pair_slug(*parsed))
        comparison = neighbourhood_comparison(slug_a, slug_b)
        top = comparison['max_psqm']

        def side(entry):
            average = entry['stats']['avg_psqm']
            return {
                'slug': entry['slug'], 'label': entry['label'],
                'image': request.build_absolute_uri(entry['image_url']) if entry['image_url'] else None,
                'stats': _stats(entry['stats']),
                'launches': entry['launches'],
                # This side's average as a share of the dearer side's, for drawing bars.
                'psqm_share': round(float(average) / float(top), 3) if average and top else None,
                'latest': _cards(request, [card['property'] for card in entry['latest']]),
            }

        return Response({
            'slug': pair_slug(slug_a, slug_b),
            'a': side(comparison['a']),
            'b': side(comparison['b']),
            'rows': [{'label': row['label'], 'a': str(row['a']), 'b': str(row['b']), 'bars': row.get('bars', False)}
                     for row in comparison['rows']],
            'takeaways': comparison['takeaways'],
            'caveat': comparison['caveat'],
            'other_pairs': comparison['other_pairs'],
        })
