"""Lead creation shared by the public forms and the chat hand-off."""
import logging

from django.db import transaction
from django.utils import timezone

from crm.assignment import assign_agent
from crm.models import ActivityLog, Lead, LeadAssignment
from crm.utils import compute_sla_deadline
from properties.models import UserProfile

logger = logging.getLogger(__name__)


def safe_enqueue(task, *args, countdown=None):
    """Best-effort Celery enqueue for fire-and-forget side effects.

    Email/notification tasks are dispatched from ``transaction.on_commit`` after
    the DB write is already committed. If the broker (Redis) is unreachable we
    must not let that turn a successful enquiry into a 500 — log a warning and
    move on. Run a Celery worker against a live broker to actually deliver these.

    Pass countdown (seconds) to delay execution, e.g. for the invitation-code
    email that should land a few minutes after the access-request confirmation.
    """
    try:
        if countdown:
            task.apply_async(args=args, countdown=countdown)
        else:
            task.delay(*args)
    except Exception:
        logger.warning(
            "Could not enqueue Celery task %s (broker unavailable?); the DB "
            "change is committed but this async side effect was skipped.",
            getattr(task, 'name', repr(task)),
            exc_info=True,
        )


def create_and_assign_lead(*, request, sla_config, created_note, **lead_fields):
    """Create a Lead, assign it and queue the visitor and agent emails.

    `lead_fields` are Lead columns (related_property, the three snapshots,
    visitor details, message, source, ip_address_hash, consent_given). Status,
    SLA deadline and UTM values are filled in here. Runs in one transaction and
    returns the lead; the emails go out once it commits.
    """
    from crm.tasks import send_agent_notification, send_visitor_confirmation

    with transaction.atomic():
        lead = Lead.objects.create(
            sla_deadline=compute_sla_deadline(timezone.now(), sla_config),
            lead_status=Lead.Status.NEW,
            followup_status=Lead.FollowUpStatus.NOT_STARTED,
            utm_source=request.session.get('utm_source', ''),
            utm_medium=request.session.get('utm_medium', ''),
            utm_campaign=request.session.get('utm_campaign', ''),
            utm_term=request.session.get('utm_term', ''),
            **lead_fields,
        )
        ActivityLog.objects.create(
            lead=lead, actor=None,
            event_type=ActivityLog.EventType.LEAD_CREATED,
            note=created_note,
        )
        # Row-locks the available agents, so it has to stay inside the transaction.
        agent_profile, score_snapshot, reason = assign_agent(lead)
        agent_user = agent_profile.user if agent_profile else None
        LeadAssignment.objects.create(
            lead=lead, agent=agent_user, assigned_by=None,
            assignment_reason=reason, score_snapshot=score_snapshot, is_current=True,
        )
        if agent_profile:
            UserProfile.objects.filter(pk=agent_profile.pk).update(
                current_open_leads=agent_profile.current_open_leads + 1,
                total_leads_assigned=agent_profile.total_leads_assigned + 1,
                last_assigned_at=timezone.now(),
            )
        ActivityLog.objects.create(
            lead=lead, actor=None,
            event_type=ActivityLog.EventType.AGENT_ASSIGNED,
            new_value=agent_user.get_full_name() if agent_user else 'Unassigned',
            note=f"Agent assigned via {reason}",
        )
        lead_id = str(lead.id)
        transaction.on_commit(lambda: safe_enqueue(send_visitor_confirmation, lead_id))
        transaction.on_commit(lambda: safe_enqueue(send_agent_notification, lead_id))
    return lead


# ---------------------------------------------------------------------------
# Shared by the website views (crm/views.py) and the mobile API (api/).
# Each function holds one business rule so the two can never drift apart.
# ---------------------------------------------------------------------------

class ServiceError(Exception):
    """A request that is well-formed but cannot be carried out."""

    def __init__(self, message, status=400):
        super().__init__(message)
        self.message = message
        self.status = status


def crm_role(user):
    """'admin', 'agent' or None for anyone without CRM access."""
    profile = getattr(user, 'profile', None) if user.is_authenticated else None
    return profile.role if profile and profile.role in ('admin', 'agent') else None


def leads_visible_to(user, queryset=None):
    """Admins see every lead; agents only the ones currently assigned to them."""
    qs = Lead.objects.all() if queryset is None else queryset
    if crm_role(user) == 'agent':
        qs = qs.filter(assignments__agent=user, assignments__is_current=True)
    return qs


