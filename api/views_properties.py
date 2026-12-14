"""Listings, favourites, enquiries, agents and reports for the app."""
from django.db.models import Count, Max, Min, Prefetch, Q, prefetch_related_objects
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import status
from rest_framework.generics import ListAPIView
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from crm.activity import log_activity
from crm.forms import BEDROOM_CHOICES, BUDGET_CHOICES, EnquiryForm, ShortlistForm
from crm.models import ActivityLog, ClientActivity, FollowUp, Lead, LeadSource
from crm.services import ServiceError, submit_general_request, submit_property_enquiry
from properties.location_utils import LOCATION_CHOICES, get_property_location_data
from properties.markets import qualifying_markets
from properties.models import (
    Property, PropertyConfiguration, PropertyFavorite, PropertyProgress, Report, UserProfile,
)
from properties.selectors import filter_properties
from properties.views import (
    PUBLIC_PRICE_MAX, _card_queryset, _citywide_psqm, _curated_sections, _district_overview,
    _format_naira_compact, _foundation_properties, _hero_property, _prefer_classified,
    _priciest_district,
)

from .permissions import IsEmployee
from .serializers import (
    LOGGABLE_EVENTS, AgentDetailSerializer, AgentSerializer, PropertyCardSerializer,
    PropertyDetailSerializer, PropertyPinSerializer, ReportSerializer, file_url,
)

LATEST_PROGRESS = Prefetch('progress_updates', queryset=PropertyProgress.objects.filter(is_latest=True))
CARD_PREFETCHES = ('configurations', LATEST_PROGRESS, 'agent__user')

ORDERINGS = {
    'newest': ('-created_at',),
    'oldest': ('created_at',),
    'name': ('name',),
    'completion': ('completion_date', '-created_at'),
}


def active_cards():
    return Property.objects.filter(is_active=True).prefetch_related(*CARD_PREFETCHES)


def favorite_ids(user):
    if not user.is_authenticated:
        return set()
    return set(PropertyFavorite.objects.filter(user=user).values_list('property_id', flat=True))


def card_context(request):
    return {'request': request, 'favorite_ids': favorite_ids(request.user)}


def public_agents():
    """Staff with a photo: the same rule as the website's /agents/ directory."""
    return (
        UserProfile.objects.filter(is_employee=True)
        .exclude(photo='').exclude(photo__isnull=True)
        .select_related('user')
        .annotate(active_property_count=Count(
            'properties_as_agent', filter=Q(properties_as_agent__is_active=True)))
        .order_by('user__first_name')
    )


class HomeView(APIView):
    """The app's opening screen: the public homepage's sections as data."""
    permission_classes = [AllowAny]

    def get(self, request):
        active = Property.objects.filter(is_active=True)
        sections = _curated_sections()
        rows = {
            'top_picks': [card['property'] for card in sections['top_picks']],
            'sold_out': [card['property'] for card in sections['sold_out']],
            'completed': [card['property'] for card in sections['completed']],
            'recent': _prefer_classified(_card_queryset(active), 8),
            'new_launches': _prefer_classified(_card_queryset(_foundation_properties()), 4),
        }
        featured = (
            active.filter(is_featured=True).prefetch_related('configurations', LATEST_PROGRESS).first()
        )
        everything = [prop for row in rows.values() for prop in row] + ([featured] if featured else [])
        prefetch_related_objects(everything, 'agent__user')

        context = card_context(request)
        overview = _district_overview(active)
        districts = [
            {
                'label': d['label'], 'value': d['value'], 'slug': d['slug'], 'count': d['count'],
                'avg_price_per_sqm_display': d['avg_psqm_display'],
                'image': request.build_absolute_uri(d['image_url']) if d['image_url'] else None,
            }
            for d in overview[:5]
        ]
        hero = _hero_property(active)
        priciest = _priciest_district(overview)
        return Response({
            'stats': {
                'total_developments': active.count(),
                'total_units': PropertyConfiguration.objects.filter(property__is_active=True).count(),
                'district_count': active.exclude(location='').exclude(location='Others')
                                        .values('location').distinct().count(),
                'avg_price_per_sqm_display': _format_naira_compact(_citywide_psqm()['avg_psqm']),
                'launch_count': _foundation_properties().count(),
            },
            # The photo behind the landing screen's headline, as on the website.
            'hero': {
                'id': hero.pk, 'name': hero.name, 'location': hero.get_location_display(),
                'image': file_url(request, hero.thumbnail),
            } if hero else None,
            'priciest_district': {
                'label': priciest['label'], 'avg_price_per_sqm_display': priciest['avg_psqm_display'],
            } if priciest else None,
            'featured': PropertyCardSerializer(featured, context=context).data if featured else None,
            **{name: PropertyCardSerializer(props, many=True, context=context).data
               for name, props in rows.items()},
            'districts': districts,
            'agents': AgentSerializer(public_agents()[:4], many=True, context={'request': request}).data,
        })


