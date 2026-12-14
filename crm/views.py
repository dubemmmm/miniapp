import json
import logging

from django.conf import settings
from django.contrib.auth.models import User
from django.core.paginator import Paginator
from django.db.models import F, Q
from django.http import JsonResponse, Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views import View
from django.views.generic import DetailView, ListView, TemplateView

from crm.forms import EnquiryForm, ShortlistForm
from crm.mixins import AdminOnlyMixin, CRMAccessMixin
from crm.activity import log_activity
from crm.models import ActivityLog, ClientActivity, EmailLog, FollowUp, Lead, SLAConfig
from crm.services import (
    ServiceError, can_work_lead, change_lead_status, log_lead_activity, reassign_lead,
    schedule_followup, submit_general_request, submit_property_enquiry,
)
from properties.models import Property, UserProfile

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Enquiry form submission (public endpoint)
# ---------------------------------------------------------------------------

def enquiry_submit(request, property_pk):
    """
    POST-only view. Handles the property enquiry form submission.
    Returns JSON so the frontend Fetch handler can respond in-page.
    """
    if request.method != 'POST':
        return JsonResponse({'error': 'Method not allowed'}, status=405)

    prop = get_object_or_404(Property, pk=property_pk, is_active=True)

    form = EnquiryForm(request.POST)

    # Silent honeypot discard — return success so bots don't know
    if request.POST.get('website'):
        return JsonResponse({'success': True})

    # Basic rate limiting via session counter (lightweight, no extra package needed)
    rate_key = 'enquiry_rate'
    rate_window_key = 'enquiry_rate_window'
    now_ts = timezone.now().timestamp()
    window_start = request.session.get(rate_window_key, now_ts)
    rate_count = request.session.get(rate_key, 0)

    if now_ts - window_start > 600:  # 10-minute window
        request.session[rate_key] = 0
        request.session[rate_window_key] = now_ts
        rate_count = 0

    if rate_count >= 3:
        return JsonResponse(
            {'error': 'Too many submissions. Please wait a few minutes and try again.'},
            status=429
        )

    if not form.is_valid():
        return JsonResponse({'errors': form.errors}, status=400)

    # Dedup, lead creation, assignment and emails: shared with the mobile API.
    submit_property_enquiry(request, prop, form.cleaned_data)

    log_activity(request.user, ClientActivity.Event.ENQUIRY, related_property=prop)
    _increment_rate(request)
    return JsonResponse({'success': True})


def request_shortlist(request):
    """Public POST endpoint for the neighbourhood pages: a curated-shortlist
    request, or details left to download that neighbourhood's guide.

    Runs the same pipeline as a property enquiry (dedup, Lead, activity log,
    agent assignment, confirmation and agent emails) but for a lead that has no
    single property; see crm.services.submit_general_request. Returns JSON for
    the in-page fetch handler.
    """
    if request.method != 'POST':
        return JsonResponse({'error': 'Method not allowed'}, status=405)

    # Silent honeypot discard: report success so bots learn nothing.
    if request.POST.get('website'):
        return JsonResponse({'success': True})

    # Same lightweight session rate limit as the property enquiry form.
    now_ts = timezone.now().timestamp()
    window_start = request.session.get('enquiry_rate_window', now_ts)
    if now_ts - window_start > 600:
        request.session['enquiry_rate'] = 0
        request.session['enquiry_rate_window'] = now_ts
    if request.session.get('enquiry_rate', 0) >= 3:
        return JsonResponse({'error': 'Too many submissions. Please wait a few minutes and try again.'}, status=429)

    form = ShortlistForm(request.POST)
    if not form.is_valid():
        return JsonResponse({'errors': form.errors}, status=400)

    try:
        result = submit_general_request(request, form)
    except ServiceError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status)
    intent, market, profile, report = (result[k] for k in ('intent', 'market', 'profile', 'report'))

    _increment_rate(request)
    response = {'success': True}
    if intent == 'guide':
        response['download_url'] = profile.guide_file.url
        response['title'] = profile.guide_title or f"{market.label} off-plan market guide"
    elif intent == 'report':
        # Unlock every report for the rest of this visit: one form, not one per document.
        request.session['reports_unlocked'] = True
        response['redirect_url'] = f"/reports/?unlocked={report.slug}#reports"
    return JsonResponse(response)


