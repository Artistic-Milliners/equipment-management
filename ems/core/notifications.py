"""
Complaint alerts: who is told about what, the in-app notification rows, browser push, and the
"needs your action" counts shown on the home page / header bell.

Views call notify(event, issue, actor) after a workflow step. It never raises and never slows the
request: rows are written straight away, push messages are sent from a background thread after the
transaction commits.
"""
import json
import logging
import threading

from django.conf import settings
from django.db import close_old_connections, connection, transaction
from django.db.models import Q
from django.urls import reverse
from django.utils import timezone

from .models import (CustomUser, Employee, IssueEscalation, MachineIssue, MachineIssueReview, Notification,
                     PushSubscription)

logger = logging.getLogger(__name__)

ENGINEER_GROUP, ENGINEER_PERM = 'Engineers', 'can_review_complaint'
APPROVER_GROUP, APPROVER_PERM = 'Approvers', 'can_approve_complaint'


# ---------------------------------------------------------------- roles

def _role_users(group, codename):
    """Active users in `group` or holding core.<codename> directly or through any group
    (the same test the views use). Superusers are not included unless they are in the group."""
    perm = (Q(user_permissions__codename=codename, user_permissions__content_type__app_label='core')
            | Q(groups__permissions__codename=codename, groups__permissions__content_type__app_label='core'))
    return CustomUser.objects.filter(is_active=True).filter(Q(groups__name=group) | perm)


def is_engineer(user):
    return user.has_perm(f'core.{ENGINEER_PERM}') or user.groups.filter(name=ENGINEER_GROUP).exists()


def is_approver(user):
    return user.has_perm(f'core.{APPROVER_PERM}') or user.groups.filter(name=APPROVER_GROUP).exists()


def _department_engineer_ids(issue):
    """Engineers who handle this complaint: its department's engineers, or every open-pool department's
    engineers while it is untagged. Engineers without a department see every ticket, so they are told too."""
    engineers = _role_users(ENGINEER_GROUP, ENGINEER_PERM)
    if issue.error_department_id:
        scope = Q(employee__department_id=issue.error_department_id)
    else:
        scope = Q(employee__department__in=MachineIssue.open_pool_departments())
    return set(engineers.filter(scope | Q(employee__department__isnull=True)).values_list('pk', flat=True))


def _approver_ids():
    return set(_role_users(APPROVER_GROUP, APPROVER_PERM).values_list('pk', flat=True))


def _initiator_ids(issue):
    return {issue.user.user_id} if issue.user_id else set()


# ---------------------------------------------------------------- messages

def _ticket(issue):
    return f'#{issue.ticket_num or issue.pk}'


def _machine(issue):
    return str(issue.machine_id) if issue.machine_id_id else ''


def _short(text, limit=120):
    text = ' '.join((text or '').split())
    return text if len(text) <= limit else text[:limit - 1] + '…'


def _build(event, issue, actor, extra):
    """(recipient ids, title, body) for one workflow event."""
    actor_name = getattr(getattr(actor, 'employee', None), 'name', None) or getattr(actor, 'username', '') or 'Someone'
    t, machine = _ticket(issue), _machine(issue)
    extra = extra or {}

    if event == Notification.EVENT_NEW:
        where = issue.error_department.name if issue.error_department_id else 'Electrical / Mechanical - needs acceptance'
        return (_department_engineer_ids(issue) | _approver_ids(),
                f'New complaint {t} - {machine}',
                f'{_short(issue.description_user)}\nRaised by {actor_name} · {where}')
    if event == Notification.EVENT_REOPENED:
        return (_department_engineer_ids(issue),
                f'Complaint {t} reopened - {machine}',
                f'{actor_name}: still not fixed. {_short(extra.get("feedback"))}')
    if event == Notification.EVENT_ACCEPTED:
        return (_initiator_ids(issue),
                f'Your complaint {t} was accepted',
                f'{issue.error_department.name if issue.error_department_id else ""} department · {actor_name}')
    if event == Notification.EVENT_USER_FEEDBACK:
        return (_initiator_ids(issue),
                f'Please confirm the fix for {t}',
                f'{actor_name} says {machine} is fixed. Confirm it or reopen the complaint.')
    if event == Notification.EVENT_RESOLVED:
        return (_initiator_ids(issue),
                f'Complaint {t} resolved',
                f'{actor_name} marked {machine} as resolved. Please confirm.')
    if event == Notification.EVENT_REVIEWED:
        return (_approver_ids(),
                f'Approval needed for {t} - {machine}',
                f'Reviewed by {actor_name}. {_short(issue.description_user)}')
    if event in (Notification.EVENT_APPROVED, Notification.EVENT_REJECTED):
        review = MachineIssueReview.objects.filter(issue=issue).select_related('reviewer').first()
        reviewer_ids = {review.reviewer.user_id} if review else set()
        verb = 'approved' if event == Notification.EVENT_APPROVED else 'rejected'
        return (reviewer_ids | _initiator_ids(issue),
                f'Complaint {t} {verb}',
                f'{actor_name} {verb} the work on {machine}. {_short(extra.get("comment"))}')
    if event == Notification.EVENT_ESCALATED:
        return (set(extra.get('recipient_ids') or ()),
                f'Complaint {t} escalated to you - {machine}',
                f'{actor_name}: {_short(extra.get("reason"))}')
    if event == Notification.EVENT_REASSIGNED:
        engineer = extra.get('engineer')
        return ({engineer.user_id} if engineer else set(),
                f'Complaint {t} assigned to you - {machine}',
                f'{actor_name}: {_short(extra.get("remarks"))}')
    raise ValueError(f'Unknown notification event {event!r}')


