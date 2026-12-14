"""Serializers for the mobile API.

Output shapes are built here; the rules behind them (what a visitor may see,
how a starting price is picked, how a location is blurred) stay in the
properties and crm apps and are only called from here.
"""
from django.contrib.auth.models import User
from rest_framework import serializers

from crm.models import ActivityLog, EmailLog, FollowUp, Lead, LeadAssignment
from crm.services import crm_role
from properties.location_utils import extract_location, get_property_location_data
from properties.models import (
    Property, PropertyAmenity, PropertyConfiguration, PropertyProgress, Report, UserProfile,
)
from properties.selectors import agent_whatsapp_url, property_whatsapp_url
from properties.views import _property_card_data, format_date_as_quarter, get_user_initials

from .permissions import is_employee


def file_url(request, field_file):
    """Absolute URL of an uploaded file, or None when there isn't one."""
    if not field_file:
        return None
    try:
        url = field_file.url
    except ValueError:
        return None
    return request.build_absolute_uri(url) if request else url


def display_name(user):
    return user.get_full_name() or user.username


# ---------------------------------------------------------------------------
# Account
# ---------------------------------------------------------------------------

class MeSerializer(serializers.ModelSerializer):
    """The signed-in user, with what the app needs to decide which screens to show."""
    full_name = serializers.SerializerMethodField()
    initials = serializers.SerializerMethodField()
    role = serializers.SerializerMethodField()
    is_employee = serializers.SerializerMethodField()
    can_share_properties = serializers.SerializerMethodField()
    phone = serializers.SerializerMethodField()
    photo = serializers.SerializerMethodField()
    is_available = serializers.SerializerMethodField()
    capabilities = serializers.SerializerMethodField()
    staff_profile = serializers.SerializerMethodField()

    class Meta:
        model = User
        fields = [
            'id', 'username', 'email', 'first_name', 'last_name', 'full_name', 'initials',
            'role', 'is_employee', 'can_share_properties', 'phone', 'photo',
            'is_available', 'capabilities', 'date_joined', 'staff_profile',
        ]

    def _profile(self, user):
        return getattr(user, 'profile', None)

    def get_full_name(self, user):
        return display_name(user)

    def get_initials(self, user):
        return get_user_initials(user)

    def get_role(self, user):
        profile = self._profile(user)
        return profile.role if profile else None

    def get_is_employee(self, user):
        return is_employee(user)

    def get_can_share_properties(self, user):
        profile = self._profile(user)
        return bool(profile and profile.can_share_properties)

    def get_phone(self, user):
        profile = self._profile(user)
        return profile.phone if profile else ''

    def get_photo(self, user):
        profile = self._profile(user)
        if not profile:
            return None
        return file_url(self.context.get('request'), profile.avatar or profile.photo)

    def get_is_available(self, user):
        """Agents only: whether they are currently taking new leads."""
        profile = self._profile(user)
        return profile.is_available if profile and profile.role == 'agent' else None

    def get_capabilities(self, user):
        role = crm_role(user)
        return {
            'crm': role is not None,
            'crm_admin': role == 'admin',
            'review_listings': is_employee(user),
        }


    def get_staff_profile(self, user):
        """Staff only: what the public sees about them, and for agents their
        lead figures. None for clients."""
        profile = self._profile(user)
        if not profile or not profile.is_employee:
            return None
        split = AgentDetailSerializer._split
        request = self.context.get('request')
        # The public page only exists once a headshot is uploaded.
        path = f'/agents/{profile.slug}/' if profile.photo and profile.slug else None
        return {
            'job_title': profile.job_title or 'Off-plan Specialist',
            'bio': profile.bio,
            'whatsapp_number': profile.whatsapp_number,
            'years_at_cw': profile.years_at_cw,
            'coverage': split(profile.coverage_locations),
            'specialties': split(profile.property_specialties),
            'public_url': request.build_absolute_uri(path) if request and path else path,
            'lead_stats': {
                'open': profile.current_open_leads,
                'overdue': profile.current_overdue_leads,
                'response_score': profile.response_score,
                'total_assigned': profile.total_leads_assigned,
                'total_won': profile.total_leads_won,
            } if profile.role == 'agent' else None,
        }