def _increment_rate(request):
    request.session['enquiry_rate'] = request.session.get('enquiry_rate', 0) + 1


# ---------------------------------------------------------------------------
# CRM: Leads List
# ---------------------------------------------------------------------------

class LeadsListView(CRMAccessMixin, TemplateView):
    template_name = 'crm/leads_list.html'

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        user = self.request.user
        profile = getattr(user, 'profile', None)

        qs = Lead.objects.select_related('related_property').prefetch_related('assignments__agent')

        # Agents only see their own leads
        if profile and profile.role == 'agent':
            qs = qs.filter(assignments__agent=user, assignments__is_current=True)

        # Filters
        params = self.request.GET
        if params.get('status'):
            qs = qs.filter(lead_status=params['status'])
        if params.get('followup_status'):
            qs = qs.filter(followup_status=params['followup_status'])
        if params.get('property_id'):
            qs = qs.filter(related_property_id=params['property_id'])
        if params.get('agent_id'):
            qs = qs.filter(assignments__agent_id=params['agent_id'], assignments__is_current=True)
        if params.get('date_from'):
            qs = qs.filter(created_at__date__gte=params['date_from'])
        if params.get('date_to'):
            qs = qs.filter(created_at__date__lte=params['date_to'])
        if params.get('overdue_only') == '1':
            qs = qs.filter(followup_status=Lead.FollowUpStatus.OVERDUE)

        qs = qs.distinct().order_by('-created_at')

        paginator = Paginator(qs, 25)
        page = self.request.GET.get('page', 1)
        leads_page = paginator.get_page(page)

        # Annotate each lead with current agent name. Uses the already-prefetched
        # `.all()` and filters in Python — calling `.filter()` on the related manager
        # here would issue a fresh query per lead instead of reading the prefetch cache.
        for lead in leads_page:
            current = next((a for a in lead.assignments.all() if a.is_current), None)
            lead.current_agent = current.agent if current else None

        # KPI counts (unfiltered, scoped to what the user can see)
        base_qs = Lead.objects.all()
        if profile and profile.role == 'agent':
            base_qs = base_qs.filter(assignments__agent=user, assignments__is_current=True)
        ctx['new_count'] = base_qs.filter(lead_status=Lead.Status.NEW).count()
        ctx['overdue_count'] = base_qs.filter(followup_status=Lead.FollowUpStatus.OVERDUE).count()
        ctx['won_count'] = base_qs.filter(lead_status=Lead.Status.WON).count()

        ctx['leads'] = leads_page
        ctx['paginator'] = paginator
        ctx['properties'] = Property.objects.filter(is_active=True).values('id', 'name')
        ctx['agents'] = UserProfile.objects.filter(role='agent', user__is_active=True).select_related('user')
        ctx['lead_statuses'] = Lead.Status.choices
        ctx['followup_statuses'] = Lead.FollowUpStatus.choices
        ctx['params'] = params
        ctx['is_admin'] = profile and profile.role == 'admin'
        ctx['has_filters'] = any([
            params.get('search'), params.get('status'), params.get('followup_status'),
            params.get('agent_id'), params.get('date_from'), params.get('date_to'),
            params.get('overdue_only'),
        ])
        return ctx


# ---------------------------------------------------------------------------
# CRM: Lead Detail
# ---------------------------------------------------------------------------