class PropertyListView(ListAPIView):
    """The full portfolio. Signed-in users only, like /portfolio/ on the site.

    Filters: search, luxury_status, min_price, max_price, min_bedrooms,
    max_bedrooms, min_bathrooms, max_bathrooms, min_square_footage,
    max_square_footage, completion_quarter + completion_year (the website's
    own), plus location, top_pick, sold_out, fast_selling, agent (slug) and
    ordering (newest | oldest | name | completion).
    """
    serializer_class = PropertyCardSerializer

    def get_queryset(self):
        params = self.request.query_params
        qs = filter_properties(active_cards(), params)
        if params.get('location'):
            qs = qs.filter(location=params['location'])
        for param, field in (('top_pick', 'is_top_pick'), ('sold_out', 'is_sold_out'),
                             ('fast_selling', 'is_fast_selling')):
            if params.get(param) in ('1', 'true'):
                qs = qs.filter(**{field: True})
        if params.get('agent'):
            qs = qs.filter(agent__slug=params['agent'])
        ordering = ORDERINGS.get(params.get('ordering'), ORDERINGS['newest'])
        return qs.distinct().order_by(*ordering)

    def get_serializer_context(self):
        return {**super().get_serializer_context(), 'favorite_ids': favorite_ids(self.request.user)}


class PropertyMapView(APIView):
    """Every active listing as a map pin. A client sees a blurred pin until
    they unlock the listing; staff always see the real one."""

    def get(self, request):
        props = (
            Property.objects.filter(is_active=True, latitude__isnull=False, longitude__isnull=False)
            .prefetch_related('configurations', LATEST_PROGRESS)
        )
        return Response(PropertyPinSerializer(props, many=True, context={'request': request}).data)


class PropertyDetailView(APIView):
    """One listing. Public, like its page on the website."""
    permission_classes = [AllowAny]

    def get(self, request, pk):
        prop = get_object_or_404(
            Property.objects.prefetch_related(
                'images', 'configurations', 'amenities', 'agent__user',
                Prefetch('progress_updates',
                         queryset=PropertyProgress.objects.order_by('-is_latest', '-update_date')),
                'progress_updates__images',
            ),
            pk=pk, is_active=True,
        )
        log_activity(request.user, ClientActivity.Event.PROPERTY_VIEW, related_property=prop)
        return Response(PropertyDetailSerializer(prop, context=card_context(request)).data)


class FavoriteView(APIView):
    """PUT saves a listing, DELETE removes it. Both are safe to repeat."""

    def put(self, request, pk):
        prop = get_object_or_404(Property, pk=pk, is_active=True)
        _, created = PropertyFavorite.objects.get_or_create(user=request.user, property=prop)
        if created:
            log_activity(request.user, ClientActivity.Event.FAVORITE, related_property=prop)
        return Response({'property_id': prop.pk, 'is_favorite': True})

    def delete(self, request, pk):
        PropertyFavorite.objects.filter(user=request.user, property_id=pk).delete()
        return Response({'property_id': pk, 'is_favorite': False})


class FavoriteListView(ListAPIView):
    """The viewer's saved listings, most recently saved first."""
    serializer_class = PropertyCardSerializer

    def get_queryset(self):
        return (
            active_cards()
            .filter(favourited_by__user=self.request.user)
            .order_by('-favourited_by__created_at')
        )

    def get_serializer_context(self):
        return {**super().get_serializer_context(), 'favorite_ids': favorite_ids(self.request.user)}