def can_work_lead(user, lead):
    """Whether this CRM user may change or log against this lead."""
    if crm_role(user) == 'agent':
        return lead.assignments.filter(agent=user, is_current=True).exists()
    return True


def _hash_ip(request):
    import hashlib
    from crm.utils import get_client_ip
    return hashlib.sha256(get_client_ip(request).encode()).hexdigest()


def submit_property_enquiry(request, prop, data, *, source=None, created_note=None):
    """Turn a validated enquiry (EnquiryForm.cleaned_data) about one property
    into a lead. A repeat from the same email inside the dedup window is stored
    as a duplicate and only re-sends the confirmation. Returns the live lead."""
    from datetime import timedelta
    from crm.models import SLAConfig
    from crm.tasks import send_visitor_confirmation

    ip_hash = _hash_ip(request)
    sla_config = SLAConfig.get()
    cutoff = timezone.now() - timedelta(hours=sla_config.dedup_window_hours)
    existing = Lead.objects.filter(
        email=data['email'], related_property=prop,
        is_duplicate=False, created_at__gte=cutoff,
    ).first()

    if existing:
        Lead.objects.create(
            related_property=prop,
            property_title_snapshot=existing.property_title_snapshot,
            property_location_snapshot=existing.property_location_snapshot,
            property_url_snapshot=existing.property_url_snapshot,
            first_name=data['first_name'], last_name=data['last_name'],
            email=data['email'], phone=data.get('phone', ''), message=data['message'],
            ip_address_hash=ip_hash, is_duplicate=True, duplicate_of=existing,
            sla_deadline=existing.sla_deadline, consent_given=data.get('consent', False),
            lead_status=Lead.Status.NEW, followup_status=Lead.FollowUpStatus.NOT_STARTED,
        )
        existing_id = str(existing.id)
        transaction.on_commit(lambda: safe_enqueue(send_visitor_confirmation, existing_id))
        return existing

    try:
        prop_url = request.build_absolute_uri(f'/property/{prop.pk}/')
    except Exception:
        prop_url = ''
    fields = {'source': source} if source is not None else {}
    return create_and_assign_lead(
        request=request, sla_config=sla_config,
        created_note=created_note or f"Lead created from property detail page for {prop.name}",
        related_property=prop,
        property_title_snapshot=prop.name,
        property_location_snapshot=prop.address,
        property_url_snapshot=prop_url,
        first_name=data['first_name'], last_name=data['last_name'],
        email=data['email'], phone=data.get('phone', ''), message=data['message'],
        ip_address_hash=ip_hash, consent_given=data.get('consent', False),
        **fields,
    )


SHORTLIST_SOURCES = {
    'shortlist': ('neighbourhood-shortlist', 'Neighbourhood page: curated shortlist'),
    'guide': ('guide-download', 'Neighbourhood page: guide download'),
    'access': ('access-request', 'Private access request'),
    'report': ('report-download', 'Reports page: report download'),
}