class ProfileUpdateSerializer(serializers.Serializer):
    first_name = serializers.CharField(max_length=30, required=False)
    last_name = serializers.CharField(max_length=30, required=False)
    phone = serializers.CharField(max_length=20, required=False, allow_blank=True)
    # Staff only: shown on their public agent page. Job title, coverage and
    # specialties stay with administrators (the last two steer lead assignment).
    whatsapp_number = serializers.CharField(max_length=20, required=False, allow_blank=True)
    bio = serializers.CharField(max_length=2000, required=False, allow_blank=True)


# ---------------------------------------------------------------------------
# Properties
# ---------------------------------------------------------------------------

class ConfigurationSerializer(serializers.ModelSerializer):
    price = serializers.FloatField(allow_null=True)
    # The column is named square_footage, but the synced values are square metres.
    floor_area_sqm = serializers.IntegerField(source='square_footage')

    class Meta:
        model = PropertyConfiguration
        fields = ['id', 'type', 'bedrooms', 'bathrooms', 'floor_area_sqm', 'price', 'is_available']


class AmenitySerializer(serializers.ModelSerializer):
    class Meta:
        model = PropertyAmenity
        fields = ['name', 'description', 'icon']


class ProgressSerializer(serializers.ModelSerializer):
    stage_label = serializers.CharField(source='get_stage_display')
    images = serializers.SerializerMethodField()

    class Meta:
        model = PropertyProgress
        fields = ['id', 'stage', 'stage_label', 'progress_percentage', 'update_date',
                  'description', 'is_latest', 'images']

    def get_images(self, update):
        request = self.context.get('request')
        return [
            {'url': file_url(request, img.image), 'caption': img.caption}
            for img in update.images.all() if img.image
        ]


class PropertyCardSerializer(serializers.ModelSerializer):
    """A listing as it appears in a list or carousel. Expects `configurations`
    and `progress_updates` (latest first) to be prefetched; pass
    context['favorite_ids'] to mark the viewer's saved listings."""
    location = serializers.SerializerMethodField()
    thumbnail = serializers.SerializerMethodField()
    starting_price = serializers.SerializerMethodField()
    starting_price_display = serializers.SerializerMethodField()
    price_per_sqm_display = serializers.SerializerMethodField()
    min_bedrooms = serializers.SerializerMethodField()
    max_bedrooms = serializers.SerializerMethodField()
    stage_label = serializers.SerializerMethodField()
    completion_quarter = serializers.SerializerMethodField()
    is_new = serializers.SerializerMethodField()
    is_favorite = serializers.SerializerMethodField()
    agent = serializers.SerializerMethodField()

    class Meta:
        model = Property
        fields = [
            'id', 'name', 'location', 'thumbnail',
            'starting_price', 'starting_price_display', 'price_per_sqm_display',
            'min_bedrooms', 'max_bedrooms', 'stage_label',
            'completion_date', 'completion_quarter', 'luxury_status',
            'is_new', 'is_featured', 'is_sold_out', 'is_top_pick', 'is_fast_selling',
            'top_pick_reason', 'is_favorite', 'agent',
        ]

    def _card(self, prop):
        card = getattr(prop, '_api_card', None)
        if card is None:
            card = prop._api_card = _property_card_data(prop)
        return card

    def get_location(self, prop):
        return prop.location or extract_location(prop.address)

    def get_thumbnail(self, prop):
        return file_url(self.context.get('request'), prop.thumbnail)

    def get_starting_price(self, prop):
        price = self._card(prop)['starting_price']
        return float(price) if price is not None else None

    def get_starting_price_display(self, prop):
        return self._card(prop)['starting_price_display']

    def get_price_per_sqm_display(self, prop):
        return self._card(prop)['psqm_display']

    def _bedrooms(self, prop):
        return [c.bedrooms for c in prop.configurations.all()]

    def get_min_bedrooms(self, prop):
        return min(self._bedrooms(prop), default=None)

    def get_max_bedrooms(self, prop):
        return max(self._bedrooms(prop), default=None)

    def get_stage_label(self, prop):
        return self._card(prop)['stage_label']

    def get_completion_quarter(self, prop):
        return format_date_as_quarter(prop.completion_date)

    def get_is_new(self, prop):
        return self._card(prop)['is_new']

    def get_is_favorite(self, prop):
        return prop.id in self.context.get('favorite_ids', ())

    def get_agent(self, prop):
        """Who to talk to about the listing: the linked agent profile when
        there is one, otherwise the contact name synced from Airtable."""
        profile = prop.agent if prop.agent_id else None
        if not profile and not prop.contact_name:
            return None
        return {
            'name': prop.contact_name or display_name(profile.user),
            'slug': profile.slug if profile and profile.photo else None,
            'photo': file_url(self.context.get('request'), profile.avatar or profile.photo) if profile else None,
        }

    def to_representation(self, prop):
        data = super().to_representation(prop)
        # Staff-only, and left out of the payload entirely for everyone else.
        request = self.context.get('request')
        if request is not None and is_employee(request.user):
            data['needs_review'] = prop.needs_review
            data['last_reviewed_at'] = prop.last_reviewed_at
        return data