class LeadDetailView(CRMAccessMixin, DetailView):
    model = Lead
    template_name = 'crm/lead_detail.html'
    context_object_name = 'lead'

    def get_queryset(self):
        user = self.request.user
        profile = getattr(user, 'profile', None)
        qs = Lead.objects.select_related('related_property')
        if profile and profile.role == 'agent':
            qs = qs.filter(assignments__agent=user, assignments__is_current=True)
        return qs

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        lead = self.object
        profile = getattr(self.request.user, 'profile', None)

        ctx['assignments'] = lead.assignments.select_related('agent', 'assigned_by').order_by('-assigned_at')
        ctx['current_assignment'] = lead.assignments.filter(is_current=True).select_related('agent').first()
        ctx['activity_logs'] = lead.activity_logs.select_related('actor').order_by('-created_at')
        ctx['followups'] = lead.followups.select_related('agent').order_by('due_at')
        ctx['email_logs'] = lead.email_logs.order_by('-created_at')
        ctx['lead_statuses'] = Lead.Status.choices
        ctx['is_admin'] = profile and profile.role == 'admin'
        ctx['agents'] = UserProfile.objects.filter(
            role='agent', user__is_active=True, is_available=True
        ).select_related('user')
        ctx['contact_methods'] = ActivityLog.ContactMethod.choices
        ctx['followup_types'] = FollowUp.FollowUpType.choices
        return ctx


# ---------------------------------------------------------------------------
# CRM: AJAX — Update Lead Status
# ---------------------------------------------------------------------------

class UpdateLeadStatusView(CRMAccessMixin, View):
    def post(self, request, pk):
        lead = get_object_or_404(Lead, pk=pk)

        # Agent can only update their own leads
        if not can_work_lead(request.user, lead):
            return JsonResponse({'error': 'Permission denied'}, status=403)

        try:
            body = json.loads(request.body)
        except json.JSONDecodeError:
            return JsonResponse({'error': 'Invalid JSON'}, status=400)

        new_status = body.get('status')
        try:
            change_lead_status(lead, new_status, request.user)
        except ServiceError as exc:
            return JsonResponse({'error': exc.message}, status=exc.status)

        return JsonResponse({'success': True, 'new_status': new_status})


# ---------------------------------------------------------------------------
# CRM: AJAX — Reassign Lead
# ---------------------------------------------------------------------------

class ReassignLeadView(AdminOnlyMixin, View):
    def post(self, request, pk):
        lead = get_object_or_404(Lead, pk=pk)

        try:
            body = json.loads(request.body)
        except json.JSONDecodeError:
            return JsonResponse({'error': 'Invalid JSON'}, status=400)

        agent_user_id = body.get('agent_id')
        admin_note = body.get('note', '')

        if not agent_user_id:
            return JsonResponse({'error': 'agent_id required'}, status=400)

        new_agent = get_object_or_404(User, pk=agent_user_id, is_active=True)
        reassign_lead(lead, new_agent, request.user, admin_note)

        return JsonResponse({'success': True})


# ---------------------------------------------------------------------------
# CRM: AJAX — Log Activity
# ---------------------------------------------------------------------------

class LogActivityView(CRMAccessMixin, View):
    def post(self, request, pk):
        lead = get_object_or_404(Lead, pk=pk)

        # Agents can only log against their own leads
        if not can_work_lead(request.user, lead):
            return JsonResponse({'error': 'Permission denied'}, status=403)

        try:
            body = json.loads(request.body)
        except json.JSONDecodeError:
            return JsonResponse({'error': 'Invalid JSON'}, status=400)

        try:
            log_lead_activity(
                lead, request.user, body.get('event_type'),
                contact_method=body.get('contact_method', ''),
                note=body.get('note', ''),
                is_private=body.get('is_private', False),
            )
        except ServiceError as exc:
            return JsonResponse({'error': exc.message}, status=exc.status)

        return JsonResponse({'success': True})


# ---------------------------------------------------------------------------
# CRM: AJAX — Add Follow-Up
# ---------------------------------------------------------------------------