class UnlockLocationView(APIView):
    """Reveal a listing's exact address and pin to this client (staff already see them)."""

    def post(self, request, pk):
        prop = get_object_or_404(Property, pk=pk, is_active=True)
        profile, _ = UserProfile.objects.get_or_create(user=request.user)
        profile.unlock_property(prop)
        data = get_property_location_data(prop, request.user)
        return Response({
            'address': data['address'], 'latitude': data['latitude'], 'longitude': data['longitude'],
            'is_exact': data['is_exact'], 'fuzzy_radius_m': data['fuzzy_radius'],
        })


def _form_errors(form):
    return {field: [str(e) for e in errors] for field, errors in form.errors.items()}


def _with_account_details(request, data):
    """A signed-in user needn't retype who they are: blank contact fields are
    filled from their account."""
    data = {key: value for key, value in data.items()}
    user = request.user
    if user.is_authenticated:
        profile = getattr(user, 'profile', None)
        defaults = {
            'first_name': user.first_name, 'last_name': user.last_name,
            'email': user.email, 'phone': profile.phone if profile else '',
        }
        for field, value in defaults.items():
            if not data.get(field):
                data[field] = value
    return data


def _app_source():
    source, _ = LeadSource.objects.get_or_create(slug='mobile-app', defaults={'name': 'Mobile app'})
    return source


class EnquiryView(APIView):
    """Enquire about a listing. Runs the website's pipeline: dedup, lead,
    agent assignment, confirmation to the visitor and notification to the agent."""
    permission_classes = [AllowAny]
    throttle_scope = 'enquiry'

    def post(self, request, pk):
        prop = get_object_or_404(Property, pk=pk, is_active=True)
        form = EnquiryForm(_with_account_details(request, request.data))
        if not form.is_valid():
            return Response({'errors': _form_errors(form)}, status=status.HTTP_400_BAD_REQUEST)
        submit_property_enquiry(
            request, prop, form.cleaned_data, source=_app_source(),
            created_note=f"Lead created from the mobile app for {prop.name}",
        )
        log_activity(request.user, ClientActivity.Event.ENQUIRY, related_property=prop)
        return Response({'success': True}, status=status.HTTP_201_CREATED)


class GeneralRequestView(APIView):
    """A request that isn't about one listing. `intent` is one of: access (ask
    for a client account), shortlist, guide (both need `market`), report (needs
    `report`, a slug). Guide and report requests answer with the download link."""
    permission_classes = [AllowAny]
    throttle_scope = 'enquiry'

    def post(self, request):
        form = ShortlistForm(_with_account_details(request, request.data))
        if not form.is_valid():
            return Response({'errors': _form_errors(form)}, status=status.HTTP_400_BAD_REQUEST)
        try:
            result = submit_general_request(request, form)
        except ServiceError as exc:
            return Response({'detail': exc.message}, status=exc.status)

        body = {'success': True}
        if result['intent'] == 'guide':
            profile, market = result['profile'], result['market']
            body['download_url'] = file_url(request, profile.guide_file)
            body['title'] = profile.guide_title or f"{market.label} off-plan market guide"
        elif result['intent'] == 'report':
            body['download_url'] = file_url(request, result['report'].file)
            body['title'] = result['report'].title
        return Response(body, status=status.HTTP_201_CREATED)


class MarkReviewedView(APIView):
    """Staff: confirm a listing's details are current (resets the 90-day review clock)."""
    permission_classes = [IsEmployee]

    def post(self, request, pk):
        prop = get_object_or_404(Property, pk=pk, is_active=True)
        prop.last_reviewed_at = timezone.now()
        prop.reviewed_by = request.user
        prop.save(update_fields=['last_reviewed_at', 'reviewed_by'])
        return Response({
            'property_id': prop.pk,
            'last_reviewed_at': prop.last_reviewed_at,
            'reviewed_by': request.user.get_full_name() or request.user.username,
        })