class PropertyDetailSerializer(PropertyCardSerializer):
    """Everything on a listing's own screen. Coordinates and address go through
    get_property_location_data, so a client who hasn't unlocked the listing
    gets the blurred pin and the shortened address, exactly as on the website."""
    images = serializers.SerializerMethodField()
    configurations = ConfigurationSerializer(many=True)
    amenities = AmenitySerializer(many=True)
    progress = serializers.SerializerMethodField()
    brochure = serializers.SerializerMethodField()
    location_detail = serializers.SerializerMethodField()
    contact = serializers.SerializerMethodField()
    web_url = serializers.SerializerMethodField()

    class Meta(PropertyCardSerializer.Meta):
        fields = PropertyCardSerializer.Meta.fields + [
            'description', 'images', 'configurations', 'amenities', 'progress',
            'brochure', 'location_detail', 'contact', 'web_url',
        ]

    def get_images(self, prop):
        request = self.context.get('request')
        return [
            {'url': file_url(request, img.image), 'alt_text': img.alt_text}
            for img in prop.images.all() if img.image
        ]

    def get_progress(self, prop):
        updates = list(prop.progress_updates.all())
        request = self.context.get('request')
        if request is None or not request.user.is_authenticated:
            # The public property page shows only where the build has got to.
            updates = updates[:1]
        return ProgressSerializer(updates, many=True, context=self.context).data

    def get_brochure(self, prop):
        return file_url(self.context.get('request'), prop.brochure)

    def get_location_detail(self, prop):
        request = self.context['request']
        data = get_property_location_data(prop, request.user)
        return {
            'address': data['address'],
            'latitude': data['latitude'],
            'longitude': data['longitude'],
            'is_exact': data['is_exact'],
            'fuzzy_radius_m': data['fuzzy_radius'],
        }

    def _web_url(self, prop):
        return self.context['request'].build_absolute_uri(f'/property/{prop.pk}/')

    def get_web_url(self, prop):
        return self._web_url(prop)

    def get_contact(self, prop):
        price = self._card(prop)['starting_price']
        return {
            'name': prop.contact_name,
            'phone': prop.contact_phone,
            'whatsapp_url': property_whatsapp_url(prop, price, self._web_url(prop)),
        }


class PropertyPinSerializer(serializers.ModelSerializer):
    """A listing on the map: a (possibly blurred) pin plus enough for a callout."""
    thumbnail = serializers.SerializerMethodField()
    starting_price_display = serializers.SerializerMethodField()
    latitude = serializers.SerializerMethodField()
    longitude = serializers.SerializerMethodField()
    is_exact = serializers.SerializerMethodField()
    fuzzy_radius_m = serializers.SerializerMethodField()

    class Meta:
        model = Property
        fields = ['id', 'name', 'location', 'thumbnail', 'starting_price_display',
                  'latitude', 'longitude', 'is_exact', 'fuzzy_radius_m']

    def _loc(self, prop):
        loc = getattr(prop, '_api_loc', None)
        if loc is None:
            loc = prop._api_loc = get_property_location_data(prop, self.context['request'].user)
        return loc

    def get_thumbnail(self, prop):
        return file_url(self.context.get('request'), prop.thumbnail)

    def get_starting_price_display(self, prop):
        return _property_card_data(prop)['starting_price_display']

    def get_latitude(self, prop):
        return self._loc(prop)['latitude']

    def get_longitude(self, prop):
        return self._loc(prop)['longitude']

    def get_is_exact(self, prop):
        return self._loc(prop)['is_exact']

    def get_fuzzy_radius_m(self, prop):
        return self._loc(prop)['fuzzy_radius']