class AddFollowUpView(CRMAccessMixin, View):
    def post(self, request, pk):
        lead = get_object_or_404(Lead, pk=pk)

        # Agents can only schedule against their own leads
        if not can_work_lead(request.user, lead):
            return JsonResponse({'error': 'Permission denied'}, status=403)

        try:
            body = json.loads(request.body)
        except json.JSONDecodeError:
            return JsonResponse({'error': 'Invalid JSON'}, status=400)

        due_at_str = body.get('due_at')
        followup_type = body.get('followup_type', FollowUp.FollowUpType.CALL)
        notes = body.get('notes', '')

        if not due_at_str:
            return JsonResponse({'error': 'due_at is required'}, status=400)

        from django.utils.dateparse import parse_datetime
        due_at = parse_datetime(due_at_str)
        if not due_at:
            return JsonResponse({'error': 'Invalid due_at format. Use ISO 8601.'}, status=400)

        followup = schedule_followup(lead, request.user, due_at, followup_type, notes)

        return JsonResponse({'success': True, 'followup_id': str(followup.id)})


# ---------------------------------------------------------------------------
# CRM: Agent Workload View
# ---------------------------------------------------------------------------

class AgentWorkloadView(AdminOnlyMixin, TemplateView):
    template_name = 'crm/agent_workload.html'

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        agents = UserProfile.objects.filter(
            role='agent', user__is_active=True
        ).select_related('user').order_by('-current_open_leads')

        ctx['agents'] = agents
        ctx['is_admin'] = True
        return ctx


# ---------------------------------------------------------------------------
# Client activity: tracking endpoint + staff pages
# ---------------------------------------------------------------------------

def track_property_view(request):
    """POST {property_id}. Called by the portfolio and map when a signed-in
    client opens a property modal (those never hit property_detail_view, so
    the view would otherwise go unrecorded). Always answers 204: the page has
    nothing to do with the result."""
    from django.http import HttpResponse

    if request.method == 'POST' and request.user.is_authenticated:
        try:
            property_id = int(json.loads(request.body or b'{}').get('property_id'))
        except (TypeError, ValueError):
            property_id = None
        prop = Property.objects.filter(pk=property_id, is_active=True).first() if property_id else None
        if prop:
            log_activity(request.user, ClientActivity.Event.PROPERTY_VIEW, related_property=prop)
    return HttpResponse(status=204)


class ClientActivityView(AdminOnlyMixin, TemplateView):
    """Every client account with what they've been doing: last seen, and
    counts of views, saves, enquiries and report downloads (30 days)."""
    template_name = 'crm/client_activity.html'

    def get_context_data(self, **kwargs):
        from datetime import timedelta
        from django.db.models import Count, Max

        ctx = super().get_context_data(**kwargs)
        since = timezone.now() - timedelta(days=30)
        E = ClientActivity.Event
        recent = Q(client_activity__created_at__gte=since)

        clients = (
            User.objects.filter(is_active=True, is_staff=False, profile__is_employee=False)
            .annotate(
                last_seen=Max('client_activity__created_at'),
                views=Count('client_activity', filter=recent & Q(client_activity__event=E.PROPERTY_VIEW)),
                saves=Count('client_activity', filter=recent & Q(client_activity__event=E.FAVORITE)),
                enquiries=Count('client_activity', filter=recent & Q(client_activity__event=E.ENQUIRY)),
                reports=Count('client_activity', filter=recent & Q(client_activity__event=E.REPORT_DOWNLOAD)),
            )
            .order_by(F('last_seen').desc(nulls_last=True), '-date_joined')
        )
        paginator = Paginator(clients, 50)
        ctx['clients'] = paginator.get_page(self.request.GET.get('page'))
        ctx['total_clients'] = paginator.count
        ctx['active_clients'] = ClientActivity.objects.filter(created_at__gte=since).values('user').distinct().count()

        # Which listings clients are actually looking at.
        ctx['top_properties'] = (
            Property.objects.filter(client_activity__created_at__gte=since,
                                    client_activity__event=E.PROPERTY_VIEW)
            .annotate(view_count=Count('client_activity'),
                      viewer_count=Count('client_activity__user', distinct=True))
            .order_by('-view_count')[:10]
        )
        ctx['is_admin'] = True
        return ctx


