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