class AgentSerializer(serializers.ModelSerializer):
    """An agent's public profile card (only agents with a photo are public)."""
    name = serializers.SerializerMethodField()
    job_title = serializers.SerializerMethodField()
    photo = serializers.SerializerMethodField()
    avatar = serializers.SerializerMethodField()
    property_count = serializers.SerializerMethodField()

    class Meta:
        model = UserProfile
        fields = ['slug', 'name', 'job_title', 'photo', 'avatar', 'years_at_cw', 'property_count']

    def get_name(self, profile):
        return display_name(profile.user)

    def get_job_title(self, profile):
        return profile.job_title or 'Off-plan Specialist'

    def get_photo(self, profile):
        return file_url(self.context.get('request'), profile.photo)

    def get_avatar(self, profile):
        return file_url(self.context.get('request'), profile.avatar or profile.photo)

    def get_property_count(self, profile):
        count = getattr(profile, 'active_property_count', None)
        return count if count is not None else profile.properties_as_agent.filter(is_active=True).count()


class AgentDetailSerializer(AgentSerializer):
    coverage = serializers.SerializerMethodField()
    specialties = serializers.SerializerMethodField()
    phone = serializers.SerializerMethodField()
    whatsapp_url = serializers.SerializerMethodField()

    class Meta(AgentSerializer.Meta):
        fields = AgentSerializer.Meta.fields + ['bio', 'coverage', 'specialties', 'phone', 'whatsapp_url']

    @staticmethod
    def _split(value):
        return [part.strip() for part in value.split(',') if part.strip()]

    def get_coverage(self, profile):
        return self._split(profile.coverage_locations)

    def get_specialties(self, profile):
        return self._split(profile.property_specialties)

    def get_phone(self, profile):
        return profile.whatsapp_number or profile.phone

    def get_whatsapp_url(self, profile):
        return agent_whatsapp_url(profile, display_name(profile.user))


class ReportSerializer(serializers.ModelSerializer):
    cover = serializers.SerializerMethodField()

    class Meta:
        model = Report
        fields = ['slug', 'title', 'summary', 'cover', 'published_at']

    def get_cover(self, report):
        return file_url(self.context.get('request'), report.cover)


# ---------------------------------------------------------------------------
# CRM
# ---------------------------------------------------------------------------

def _user_ref(user):
    return {'id': user.id, 'name': display_name(user)} if user else None


def current_agent(lead):
    """The lead's current agent, read from the `current_assignments` prefetch
    when the view supplied one."""
    assignments = getattr(lead, 'current_assignments', None)
    if assignments is None:
        assignments = list(lead.assignments.filter(is_current=True).select_related('agent')[:1])
    return assignments[0].agent if assignments else None


class LeadListSerializer(serializers.ModelSerializer):
    full_name = serializers.CharField()
    lead_status_label = serializers.CharField(source='get_lead_status_display')
    followup_status_label = serializers.CharField(source='get_followup_status_display')
    is_overdue = serializers.BooleanField()
    property = serializers.SerializerMethodField()
    agent = serializers.SerializerMethodField()
    source = serializers.SerializerMethodField()

    class Meta:
        model = Lead
        fields = [
            'id', 'full_name', 'first_name', 'last_name', 'email', 'phone',
            'lead_status', 'lead_status_label', 'followup_status', 'followup_status_label',
            'is_overdue', 'sla_deadline', 'is_duplicate', 'property', 'agent', 'source',
            'created_at', 'updated_at',
        ]

    def get_property(self, lead):
        return {
            'id': lead.related_property_id,
            'title': lead.property_title_snapshot,
            'location': lead.property_location_snapshot,
        }

    def get_agent(self, lead):
        return _user_ref(current_agent(lead))

    def get_source(self, lead):
        return lead.source.name if lead.source_id else None


class AssignmentSerializer(serializers.ModelSerializer):
    agent = serializers.SerializerMethodField()
    assigned_by = serializers.SerializerMethodField()
    reason_label = serializers.CharField(source='get_assignment_reason_display')

    class Meta:
        model = LeadAssignment
        fields = ['id', 'agent', 'assigned_by', 'assignment_reason', 'reason_label',
                  'is_current', 'admin_note', 'assigned_at', 'unassigned_at']

    def get_agent(self, assignment):
        return _user_ref(assignment.agent)

    def get_assigned_by(self, assignment):
        return _user_ref(assignment.assigned_by)