# ---------------------------------------------------------------- sending

def notify(event, issue, actor=None, extra=None):
    """Record a notification for everyone who should hear about `event` and push it to their browsers.
    The person who did the action is never notified. Never raises."""
    try:
        recipient_ids, title, body = _build(event, issue, actor, extra)
        if actor is not None:
            recipient_ids.discard(actor.pk)
        if not recipient_ids:
            return
        notes = Notification.objects.bulk_create([
            Notification(recipient_id=uid, issue=issue, event=event, title=title[:200], body=body)
            for uid in recipient_ids
        ])
        ids = [n.pk for n in notes if n.pk]
        if ids and push_enabled():
            transaction.on_commit(lambda: _start_push_thread(ids))
    except Exception:
        logger.exception('Could not create %s notifications for complaint %s', event, getattr(issue, 'pk', None))


def push_enabled():
    return bool(settings.VAPID_PUBLIC_KEY and settings.VAPID_PRIVATE_KEY)


def _start_push_thread(notification_ids):
    threading.Thread(target=_push_worker, args=(notification_ids,), daemon=True,
                     name='ems-webpush').start()


def _push_worker(notification_ids):
    try:
        close_old_connections()
        for note in Notification.objects.filter(pk__in=notification_ids).select_related('issue'):
            for sub in PushSubscription.objects.filter(user_id=note.recipient_id):
                send_push(sub, push_payload(note))
    except Exception:
        logger.exception('Push worker failed')
    finally:
        connection.close()


def push_payload(note):
    return {
        'title': note.title,
        'body': note.body,
        'url': reverse('notifications:open', args=[note.pk]),
        'tag': f'ems-{note.issue_id}' if note.issue_id else f'ems-n{note.pk}',
        'notification_id': note.pk,
    }


def send_push(sub, payload):
    """Send one push message. Returns True on success. Drops subscriptions the browser has revoked."""
    try:
        from pywebpush import WebPushException, webpush
    except ImportError:
        logger.error('pywebpush is not installed - browser push disabled')
        return False
    try:
        webpush(
            subscription_info={'endpoint': sub.endpoint, 'keys': {'p256dh': sub.p256dh, 'auth': sub.auth}},
            data=json.dumps(payload),
            vapid_private_key=settings.VAPID_PRIVATE_KEY,
            vapid_claims={'sub': settings.VAPID_SUBJECT},  # new dict each call: webpush adds aud/exp to it
            ttl=12 * 3600,
            timeout=10,
        )
    except WebPushException as exc:
        status = getattr(getattr(exc, 'response', None), 'status_code', None)
        if status in (404, 410):
            logger.info('Push subscription %s expired (%s) - removed', sub.pk, status)
            sub.delete()
        else:
            logger.warning('Push to subscription %s failed (%s): %s', sub.pk, status, exc)
        return False
    except Exception:
        logger.exception('Push to subscription %s failed', sub.pk)
        return False
    PushSubscription.objects.filter(pk=sub.pk).update(last_success_at=timezone.now())
    return True


# ---------------------------------------------------------------- reading

def mark_issue_read(user, issue_id):
    """Opening a ticket clears that ticket's alerts for this user."""
    if user.is_authenticated:
        Notification.objects.filter(recipient=user, issue_id=issue_id, read_at__isnull=True).update(read_at=timezone.now())