class FeaturedView(APIView):
    """Staff: pin a listing as the one featured listing (PUT) or unpin it (DELETE)."""
    permission_classes = [IsEmployee]

    def _set(self, pk, featured):
        prop = get_object_or_404(Property, pk=pk, is_active=True)
        previous = Property.objects.filter(is_featured=True).exclude(pk=prop.pk).first() if featured else None
        prop.is_featured = featured
        prop.save(update_fields=['is_featured'])  # Property.save() unpins the previous one
        return Response({
            'property_id': prop.pk, 'is_featured': prop.is_featured,
            'previous_featured_id': previous.pk if previous else None,
        })

    def put(self, request, pk):
        return self._set(pk, True)

    def delete(self, request, pk):
        return self._set(pk, False)


class AgentListView(APIView):
    permission_classes = [AllowAny]

    def get(self, request):
        return Response(AgentSerializer(public_agents(), many=True, context={'request': request}).data)


class AgentDetailView(APIView):
    permission_classes = [AllowAny]

    def get(self, request, slug):
        profile = get_object_or_404(public_agents(), slug=slug)
        listings = (
            _card_queryset(Property.objects.filter(agent=profile, is_active=True))
            .prefetch_related('agent__user').order_by('-created_at')
        )
        data = AgentDetailSerializer(profile, context={'request': request}).data
        data['listings'] = PropertyCardSerializer(listings, many=True, context=card_context(request)).data
        return Response(data)


class ReportListView(APIView):
    """Published market reports. Anyone can see the list; the file itself comes
    from ReportDownloadView (signed in) or a `report` request (not signed in)."""
    permission_classes = [AllowAny]

    def get(self, request):
        reports = Report.objects.filter(is_published=True)
        return Response(ReportSerializer(reports, many=True, context={'request': request}).data)


class ReportDownloadView(APIView):
    def get(self, request, slug):
        report = get_object_or_404(Report, slug=slug, is_published=True)
        log_activity(request.user, ClientActivity.Event.REPORT_DOWNLOAD, detail=report.title)
        return Response({'title': report.title, 'download_url': file_url(request, report.file)})


def _choices(choices):
    return [{'value': value, 'label': label} for value, label in choices if value != '']


class MetaView(APIView):
    """Option lists and filter ranges, so the app hardcodes none of them."""
    permission_classes = [AllowAny]

    def get(self, request):
        configs = PropertyConfiguration.objects.filter(
            is_available=True, property__is_active=True, price__gt=0, price__lte=PUBLIC_PRICE_MAX)
        ranges = configs.aggregate(
            min_price=Min('price'), max_price=Max('price'),
            min_bedrooms=Min('bedrooms'), max_bedrooms=Max('bedrooms'),
        )
        dates = (
            Property.objects.filter(is_active=True, completion_date__isnull=False)
            .values_list('completion_date', flat=True).distinct()
        )
        quarters = sorted({(d.year, (d.month - 1) // 3 + 1) for d in dates})
        in_use = set(Property.objects.filter(is_active=True).values_list('location', flat=True))
        return Response({
            'locations': _choices((v, l) for v, l in LOCATION_CHOICES if v in in_use),
            'markets': [{'slug': m.slug, 'label': m.label} for m in qualifying_markets()],
            'luxury_statuses': _choices(Property.LUXURY_CHOICES),
            'price_range': {
                'min': float(ranges['min_price']) if ranges['min_price'] is not None else None,
                'max': float(ranges['max_price']) if ranges['max_price'] is not None else None,
                'min_display': _format_naira_compact(ranges['min_price']),
                'max_display': _format_naira_compact(ranges['max_price']),
            },
            'bedroom_range': {'min': ranges['min_bedrooms'], 'max': ranges['max_bedrooms']},
            'completion_quarters': [
                {'quarter': q, 'year': y, 'label': f"Q{q} {y}"} for y, q in quarters
            ],
            'budgets': _choices(BUDGET_CHOICES),
            'bedroom_options': _choices(BEDROOM_CHOICES),
            'crm': {
                'lead_statuses': _choices(Lead.Status.choices),
                'followup_statuses': _choices(Lead.FollowUpStatus.choices),
                'activity_types': _choices((e.value, e.label) for e in LOGGABLE_EVENTS),
                'contact_methods': _choices(ActivityLog.ContactMethod.choices),
                'followup_types': _choices(FollowUp.FollowUpType.choices),
            },
        })