class ActivitySerializer(serializers.ModelSerializer):
    actor = serializers.SerializerMethodField()
    event_label = serializers.CharField(source='get_event_type_display')

    class Meta:
        model = ActivityLog
        fields = ['id', 'event_type', 'event_label', 'contact_method', 'old_value',
                  'new_value', 'note', 'is_private', 'actor', 'created_at']

    def get_actor(self, entry):
        return _user_ref(entry.actor)


class FollowUpSerializer(serializers.ModelSerializer):
    agent = serializers.SerializerMethodField()
    type_label = serializers.CharField(source='get_followup_type_display')

    class Meta:
        model = FollowUp
        fields = ['id', 'due_at', 'followup_type', 'type_label', 'status', 'notes',
                  'agent', 'completed_at', 'created_at']

    def get_agent(self, followup):
        return _user_ref(followup.agent)


class EmailLogSerializer(serializers.ModelSerializer):
    class Meta:
        model = EmailLog
        fields = ['id', 'recipient_email', 'recipient_type', 'template_name', 'subject',
                  'status', 'sent_at', 'created_at']


class LeadDetailSerializer(LeadListSerializer):
    assignments = serializers.SerializerMethodField()
    activity = serializers.SerializerMethodField()
    followups = serializers.SerializerMethodField()
    emails = serializers.SerializerMethodField()

    class Meta(LeadListSerializer.Meta):
        fields = LeadListSerializer.Meta.fields + [
            'message', 'property_url_snapshot', 'consent_given',
            'utm_source', 'utm_medium', 'utm_campaign', 'utm_term', 'closed_at',
            'assignments', 'activity', 'followups', 'emails',
        ]

    def get_assignments(self, lead):
        qs = lead.assignments.select_related('agent', 'assigned_by').order_by('-assigned_at')
        return AssignmentSerializer(qs, many=True).data

    def get_activity(self, lead):
        qs = lead.activity_logs.select_related('actor').order_by('-created_at')
        return ActivitySerializer(qs, many=True).data

    def get_followups(self, lead):
        return FollowUpSerializer(lead.followups.select_related('agent').order_by('due_at'), many=True).data

    def get_emails(self, lead):
        return EmailLogSerializer(lead.email_logs.order_by('-created_at'), many=True).data


class WorkloadSerializer(serializers.ModelSerializer):
    """An agent as the admin sees them: load, performance, availability."""
    id = serializers.IntegerField(source='user_id')
    name = serializers.SerializerMethodField()
    email = serializers.EmailField(source='user.email')
    avatar = serializers.SerializerMethodField()

    class Meta:
        model = UserProfile
        fields = ['id', 'name', 'email', 'avatar', 'is_available', 'on_leave_until',
                  'current_open_leads', 'current_overdue_leads', 'response_score',
                  'total_leads_assigned', 'total_leads_won', 'last_assigned_at']

    def get_name(self, profile):
        return display_name(profile.user)

    def get_avatar(self, profile):
        return file_url(self.context.get('request'), profile.avatar or profile.photo)


# What a person can log by hand; the other event types are written by the system.
LOGGABLE_EVENTS = [
    ActivityLog.EventType.CALL_LOGGED,
    ActivityLog.EventType.EMAIL_SENT,
    ActivityLog.EventType.WHATSAPP_LOGGED,
    ActivityLog.EventType.NOTE_ADDED,
    ActivityLog.EventType.FOLLOWUP_COMPLETED,
]


class StatusChangeSerializer(serializers.Serializer):
    status = serializers.ChoiceField(choices=Lead.Status.choices)


class ReassignSerializer(serializers.Serializer):
    agent_id = serializers.IntegerField()
    note = serializers.CharField(required=False, allow_blank=True, default='')


class ActivityCreateSerializer(serializers.Serializer):
    event_type = serializers.ChoiceField(choices=[(e.value, e.label) for e in LOGGABLE_EVENTS])
    contact_method = serializers.ChoiceField(
        choices=ActivityLog.ContactMethod.choices, required=False, allow_blank=True, default='')
    note = serializers.CharField(required=False, allow_blank=True, default='')
    is_private = serializers.BooleanField(required=False, default=False)


class FollowUpCreateSerializer(serializers.Serializer):
    due_at = serializers.DateTimeField()
    followup_type = serializers.ChoiceField(
        choices=FollowUp.FollowUpType.choices, required=False, default=FollowUp.FollowUpType.CALL)
    notes = serializers.CharField(required=False, allow_blank=True, default='')