def submit_general_request(request, form):
    """Lead for a request that has no single property: a curated shortlist, a
    neighbourhood guide, private access, or a report download (a valid
    crm.forms.ShortlistForm). Same pipeline as a property enquiry; the market
    is carried in the location snapshot so agent coverage matching still works.

    Returns what the caller needs to answer with: {'intent', 'market',
    'profile', 'report'} (the last three may be None). Raises ServiceError when
    the thing asked for does not exist.
    """
    from datetime import timedelta
    from crm.models import LeadSource, SLAConfig
    from properties.markets import market_from_slug
    from properties.models import NeighbourhoodProfile

    data = form.cleaned_data
    market = market_from_slug(data['market']) if data.get('market') else None
    intent = data['intent']
    profile = report = None
    if intent == 'guide':
        profile = NeighbourhoodProfile.objects.filter(market_slug=market.slug).first()
        if not (profile and profile.guide_file):
            raise ServiceError('This guide is not available yet.', status=404)
        title = f"the {market.label} market guide"
    elif intent == 'access':
        title = 'private access'
    elif intent == 'report':
        report = form.report_obj
        market = None  # a report isn't tied to one neighbourhood
        title = f"the report: {report.title}"[:200]
    else:
        title = 'a curated shortlist'
    location = f"{market.label}, Lagos" if market else 'Lagos'
    if intent == 'report':
        # The confirmation email links straight to the document, so the visitor
        # also has it in their inbox (snapshot is a URLField, max 200 chars).
        file_url = request.build_absolute_uri(report.file.url)
        page_url = file_url if len(file_url) <= 200 else request.build_absolute_uri('/reports/')
    elif market:
        page_url = request.build_absolute_uri(f'/neighbourhoods/{market.slug}/')
    else:
        page_url = request.build_absolute_uri('/request-access/')

    if intent == 'report':
        message_lines = [f"Report download: {report.title}"]
    elif intent == 'access':
        message_lines = [
            'Private access request: wants a client account.',
            f"Area of interest: {market.label}" if market else 'Area of interest: not stated',
        ]
    else:
        message_lines = [
            f"{'Guide download' if intent == 'guide' else 'Curated shortlist request'} from the {market.label} page.",
        ]
    if data.get('budget'):
        message_lines.append(f"Budget: {data['budget']}")
    if data.get('bedrooms'):
        message_lines.append(f"Bedrooms: {data['bedrooms']}")
    if data.get('message'):
        message_lines.append(f"\n{data['message']}")
    message = '\n'.join(message_lines)

    ip_hash = _hash_ip(request)
    sla_config = SLAConfig.get()
    cutoff = timezone.now() - timedelta(hours=sla_config.dedup_window_hours)
    existing = Lead.objects.filter(
        email=data['email'], related_property__isnull=True,
        property_title_snapshot=title, property_location_snapshot=location,
        is_duplicate=False, created_at__gte=cutoff,
    ).first()

    if existing is None:
        source_slug, source_name = SHORTLIST_SOURCES[intent]
        source, _ = LeadSource.objects.get_or_create(slug=source_slug, defaults={'name': source_name})
        if intent == 'report':
            created_note = f"Lead created from the reports page ({source_name})."
        elif market and intent != 'access':
            created_note = f"Lead created from the {market.label} neighbourhood page ({source_name})."
        else:
            created_note = f"Lead created from the access request page ({source_name})."
        with transaction.atomic():
            lead = create_and_assign_lead(
                request=request, sla_config=sla_config, created_note=created_note,
                related_property=None,
                property_title_snapshot=title,
                property_location_snapshot=location,
                property_url_snapshot=page_url,
                first_name=data['first_name'], last_name=data['last_name'],
                email=data['email'], phone=data.get('phone', ''),
                message=message,
                source=source,
                ip_address_hash=ip_hash,
                consent_given=data.get('consent', False),
            )
            if intent == 'access':
                # Auto-issue an invitation code a few minutes after the
                # initial confirmation, rather than waiting on an admin to
                # hand one out manually (see crm.tasks.send_invitation_code).
                from crm.tasks import send_invitation_code
                lead_id = str(lead.id)
                transaction.on_commit(lambda: safe_enqueue(send_invitation_code, lead_id, countdown=300))
    else:
        # Same person, same request, inside the dedup window: record it as a
        # duplicate and just re-send their confirmation.
        Lead.objects.create(
            related_property=None,
            property_title_snapshot=title, property_location_snapshot=location,
            property_url_snapshot=page_url,
            first_name=data['first_name'], last_name=data['last_name'],
            email=data['email'], phone=data.get('phone', ''), message=message,
            ip_address_hash=ip_hash, is_duplicate=True, duplicate_of=existing,
            sla_deadline=existing.sla_deadline, consent_given=data.get('consent', False),
            lead_status=Lead.Status.NEW, followup_status=Lead.FollowUpStatus.NOT_STARTED,
        )
        from crm.tasks import send_visitor_confirmation
        existing_id = str(existing.id)
        transaction.on_commit(lambda: safe_enqueue(send_visitor_confirmation, existing_id))

    return {'intent': intent, 'market': market, 'profile': profile, 'report': report}


TERMINAL_STATUSES = (Lead.Status.WON, Lead.Status.LOST, Lead.Status.UNRESPONSIVE)