def unread_count(user):
    return Notification.objects.filter(recipient=user, read_at__isnull=True).count()


def unread_issue_ids(user):
    return set(Notification.objects.filter(recipient=user, read_at__isnull=True, issue__isnull=False)
               .values_list('issue_id', flat=True))


def target_url(user, issue):
    """Where a notification about `issue` takes this user: the page where they can act on it now."""
    if issue is None:
        return reverse('maintenance:complain_list')
    status = issue.status
    if is_approver(user) and status == MachineIssue.STATUS_REVIEWED:
        return reverse('maintenance:complain_detail', args=[issue.pk])
    if is_engineer(user):
        if status in (MachineIssue.STATUS_PENDING, MachineIssue.STATUS_IN_PROGRESS):
            return reverse('maintenance:quick_review', args=[issue.pk])
        if status == MachineIssue.STATUS_APPROVED:
            return reverse('User:review_complain', args=[issue.pk])
        if status == MachineIssue.STATUS_AWAITING_DOCUMENTATION:
            return reverse('User:complain_closing', args=[issue.pk])
    if is_approver(user) and not is_engineer(user):
        return reverse('maintenance:complain_detail', args=[issue.pk])
    return reverse('User:complain_track', args=[issue.pk])


# ---------------------------------------------------------------- "needs your action" counts

def action_counts(user):
    """Cards for the home page and badges: only the ones that apply to this user's roles.
    Each card: key, label, icon, colour, count."""
    if not user.is_authenticated:
        return []
    employee = Employee.objects.filter(user=user).select_related('department').first()
    cards = []
    issues = MachineIssue.objects.all()

    if is_engineer(user):
        # Same scope as the engineer's Ticket List (maintenance.views.view_complains): engineers who are
        # also approvers, and engineers without a department, see every ticket; others see their
        # department's tickets, untagged ones if their department is in the open pool, and ones they worked on.
        dept = employee.department if employee else None
        if dept is not None and not is_approver(user):
            mine = issues.filter(pk__in=MachineIssue.objects.filter(
                MachineIssue.department_scope(dept) | Q(work_sessions__engineer=employee)).values('pk'))
        else:
            mine = issues
        pending = mine.filter(status=MachineIssue.STATUS_PENDING)
        # Matches the "Pending" filter on the Ticket List
        cards.append(dict(key='pending', label='Pending complaints', icon='fa-clock', colour='red',
                          count=pending.count()))
        unaccepted = pending.filter(error_department__isnull=True).count()
        if unaccepted or MachineIssue.in_open_pool(dept):
            # A subset of the pending card, so it is not added to the badge total again
            cards.append(dict(key='awaiting_acceptance', label='Of these, not yet accepted by a department',
                              icon='fa-hand-paper', colour='orange', count=unaccepted, subset=True))
        cards.append(dict(key='approved', label='Approved - ready to work', icon='fa-wrench', colour='blue',
                          count=mine.filter(status=MachineIssue.STATUS_APPROVED).count()))
        cards.append(dict(key='documentation', label='Waiting for your documentation', icon='fa-file-alt',
                          colour='purple',
                          count=mine.filter(status=MachineIssue.STATUS_AWAITING_DOCUMENTATION).count()))

    if is_approver(user):
        cards.append(dict(key='reviewed', label='Waiting for your approval', icon='fa-gavel', colour='orange',
                          count=issues.filter(status=MachineIssue.STATUS_REVIEWED).count()))

    escalated = (issues.filter(status=MachineIssue.STATUS_ESCALATED, escalations__escalated_to=user,
                               escalations__reassigned_at__isnull=True).distinct().count())
    if escalated or IssueEscalation.recipients().filter(pk=user.pk).exists():
        cards.append(dict(key='escalated', label='Escalated to you', icon='fa-level-up-alt', colour='red',
                          count=escalated))

    if employee is not None:
        cards.append(dict(key='confirm', label='Your complaints waiting for your confirmation',
                          icon='fa-user-check', colour='green',
                          count=issues.filter(user=employee, status__in=[MachineIssue.STATUS_USER_FEEDBACK,
                                                                         MachineIssue.STATUS_RESOLVED]).count()))
    return cards


def action_total(cards):
    """Badge number: tickets waiting for this user (cards marked subset are already inside another card)."""
    return sum(c['count'] for c in cards if not c.get('subset'))