class ClientActivityDetailView(AdminOnlyMixin, TemplateView):
    """One client's timeline."""
    template_name = 'crm/client_activity_detail.html'

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        client = get_object_or_404(User, pk=kwargs['user_id'], is_staff=False, profile__is_employee=False)
        events = ClientActivity.objects.filter(user=client).select_related('related_property')
        paginator = Paginator(events, 100)
        ctx['client'] = client
        ctx['events'] = paginator.get_page(self.request.GET.get('page'))
        ctx['total_events'] = paginator.count
        ctx['leads'] = Lead.objects.filter(email__iexact=client.email).order_by('-created_at')[:10] if client.email else []
        ctx['is_admin'] = True
        return ctx


# ---------------------------------------------------------------------------
# CRM: Admin Settings
# ---------------------------------------------------------------------------

class CRMSettingsView(AdminOnlyMixin, TemplateView):
    template_name = 'crm/settings.html'

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        sla = SLAConfig.get()
        ctx['sla_config'] = sla
        ctx['agents'] = UserProfile.objects.filter(
            role='agent'
        ).select_related('user').order_by('user__first_name')
        ctx['tab_list'] = [
            ('sla', 'SLA & Dedup'),
            ('weights', 'Assignment Weights'),
            ('agents', 'Agents'),
        ]
        ctx['weight_fields'] = [
            ('w1', 'w1: Open leads (penalise load)', sla.w1_open_leads),
            ('w2', 'w2: Overdue leads (penalise load)', sla.w2_overdue_leads),
            ('w3', 'w3: Response score (reward quality)', sla.w3_response_score),
            ('w4', 'w4: Location match (reward relevance)', sla.w4_location_match),
            ('w5', 'w5: Specialty match (reward relevance)', sla.w5_specialty_match),
        ]
        ctx['is_admin'] = True
        return ctx

    def post(self, request, *args, **kwargs):
        sla_config = SLAConfig.get()
        section = request.POST.get('section')

        if section == 'sla':
            sla_config.first_contact_hours = int(request.POST.get('first_contact_hours', 2))
            sla_config.escalation_overdue_hours = int(request.POST.get('escalation_overdue_hours', 24))
            sla_config.dedup_window_hours = int(request.POST.get('dedup_window_hours', 6))
            sla_config.updated_by = request.user
            sla_config.save()

        elif section == 'weights':
            try:
                sla_config.w1_open_leads = float(request.POST.get('w1', 0.35))
                sla_config.w2_overdue_leads = float(request.POST.get('w2', 0.25))
                sla_config.w3_response_score = float(request.POST.get('w3', 0.20))
                sla_config.w4_location_match = float(request.POST.get('w4', 0.12))
                sla_config.w5_specialty_match = float(request.POST.get('w5', 0.08))
                sla_config.updated_by = request.user
                sla_config.save()
            except (ValueError, TypeError):
                pass

        return redirect('crm:settings')


# ---------------------------------------------------------------------------
# CRM: Toggle Agent Availability (agent self-service)
# ---------------------------------------------------------------------------

class ToggleAvailabilityView(CRMAccessMixin, View):
    def post(self, request):
        profile = getattr(request.user, 'profile', None)
        if not profile or profile.role != 'agent':
            return JsonResponse({'error': 'Permission denied'}, status=403)
        profile.is_available = not profile.is_available
        profile.save(update_fields=['is_available'])
        return JsonResponse({'success': True, 'is_available': profile.is_available})