def change_lead_status(lead, new_status, actor):
    """Move a lead to new_status, closing it (and releasing the agent's open
    lead count) when the status is terminal. Returns the previous status."""
    if new_status not in dict(Lead.Status.choices):
        raise ServiceError('Invalid status')

    old_status = lead.lead_status
    lead.lead_status = new_status

    if new_status in TERMINAL_STATUSES:
        lead.closed_at = timezone.now()
        lead.followup_status = Lead.FollowUpStatus.COMPLETED
        assignment = lead.assignments.filter(is_current=True).first()
        if assignment and assignment.agent:
            UserProfile.objects.filter(user=assignment.agent).update(
                current_open_leads=max(0, assignment.agent.profile.current_open_leads - 1)
            )
            if new_status == Lead.Status.WON:
                UserProfile.objects.filter(user=assignment.agent).update(
                    total_leads_won=assignment.agent.profile.total_leads_won + 1
                )

    lead.save()
    ActivityLog.objects.create(
        lead=lead, actor=actor,
        event_type=ActivityLog.EventType.STATUS_CHANGED,
        old_value=old_status, new_value=new_status,
    )
    return old_status


def reassign_lead(lead, new_agent, actor, note=''):
    """Hand a lead to new_agent (a User), keeping the assignment history and
    both agents' counters straight, then notify the new agent."""
    from crm.tasks import send_agent_notification

    with transaction.atomic():
        now = timezone.now()
        old_assignment = lead.assignments.filter(is_current=True).first()
        if old_assignment:
            if old_assignment.agent:
                UserProfile.objects.filter(user=old_assignment.agent).update(
                    current_open_leads=max(0, old_assignment.agent.profile.current_open_leads - 1)
                )
            old_assignment.is_current = False
            old_assignment.unassigned_at = now
            old_assignment.save(update_fields=['is_current', 'unassigned_at'])

        assignment = LeadAssignment.objects.create(
            lead=lead, agent=new_agent, assigned_by=actor,
            assignment_reason=LeadAssignment.Reason.MANUAL,
            score_snapshot={}, is_current=True, admin_note=note,
        )
        UserProfile.objects.filter(user=new_agent).update(
            current_open_leads=new_agent.profile.current_open_leads + 1,
            total_leads_assigned=new_agent.profile.total_leads_assigned + 1,
            last_assigned_at=now,
        )
        ActivityLog.objects.create(
            lead=lead, actor=actor,
            event_type=ActivityLog.EventType.AGENT_REASSIGNED,
            old_value=old_assignment.agent.get_full_name() if old_assignment and old_assignment.agent else 'Unassigned',
            new_value=new_agent.get_full_name(),
            note=note,
        )

    lead_id = str(lead.id)
    transaction.on_commit(lambda: safe_enqueue(send_agent_notification, lead_id))
    return assignment


CONTACT_EVENTS = {
    ActivityLog.EventType.CALL_LOGGED,
    ActivityLog.EventType.EMAIL_SENT,
    ActivityLog.EventType.WHATSAPP_LOGGED,
}


def log_lead_activity(lead, actor, event_type, contact_method='', note='', is_private=False):
    """Append an entry to a lead's timeline. A first contact (call, email,
    WhatsApp) also moves the follow-up status from Not Started to In Progress."""
    if event_type not in dict(ActivityLog.EventType.choices):
        raise ServiceError('Invalid event_type')

    entry = ActivityLog.objects.create(
        lead=lead, actor=actor, event_type=event_type,
        contact_method=contact_method, note=note, is_private=is_private,
    )
    if event_type in CONTACT_EVENTS and lead.followup_status == Lead.FollowUpStatus.NOT_STARTED:
        lead.followup_status = Lead.FollowUpStatus.IN_PROGRESS
        lead.save(update_fields=['followup_status', 'updated_at'])
    return entry


def schedule_followup(lead, actor, due_at, followup_type, notes=''):
    """Book a follow-up for the lead's current agent and note it on the timeline."""
    from crm.models import FollowUp

    if timezone.is_naive(due_at):
        due_at = timezone.make_aware(due_at)
    assignment = lead.assignments.filter(is_current=True).first()
    followup = FollowUp.objects.create(
        lead=lead, agent=assignment.agent if assignment else None,
        due_at=due_at, followup_type=followup_type, notes=notes, created_by=actor,
    )
    ActivityLog.objects.create(
        lead=lead, actor=actor,
        event_type=ActivityLog.EventType.FOLLOWUP_SCHEDULED,
        note=f"{followup.get_followup_type_display()} scheduled for {due_at.strftime('%d %b %Y %H:%M')} UTC",
    )
    return followup
