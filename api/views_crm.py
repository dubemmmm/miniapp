"""CRM for agents and administrators: leads, their timeline, and workload.

Who may see or change what is decided in crm.services, the same functions the
website's CRM pages call.
"""
from django.contrib.auth.models import User
from django.db.models import Prefetch, Q
from django.http import Http404
from django.shortcuts import get_object_or_404
from django.utils.dateparse import parse_date
from rest_framework import status
from rest_framework.generics import ListAPIView
from rest_framework.response import Response
from rest_framework.views import APIView

from crm.models import Lead, LeadAssignment
from crm.services import (
    ServiceError, can_work_lead, change_lead_status, crm_role, leads_visible_to,
    log_lead_activity, reassign_lead, schedule_followup,
)
from properties.models import UserProfile

from .permissions import IsCRMAdmin, IsCRMUser
from .serializers import (
    ActivityCreateSerializer, ActivitySerializer, FollowUpCreateSerializer, FollowUpSerializer,
    LeadDetailSerializer, LeadListSerializer, ReassignSerializer, StatusChangeSerializer,
    WorkloadSerializer,
)

CURRENT_ASSIGNMENT = Prefetch(
    'assignments',
    queryset=LeadAssignment.objects.filter(is_current=True).select_related('agent'),
    to_attr='current_assignments',
)


def _leads(user):
    return leads_visible_to(user).select_related('related_property', 'source').prefetch_related(CURRENT_ASSIGNMENT)


def _lead_for_write(request, pk):
    """A lead this user may act on, or 404. Agents get a 404 rather than a 403
    for someone else's lead, so the API doesn't confirm that it exists."""
    lead = get_object_or_404(Lead, pk=pk)
    if not can_work_lead(request.user, lead):
        raise Http404
    return lead


def _detail(request, lead):
    lead = _leads(request.user).get(pk=lead.pk)
    return LeadDetailSerializer(lead, context={'request': request}).data


class LeadListView(ListAPIView):
    """Leads, newest first. Agents get their own; admins get all of them.

    Filters: status, followup_status, property_id, agent_id, date_from,
    date_to (YYYY-MM-DD), overdue_only=1, search (name, email, phone, property).
    """
    permission_classes = [IsCRMUser]
    serializer_class = LeadListSerializer

    def get_queryset(self):
        params = self.request.query_params
        qs = _leads(self.request.user)
        if params.get('status'):
            qs = qs.filter(lead_status=params['status'])
        if params.get('followup_status'):
            qs = qs.filter(followup_status=params['followup_status'])
        if params.get('property_id', '').isdigit():
            qs = qs.filter(related_property_id=params['property_id'])
        if params.get('agent_id', '').isdigit():
            qs = qs.filter(assignments__agent_id=params['agent_id'], assignments__is_current=True)
        if params.get('overdue_only') in ('1', 'true'):
            qs = qs.filter(followup_status=Lead.FollowUpStatus.OVERDUE)
        date_from, date_to = _date(params.get('date_from')), _date(params.get('date_to'))
        if date_from:
            qs = qs.filter(created_at__date__gte=date_from)
        if date_to:
            qs = qs.filter(created_at__date__lte=date_to)
        search = (params.get('search') or '').strip()
        if search:
            qs = qs.filter(
                Q(first_name__icontains=search) | Q(last_name__icontains=search)
                | Q(email__icontains=search) | Q(phone__icontains=search)
                | Q(property_title_snapshot__icontains=search)
            )
        return qs.distinct().order_by('-created_at')


def _date(value):
    """A YYYY-MM-DD query value as a date, or None when blank or malformed."""
    try:
        return parse_date(value) if value else None
    except ValueError:
        return None


class LeadSummaryView(APIView):
    """Headline counts for the CRM home screen, scoped to what the user can see."""
    permission_classes = [IsCRMUser]

    def get(self, request):
        leads = leads_visible_to(request.user)
        closed = (Lead.Status.WON, Lead.Status.LOST, Lead.Status.UNRESPONSIVE)
        return Response({
            'new': leads.filter(lead_status=Lead.Status.NEW).count(),
            'open': leads.exclude(lead_status__in=closed).count(),
            'overdue': leads.filter(followup_status=Lead.FollowUpStatus.OVERDUE).count(),
            'won': leads.filter(lead_status=Lead.Status.WON).count(),
        })


class LeadDetailView(APIView):
    permission_classes = [IsCRMUser]

    def get(self, request, pk):
        lead = get_object_or_404(_leads(request.user), pk=pk)
        return Response(LeadDetailSerializer(lead, context={'request': request}).data)


class LeadStatusView(APIView):
    permission_classes = [IsCRMUser]

    def post(self, request, pk):
        lead = _lead_for_write(request, pk)
        serializer = StatusChangeSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            change_lead_status(lead, serializer.validated_data['status'], request.user)
        except ServiceError as exc:
            return Response({'detail': exc.message}, status=exc.status)
        return Response(_detail(request, lead))


class LeadReassignView(APIView):
    permission_classes = [IsCRMAdmin]

    def post(self, request, pk):
        lead = get_object_or_404(Lead, pk=pk)
        serializer = ReassignSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        new_agent = User.objects.filter(
            pk=serializer.validated_data['agent_id'], is_active=True, profile__role='agent',
        ).first()
        if new_agent is None:
            return Response({'errors': {'agent_id': ['Choose an active agent.']}},
                            status=status.HTTP_400_BAD_REQUEST)
        reassign_lead(lead, new_agent, request.user, serializer.validated_data['note'])
        return Response(_detail(request, lead))


class LeadActivityView(APIView):
    """Log a call, email, WhatsApp message or note against a lead."""
    permission_classes = [IsCRMUser]

    def post(self, request, pk):
        lead = _lead_for_write(request, pk)
        serializer = ActivityCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        entry = log_lead_activity(lead, request.user, **serializer.validated_data)
        return Response(ActivitySerializer(entry).data, status=status.HTTP_201_CREATED)


class LeadFollowUpView(APIView):
    permission_classes = [IsCRMUser]

    def post(self, request, pk):
        lead = _lead_for_write(request, pk)
        serializer = FollowUpCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        followup = schedule_followup(lead, request.user, **serializer.validated_data)
        return Response(FollowUpSerializer(followup).data, status=status.HTTP_201_CREATED)


class AgentWorkloadView(APIView):
    """Admin: every agent with their load. Also the list to pick from when reassigning."""
    permission_classes = [IsCRMAdmin]

    def get(self, request):
        agents = (
            UserProfile.objects.filter(role='agent', user__is_active=True)
            .select_related('user').order_by('-current_open_leads')
        )
        return Response(WorkloadSerializer(agents, many=True, context={'request': request}).data)


class AvailabilityView(APIView):
    """Agent: go online or offline for new lead assignment. Send {"is_available": true|false}."""
    permission_classes = [IsCRMUser]

    def put(self, request):
        if crm_role(request.user) != 'agent':
            return Response({'detail': 'Only agents have an availability setting.'},
                            status=status.HTTP_403_FORBIDDEN)
        value = request.data.get('is_available')
        if not isinstance(value, bool):
            return Response({'errors': {'is_available': ['Send true or false.']}},
                            status=status.HTTP_400_BAD_REQUEST)
        profile = request.user.profile
        profile.is_available = value
        profile.save(update_fields=['is_available'])
        return Response({'is_available': profile.is_available})
