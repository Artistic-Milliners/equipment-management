from django.shortcuts import render, get_object_or_404, redirect
from core.models import (MachineIssue, Equipment, Machines, Spares, MachineSpares, ImageModel,
                        CustomUser, MachineIssueApproval, MachineIssueReview, Department, Employee,
                        TemporaryIssue, FaultLibrary, QuickReviewComments, WorkSession, IssueEscalation)
from django.core.exceptions import ValidationError
from django.db import transaction
from django.contrib.auth.decorators import permission_required, user_passes_test
from django.core.exceptions import PermissionDenied
from django.http import JsonResponse
from django.db.models import Prefetch, Sum, Q
from django.contrib.auth.decorators import permission_required, login_required
from django.core.files.storage import default_storage
from User.views import home
from django.utils import timezone
import logging
from django.contrib import messages
from core.access import visible_machines
from core.models import Notification
from core.notifications import notify, mark_issue_read, unread_issue_ids

@login_required
def get_machines(request):

    equipment_id = request.GET['equipment_id']
    if equipment_id:
        equipment = get_object_or_404(Equipment, pk=equipment_id)
        machines = visible_machines(request.user).filter(type_of_machine=equipment).prefetch_related(
            Prefetch('machine_spare', queryset=Spares.objects.all())
        )
        machine_options = [{'id':machine.id, 'name':machine.name, 'spares':\
                            [{'id':spares.id, 'name':spares.name, 'item_code':spares.item_code} for spares in machine.machine_spare.all()]} \
                                for machine in machines]
    
    else:
        machine_options = []

    return JsonResponse({'machine_options':machine_options})


@login_required
def view_complains(request):
    # Try to get employee record
    try:
        emp = Employee.objects.get(user=request.user)
    except Employee.DoesNotExist:
        # If no employee record exists, create a basic context
        
        messages.warning(request, "Your user account is not linked to an employee record. Please contact the administrator.")
        return render(request, "maintenance/complain-view.html", {
            'issue_list': [], 
            'emp': None,
            'is_approver': False,
            'is_engineer': False
        })
    
    # Check user roles
    is_approver = request.user.has_perm('core.can_approve_complaint') or request.user.groups.filter(name='Approvers').exists()
    is_engineer = request.user.has_perm('core.can_review_complaint') or request.user.groups.filter(name='Engineers').exists()

    # Two tabs: active tickets, and closed ones. Users see a ticket as closed once they confirm the work
    # (engineers still have to document it, so for them it stays active until fully CLOSED).
    tab = 'closed' if request.GET.get('tab') == 'closed' else 'active'
    closed_statuses = [MachineIssue.STATUS_CLOSED]
    if not (is_engineer or is_approver):
        closed_statuses.append(MachineIssue.STATUS_AWAITING_DOCUMENTATION)

    if is_engineer or is_approver:
        closed_scope = MachineIssue.objects.all()
    else:
        closed_scope = MachineIssue.objects.filter(user=emp)
    closed_list = (closed_scope.filter(status__in=closed_statuses)
                   .select_related('user', 'equipment', 'machine_id', 'error_department', 'temporary_issue', 'selected_issue')
                   .order_by('-date_time'))

    # Filter tickets based on user role
    # Check for users with BOTH roles first
    if is_approver and is_engineer:
        # Users with both roles see ALL relevant tickets
        # - PENDING (need engineer review)
        # - User Feedback (awaiting user acknowledgment after quick review)
        # - REVIEWED (need approver decision)
        # - APPROVED (engineers can work on)
        # - REJECTED (for reference)
        # - AWAITING_DOCUMENTATION, RESOLVED, UNDER_OBSERVATION (engineers working on)
        issue_list = MachineIssue.objects.filter(
            status__in=[
                MachineIssue.STATUS_PENDING, MachineIssue.STATUS_IN_PROGRESS, MachineIssue.STATUS_USER_FEEDBACK,
                MachineIssue.STATUS_REVIEWED, MachineIssue.STATUS_APPROVED, MachineIssue.STATUS_REJECTED,
                MachineIssue.STATUS_AWAITING_DOCUMENTATION, MachineIssue.STATUS_RESOLVED, MachineIssue.STATUS_UNDER_OBSERVATION,
                MachineIssue.STATUS_ESCALATED,
            ]
        ).select_related('user', 'equipment', 'machine_id', 'error_department', 'temporary_issue', 'selected_issue').order_by('-date_time')
        print(f"[ENGINEER + APPROVER] User: {request.user.username}, Found {issue_list.count()} tickets")

    elif is_approver:
        issue_list = MachineIssue.objects.filter(
            status__in=[MachineIssue.STATUS_REVIEWED, MachineIssue.STATUS_APPROVED, MachineIssue.STATUS_REJECTED]
        ).select_related('user', 'equipment', 'machine_id', 'error_department', 'temporary_issue', 'selected_issue').order_by('-date_time')
        print(f"[APPROVER] User: {request.user.username}, Found {issue_list.count()} tickets")

    elif is_engineer:
        issue_list = MachineIssue.objects.filter(
            status__in=[
                MachineIssue.STATUS_PENDING, MachineIssue.STATUS_IN_PROGRESS, MachineIssue.STATUS_USER_FEEDBACK,
                MachineIssue.STATUS_APPROVED, MachineIssue.STATUS_AWAITING_DOCUMENTATION,
                MachineIssue.STATUS_RESOLVED, MachineIssue.STATUS_UNDER_OBSERVATION,
                MachineIssue.STATUS_ESCALATED,
            ]
        )
        # Engineers see their own department's complaints, plus untagged ones (not yet accepted by
        # any department) when their department is in the open pool. Tickets they have worked on
        # (e.g. reassigned to them by management) stay visible whatever the department.
        # An engineer with no department set keeps seeing everything, as before.
        if emp.department_id:
            # pk__in (not .distinct()) so the queryset can still be OR-ed with escalated_to_me below
            issue_list = issue_list.filter(pk__in=MachineIssue.objects.filter(
                MachineIssue.department_scope(emp.department) | Q(work_sessions__engineer=emp)
            ).values('pk'))
        issue_list = issue_list.select_related('user', 'equipment', 'machine_id', 'error_department', 'temporary_issue', 'selected_issue').order_by('-date_time')

    else:
        # Regular users see only their own tickets (all statuses)
        issue_list = MachineIssue.objects.filter(
            user=emp
        ).select_related('user', 'equipment', 'machine_id', 'error_department', 'temporary_issue', 'selected_issue').order_by('-date_time')

    # Tickets escalated to this user stay in their Active list, whatever their role, until the reporter
    # confirms the work is completed; then they move to Closed (engineers keep them until fully CLOSED)
    escalated_to_me = MachineIssue.objects.filter(escalations__escalated_to=request.user)
    escalation_closed = [MachineIssue.STATUS_CLOSED]
    if not is_engineer:
        escalation_closed.append(MachineIssue.STATUS_AWAITING_DOCUMENTATION)
    if escalated_to_me.exists():
        issue_list = (issue_list | escalated_to_me).distinct().order_by('-date_time')
        closed_list = (closed_list | escalated_to_me.filter(status__in=escalation_closed)).distinct().order_by('-date_time')

    active_list = (issue_list.exclude(status__in=closed_statuses)
                   .exclude(pk__in=escalated_to_me.filter(status__in=escalation_closed).values('pk')))

    # Get count of pending temporary issues for engineers/approvers
    pending_temp_issues_count = 0
    if is_engineer or is_approver:
        pending_temp_issues_count = TemporaryIssue.objects.filter(reviewed=False).count()

    return render(request, "maintenance/complain-view.html", {
        'issue_list': closed_list if tab == 'closed' else active_list,
        'tab': tab,
        'active_count': active_list.count(),
        'closed_count': closed_list.count(),
        'emp': emp,
        'is_approver': is_approver,
        'is_engineer': is_engineer,
        'pending_temp_issues_count': pending_temp_issues_count,
        'alert_issue_ids': unread_issue_ids(request.user),
    })


def closed_complaints_archive(request):
    """
    Archive view for closed complaints - Only accessible to Engineers and Approvers
    Shows complete documentation and review history
    """
    from django.core.exceptions import PermissionDenied
    from datetime import timedelta
    from django.db.models import Avg, Count
    
    # Check permissions - only Engineers and Approvers can access
    is_approver = request.user.has_perm('core.can_approve_complaint') or request.user.groups.filter(name='Approvers').exists()
    is_engineer = request.user.has_perm('core.can_review_complaint') or request.user.groups.filter(name='Engineers').exists()
    
    if not (is_approver or is_engineer):
        raise PermissionDenied("Access denied. Only Engineers and Management can view closed complaints archive.")
    
    # Get all closed complaints with all related data
    closed_issues = MachineIssue.objects.filter(
        status=MachineIssue.STATUS_CLOSED
    ).select_related(
        'user',
        'equipment',
        'machine_id',
        'error_department',
        'machineissue',
        'machineissue__reviewer',
        'machineissue__assignPerson',
        'machineissue__assignDepartment',
        'issue_remarks',
        'issue_remarks__user_id',
        'machineissue__issueclosing',
        'machineissue__issueclosing__contractor'
    ).prefetch_related(
        'image',
        'machineissue__reviewerImages',
        'machineissue__malfunction_part',
        'machineissue__issueclosing__image'
    ).order_by('-date_time')
    
    # Calculate statistics
    total_closed = closed_issues.count()
    
    # Closed this month

    today = timezone.now()
    first_day_of_month = today.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    closed_this_month = closed_issues.filter(date_time__gte=first_day_of_month).count()
    
    # Average resolution time
    avg_days = 0
    if total_closed > 0:
        total_duration = 0
        count_with_duration = 0
        for issue in closed_issues:
            try:
                if issue.machineissue and issue.machineissue.issueclosing:
                    closing_date = issue.machineissue.issueclosing.date_ended
                    duration = (closing_date - issue.date_time).days
                    total_duration += duration
                    count_with_duration += 1
            except:
                pass
        avg_days = total_duration / count_with_duration if count_with_duration > 0 else 0
    
    # Count unique contractors used
    total_contractors_used = closed_issues.filter(
        machineissue__issueclosing__contractor__isnull=False
    ).values('machineissue__issueclosing__contractor').distinct().count()
    
    # Get all equipment for filter dropdown
    all_equipment = Equipment.objects.all()

    # Get count of pending temporary issues
    pending_temp_issues_count = TemporaryIssue.objects.filter(reviewed=False).count()

    context = {
        'closed_issues': closed_issues,
        'total_closed': total_closed,
        'closed_this_month': closed_this_month,
        'avg_resolution_time': avg_days,
        'total_contractors_used': total_contractors_used,
        'all_equipment': all_equipment,
        'is_approver': is_approver,
        'is_engineer': is_engineer,
        'pending_temp_issues_count': pending_temp_issues_count,
    }
    
    print(f"\n{'='*60}")
    print(f"CLOSED COMPLAINTS ARCHIVE")
    print(f"{'='*60}")
    print(f"User: {request.user.username}")
    print(f"Is Approver: {is_approver}")
    print(f"Is Engineer: {is_engineer}")
    print(f"Total Closed: {total_closed}")
    print(f"Closed This Month: {closed_this_month}")
    print(f"{'='*60}\n")
    
    return render(request, "maintenance/closed-complaints.html", context)


def complain_detail(request, pk):
    issue = MachineIssue.objects.get(pk=pk)
    mark_issue_read(request.user, issue.pk)
    
    # Check if user has permission to approve
    can_approve = request.user.has_perm('core.can_approve_complaint') or request.user.groups.filter(name='Approvers').exists()
    
    # If not an approver, redirect engineers to closing page if approved/rejected
    if not can_approve:
        if issue.status == MachineIssue.STATUS_APPROVED:
            return redirect('User:complain_closing', pk=issue.pk)
        elif issue.status == MachineIssue.STATUS_REJECTED:
            return render(request, "maintenance/rejected-complain-detail.html", {'issue':issue})
        else:
            return render(request, "maintenance/awaiting-approval.html", {'issue':issue})

    # Approvers logic
    if issue.status == MachineIssue.STATUS_PENDING:
        return render(request, "maintenance/review-pending.html", {'issue':issue})
    elif issue.status == MachineIssue.STATUS_REJECTED:
        return render(request, "maintenance/rejected-complain-detail.html", {'issue':issue})
    elif issue.status == MachineIssue.STATUS_APPROVED:
        return render(request,"maintenance/accepted-complain-detail.html",{'issue':issue})
    elif issue.status == MachineIssue.STATUS_REVIEWED:
        return render(request, "maintenance/complain-detail.html", {'issue':issue})
    else:
        # Fallback
        return render(request, "maintenance/complain-detail.html", {'issue':issue})


def _read_fault(request, issue):
    """Engineer's fault choice from the Quick Review dialog as (fault, new_fault_text, error); nothing picked keeps the current one"""
    value = request.POST.get('fault', '').strip()
    if not value:
        return None, None, None
    if value == 'other':
        text = ' '.join(request.POST.get('new-fault-description', '').split())
        if not text:
            return None, None, 'Describe the new fault, or pick one from the list.'
        return None, text, None
    fault = FaultLibrary.for_machine(issue.machine_id).filter(pk=value).first() if value.isdigit() else None
    if fault is None:
        return None, None, 'The selected fault does not apply to this machine.'
    return fault, None, None


def _apply_fault(request, issue, fault, new_fault_text):
    """Tag the ticket with a Fault Library entry, or report a new fault for the temporary issue review queue"""
    old_temp = issue.temporary_issue
    if fault:
        issue.selected_issue = fault
        issue.temporary_issue = None
        # Drop an unreviewed new-fault report that this ticket no longer uses
        if old_temp and not old_temp.reviewed and not old_temp.machine_issues.exclude(pk=issue.pk).exists():
            old_temp.delete()
    elif new_fault_text:
        if old_temp and not old_temp.reviewed:
            old_temp.user_description = new_fault_text
            old_temp.save(update_fields=['user_description'])
        else:
            issue.temporary_issue = TemporaryIssue.objects.create(
                user=request.user, equipment=issue.equipment, machine=issue.machine_id, user_description=new_fault_text)
        issue.selected_issue = None


def quick_review(request, pk):
    """Quick review page for engineers to decide if complaint is resolved or needs observation"""

    logger = logging.getLogger(__name__)
    if request.method == 'GET':
        issue = MachineIssue.objects.get(pk=pk)
        mark_issue_read(request.user, issue.pk)
        # Calculate elapsed time since complaint was raised
        elapsed = timezone.now() - issue.date_time
        elapsed_hours = int(elapsed.total_seconds() // 3600)
        elapsed_minutes = int((elapsed.total_seconds() % 3600) // 60)

        # Check for active work session
        active_session = issue.work_sessions.filter(outcome=WorkSession.OUTCOME_IN_PROGRESS).first()
        # The timer carries on from the time already worked (e.g. before an escalation)
        worked_hours = (issue.work_sessions.exclude(outcome=WorkSession.OUTCOME_IN_PROGRESS)
                        .aggregate(total=Sum('duration_hours'))['total'] or 0)
        latest_escalation = issue.escalations.select_related('reassigned_to', 'reassigned_by').first()
        reassignment = latest_escalation if latest_escalation and not latest_escalation.is_open else None

        return render(request, "maintenance/quick-review.html", {
            'issue': issue,
            'elapsed_hours': elapsed_hours,
            'elapsed_minutes': elapsed_minutes,
            'active_session': active_session,
            'worked_before_seconds': int(worked_hours * 3600),
            # Counted on the server so a device clock that is off does not hold the timer at 00:00:00
            'active_elapsed_seconds': int((timezone.now() - active_session.started_at).total_seconds()) if active_session else 0,
            'reassignment': reassignment if issue.status == MachineIssue.STATUS_IN_PROGRESS else None,
            'escalation_recipients': IssueEscalation.recipients(),
            'faults': FaultLibrary.for_machine(issue.machine_id),
            'page_error': request.session.pop(f'quick_review_error_{issue.pk}', None),
            'can_accept': (issue.awaiting_acceptance and issue.status == MachineIssue.STATUS_PENDING
                           and MachineIssue.in_open_pool(getattr(getattr(request.user, 'employee', None), 'department', None))),
        })

    elif request.method == 'POST':
        issue = MachineIssue.objects.get(pk=pk)
        decision = request.POST.get('decision')
        print(f"quick review decision for the issue {issue.ticket_num} is {issue.status}")
        comments = request.POST.get('engineer-comments', '')

        logger.info(f"\n{'='*60}")
        logger.info(f"QUICK REVIEW SUBMISSION")
        logger.info(f"{'='*60}")
        logger.info(f"Issue ID: {issue.pk}")
        logger.info(f"Ticket #: {issue.ticket_num}")
        logger.info(f"Decision: {decision}")
        logger.info(f"Comments: {comments}")

        # Close any active work session for this issue
        active_session = issue.work_sessions.filter(outcome=WorkSession.OUTCOME_IN_PROGRESS).first()

        if issue.awaiting_acceptance:
            request.session[f'quick_review_error_{issue.pk}'] = 'Accept this complaint for your department first.'
            return redirect('maintenance:quick_review', pk=issue.pk)

        fault, new_fault_text, fault_error = _read_fault(request, issue)
        if fault_error and decision in ('User_Feedback', 'ESCALATE'):
            request.session[f'quick_review_error_{issue.pk}'] = fault_error
            return redirect('maintenance:quick_review', pk=issue.pk)

        if decision == 'User_Feedback':
            # Mark issue as resolved - NO review record yet
            # User will acknowledge, then engineer documents before closing
            issue.status = MachineIssue.STATUS_USER_FEEDBACK

            # Record quick review timestamp
            issue.quick_review_timestamp = timezone.now()

            # Calculate engineer response time
            time_diff = issue.quick_review_timestamp - issue.date_time
            issue.engineer_response_hours = time_diff.total_seconds() / 3600

            _apply_fault(request, issue, fault, new_fault_text)
            issue.save()

            # Close active work session
            if active_session:
                active_session.complete(WorkSession.OUTCOME_RESOLVED, comments)

            # Save engineer's comment as QuickReviewComments record
            if comments:
                engineer = Employee.objects.get(user=request.user)
                QuickReviewComments.objects.create(
                    issue=issue,
                    commenter=engineer,
                    comment=comments,
                )
            notify(Notification.EVENT_USER_FEEDBACK, issue, request.user)
            logger.info(f"✓ Status updated to RESOLVED")
            logger.info(f"  - Quick review timestamp: {issue.quick_review_timestamp}")
            logger.info(f"  - Engineer response time: {issue.engineer_response_hours:.2f} hours")

            return redirect('maintenance:complain_list')

        elif decision == 'UNDER_OBSERVATION':
            # Close active work session
            if active_session:
                active_session.complete(WorkSession.OUTCOME_UNDER_OBSERVATION, comments)

            logger.info(f"✓ Issue requires detailed review - Redirecting to review form")
            return redirect('User:review_complain', pk=issue.pk)

        elif decision == 'ESCALATE':
            # Escalate to selected Engineering Management users; a reason is mandatory
            reason = comments.strip()
            recipients = IssueEscalation.recipients().filter(pk__in=[
                pk for pk in request.POST.getlist('escalate-to') if pk.isdigit()])
            engineer = Employee.objects.filter(user=request.user).first()

            error = None
            if engineer is None:
                error = 'Your account is not linked to an employee record.'
            elif issue.status not in (MachineIssue.STATUS_PENDING, MachineIssue.STATUS_IN_PROGRESS):
                error = f'This ticket cannot be escalated while it is "{issue.get_status_display()}".'
            elif not recipients.exists():
                error = 'Select at least one person from Engineering Management to escalate to.'
            elif not reason:
                error = 'Explain why this complaint is being escalated.'
            if error:
                request.session[f'quick_review_error_{issue.pk}'] = error
                return redirect('maintenance:quick_review', pk=issue.pk)

            with transaction.atomic():
                if active_session:
                    active_session.complete(WorkSession.OUTCOME_ESCALATED, reason)
                escalation = IssueEscalation.objects.create(issue=issue, escalated_by=engineer, reason=reason)
                escalation.escalated_to.set(recipients)
                QuickReviewComments.objects.create(issue=issue, commenter=engineer, comment=f'Escalated: {reason}')
                issue.status = MachineIssue.STATUS_ESCALATED
                _apply_fault(request, issue, fault, new_fault_text)
                if not issue.quick_review_timestamp:
                    issue.quick_review_timestamp = timezone.now()
                    issue.engineer_response_hours = (issue.quick_review_timestamp - issue.date_time).total_seconds() / 3600
                issue.save()

            notify(Notification.EVENT_ESCALATED, issue, request.user,
                   {'reason': reason, 'recipient_ids': list(recipients.values_list('pk', flat=True))})
            logger.info(f"Ticket {issue.ticket_num} escalated by {request.user.username} to "
                        f"{', '.join(u.username for u in recipients)}")
            return redirect('maintenance:complain_list')

        logger.info(f"{'='*60}\n")

        return redirect('maintenance:complain_list')


@login_required
def reassign_escalation(request, pk):
    """An Engineering Management recipient hands an escalated ticket to an engineer with remarks.
    A new work session starts for that engineer; earlier work time keeps counting on the timer."""
    track_url = redirect('User:complain_track', pk=pk)
    if request.method != 'POST':
        return track_url

    issue = get_object_or_404(MachineIssue, pk=pk)
    escalation = issue.escalations.filter(reassigned_at__isnull=True).first()
    manager = Employee.objects.filter(user=request.user).first()
    engineer_id = request.POST.get('reassign-to', '')
    engineer = (IssueEscalation.assignable_engineers().filter(pk=engineer_id).first()
                if engineer_id.isdigit() else None)
    remarks = request.POST.get('reassign-remarks', '').strip()

    error = None
    if issue.status != MachineIssue.STATUS_ESCALATED or escalation is None:
        error = 'This ticket is not waiting for management action.'
    elif not escalation.escalated_to.filter(pk=request.user.pk).exists():
        error = 'Only the people this ticket was escalated to can reassign it.'
    elif manager is None:
        error = 'Your account is not linked to an employee record.'
    elif engineer is None:
        error = 'Select the engineer to reassign this ticket to.'
    elif not remarks:
        error = 'Add remarks for the engineer.'
    if error:
        request.session[f'escalation_error_{issue.pk}'] = error
        return track_url

    with transaction.atomic():
        escalation.reassigned_to = engineer
        escalation.reassigned_by = manager
        escalation.reassign_remarks = remarks
        escalation.reassigned_at = timezone.now()
        escalation.save()
        WorkSession.objects.create(issue=issue, engineer=engineer)
        QuickReviewComments.objects.create(issue=issue, commenter=manager,
                                           comment=f'Reassigned to {engineer.name}: {remarks}')
        issue.status = MachineIssue.STATUS_IN_PROGRESS
        issue.save()

    notify(Notification.EVENT_REASSIGNED, issue, request.user, {'engineer': engineer, 'remarks': remarks})
    logging.getLogger(__name__).info(f"Ticket {issue.ticket_num} reassigned by {request.user.username} to {engineer.name}")
    return track_url


@login_required
def accept_complaint(request, pk):
    """An engineer of an open-pool department (Electrical / Mechanical) accepts an untagged complaint.
    The complaint is tagged to their department, so it disappears from the other department's list."""
    review_url = redirect('maintenance:quick_review', pk=pk)
    if request.method != 'POST':
        return review_url

    engineer = Employee.objects.filter(user=request.user).select_related('department').first()
    error_key = f'quick_review_error_{pk}'

    with transaction.atomic():
        # Lock the ticket so two departments accepting at the same moment cannot both win
        issue = get_object_or_404(MachineIssue.objects.select_for_update(), pk=pk)

        error = None
        if engineer is None:
            error = 'Your account is not linked to an employee record.'
        elif not issue.awaiting_acceptance:
            error = (f'This complaint has already been accepted by the {issue.error_department.name} department.'
                     if issue.error_department else 'This complaint has already been accepted.')
        elif not MachineIssue.in_open_pool(engineer.department):
            error = ('Only engineers of the '
                     f'{" / ".join(MachineIssue.OPEN_POOL_DEPARTMENT_NAMES)} departments can accept this complaint.')
        elif issue.status != MachineIssue.STATUS_PENDING:
            error = f'This complaint is "{issue.get_status_display()}" and cannot be accepted.'
        if error:
            if issue.error_department and engineer and issue.error_department_id != engineer.department_id:
                # Another department won it: it has left this engineer's list, so go back there
                messages.warning(request, f'Ticket {issue.ticket_num}: {error}')
                return redirect('maintenance:complain_list')
            request.session[error_key] = error
            return review_url

        issue.error_department = engineer.department
        issue.accepted_by = engineer
        issue.accepted_at = timezone.now()
        issue.save()
        QuickReviewComments.objects.create(
            issue=issue, commenter=engineer,
            comment=f'Accepted for the {engineer.department.name} department by {engineer.name}.')

    notify(Notification.EVENT_ACCEPTED, issue, request.user)
    logging.getLogger(__name__).info(
        f"Ticket {issue.ticket_num} accepted by {request.user.username} for {engineer.department.name}")
    return review_url


@login_required
def start_working(request, pk):
    """Engineer clicks Start Working - creates a WorkSession and updates issue status to IN_PROGRESS.
    The page starts its timer straight away; elapsed_seconds lets it count without relying on the device clock."""
    if request.method != 'POST':
        return JsonResponse({'status': 'error', 'message': 'POST required'}, status=405)

    engineer = Employee.objects.filter(user=request.user).first()
    if engineer is None:
        return JsonResponse({'status': 'error', 'message': 'Your account is not linked to an employee record.'}, status=400)

    with transaction.atomic():
        # Lock the ticket so two engineers tapping at once cannot both start a session
        issue = get_object_or_404(MachineIssue.objects.select_for_update(), pk=pk)

        active_session = issue.work_sessions.filter(outcome=WorkSession.OUTCOME_IN_PROGRESS).first()
        if active_session:
            return JsonResponse({
                'status': 'already_started',
                'engineer': active_session.engineer.name,
                'started_at': active_session.started_at.isoformat(),
                'elapsed_seconds': int((timezone.now() - active_session.started_at).total_seconds()),
            })

        if issue.status not in (MachineIssue.STATUS_PENDING, MachineIssue.STATUS_IN_PROGRESS):
            return JsonResponse({'status': 'error',
                                 'message': f'This ticket is "{issue.get_status_display()}" and cannot be started.'},
                                status=409)

        if issue.awaiting_acceptance:
            return JsonResponse({'status': 'error',
                                 'message': 'Accept this complaint for your department before starting work.'},
                                status=409)

        session =WorkSession.objects.create(issue=issue, engineer=engineer)
        issue.status = MachineIssue.STATUS_IN_PROGRESS
        issue.save()

    return JsonResponse({
        'status': 'started',
        'session_id': session.pk,
        'started_at': session.started_at.isoformat(),
        'elapsed_seconds': 0,
        'engineer': engineer.name,
    })



def complain_delete(request, pk):
    issue = MachineIssue.objects.get(pk=pk)
    issue.delete()
     
    return redirect("maintenance:complain_list")
   

def complain_approve(request, pk):
    # Check if user has permission to approve
    can_approve = request.user.has_perm('core.can_approve_complaint') or request.user.groups.filter(name='Approvers').exists()

    if not can_approve:
        raise PermissionDenied("You don't have permission to approve complaints. Only Approvers/Management can approve.")

    logger = logging.getLogger(__name__)

    if request.method == 'POST':
        logger.info(f"\n{'='*60}")
        logger.info(f"APPROVAL PROCESS STARTED")
        logger.info(f"{'='*60}")

        user = CustomUser.objects.get(pk=request.user.id)
        issue = MachineIssue.objects.get(pk=pk)
        status = request.POST.get("status")
        comment = request.POST.get('man-remarks', '')

        logger.info(f"User: {user.username}")
        logger.info(f"Issue ID: {issue.pk}")
        logger.info(f"Ticket #: {issue.ticket_num}")
        logger.info(f"Current Status: {issue.status}")
        logger.info(f"New Status: {status}")
        logger.info(f"Comment: {comment}")

        # Update issue status
        if status == 'Approved':
            issue.status = MachineIssue.STATUS_APPROVED
        else:
            issue.status = MachineIssue.STATUS_REJECTED

        issue.save()
        logger.info(f"Issue status updated to: {issue.status}")
        notify(Notification.EVENT_APPROVED if issue.status == MachineIssue.STATUS_APPROVED
               else Notification.EVENT_REJECTED, issue, request.user, {'comment': comment})
        
        # Create or update approval record
        try:
            approval, created = MachineIssueApproval.objects.get_or_create(
                complain_id=issue,
                defaults={
                    'user_id': user,
                    'comment': comment,
                }
            )
            
            if not created:
                # Update existing approval
                approval.user_id = user
                approval.comment = comment
                approval.save()
                print(f"✓ Updated existing approval record")
            else:
                print(f"✓ Created new approval record")
            
            print(f"Approval ID: {approval.pk}")
            print(f"Approval Date: {approval.date_time}")
            print(f"Approver: {approval.user_id.username}")
            print(f"Comment saved: {approval.comment}")
            
            # Verify it's accessible
            test_approval = MachineIssueApproval.objects.get(complain_id=issue)
            print(f"✓ Verification: Approval can be retrieved from database")
            
            # Test the reverse relation
            try:
                test_reverse = issue.issue_remarks
                print(f"✓ Verification: Reverse relation works - issue.issue_remarks exists")
            except Exception as e:
                print(f"✗ Warning: Reverse relation issue - {e}")
        
        except Exception as e:
            print(f"✗ ERROR saving approval: {str(e)}")
            import traceback
            traceback.print_exc()
        
        print(f"{'='*60}\n")

    return redirect('maintenance:complain_list')

def complain_edit(request, pk):
    
    try:
        user = CustomUser.objects.get(pk=request.user.id)
        print(request.user.id)
    
    except CustomUser.DoesNotExist:
        return redirect("User:login")

    issue = MachineIssue.objects.get(pk=pk)
    equipments = Equipment.objects.all()
    
    priority_choice = (
        ('HIGH', 'H'),
        ('MODERATE', 'M'),
        ('LOW', 'L')
    )
 
    type_choices = (
        ('CORRECTIVE', 'C'),
        ('PREVENTIVE', 'P'),
        ('BREAKDOWN', 'B')
    )

    if request.method == 'POST':
        equipment_id = request.POST['machine-select']
        machine_id = request.POST['machine-num-select']
        date_time = request.POST['date-time']
        machine_section = request.POST['machine-section']
        malfunction_part = request.POST['malfunction-part']
        machine_hours = request.POST['machine-hours']
        priority = request.POST["issue-priority"]
        description = request.POST['malfunction-desc']
        images = request.FILES.getlist('machine-images[]')
        issue_type = request.POST["issue-type"]

        selected_priority = next((key for key, value in dict(priority_choice).items() if value==priority), None)

        selected_type = next((key for key, value in dict(type_choices).items() if value==issue_type), None)

        if equipment_id:
            equipment_id = Equipment.objects.get(pk=equipment_id)
        
        if machine_id:
            machine_id = Machines.objects.get(pk=machine_id)

        #write code for handling exceptions

        issue = MachineIssue(
            user = user,
            equipment = equipment_id,
            machine_id = machine_id,
            date_time = date_time,
            description=description,
            machine_hours = machine_hours,
            priority=selected_priority,
            type = selected_type,
            # machine_section=machine_section,
            # malfunction_part = malfunction_part,
        )
        
        issue.save()  

        for image in images:
            image_model = ImageModel.objects.create(image=image)
            issue.image.add(image_model) 

        

        
        return redirect('maintenance:complain_list')



    return render(request, 'maintenance/complain-form.html', {'equipment': equipments, 'issue':issue})


@login_required
def temporary_issue_review_list(request):
    """
    List all temporary issues that need engineer review
    Only accessible to Engineers and Approvers
    """
    # Check permissions
    is_approver = request.user.has_perm('core.can_approve_complaint') or request.user.groups.filter(name='Approvers').exists()
    is_engineer = request.user.has_perm('core.can_review_complaint') or request.user.groups.filter(name='Engineers').exists()

    if not (is_approver or is_engineer):
        raise PermissionDenied("Access denied. Only Engineers and Management can review temporary issues.")

    # Get all temporary issues with related data
    temp_issues = TemporaryIssue.objects.select_related(
        'user', 'equipment', 'machine', 'reviewed_by', 'promoted_issue'
    ).order_by('reviewed', '-created_at')

    # Calculate statistics
    total_issues = temp_issues.count()
    pending_review = temp_issues.filter(reviewed=False).count()
    reviewed = temp_issues.filter(reviewed=True, promoted_to_issuelist=False).count()
    promoted = temp_issues.filter(promoted_to_issuelist=True).count()

    context = {
        'temp_issues': temp_issues,
        'total_issues': total_issues,
        'pending_review': pending_review,
        'reviewed': reviewed,
        'promoted': promoted,
        'is_approver': is_approver,
        'is_engineer': is_engineer,
    }

    print(f"\n{'='*60}")
    print(f"TEMPORARY ISSUE REVIEW LIST")
    print(f"{'='*60}")
    print(f"User: {request.user.username}")
    print(f"Is Engineer: {is_engineer}")
    print(f"Is Approver: {is_approver}")
    print(f"Total Issues: {total_issues}")
    print(f"Pending Review: {pending_review}")
    print(f"Promoted: {promoted}")
    print(f"{'='*60}\n")

    return render(request, "maintenance/temporary-issue-list.html", context)


@login_required
def temporary_issue_review_detail(request, pk):
    """
    Review and promote individual temporary issues
    Only accessible to Engineers and Approvers
    """
    # Check permissions
    is_approver = request.user.has_perm('core.can_approve_complaint') or request.user.groups.filter(name='Approvers').exists()
    is_engineer = request.user.has_perm('core.can_review_complaint') or request.user.groups.filter(name='Engineers').exists()

    if not (is_approver or is_engineer):
        raise PermissionDenied("Access denied. Only Engineers and Management can review temporary issues.")

    temp_issue = get_object_or_404(
        TemporaryIssue.objects.select_related('user', 'equipment', 'machine', 'reviewed_by', 'promoted_issue'),
        pk=pk
    )

    # Faults that already apply to this machine (or the whole equipment if no machine was given)
    machine = temp_issue.machine
    if machine:
        issue_lists = FaultLibrary.for_machine(machine)
        machine_sections = list(machine.machine_section.order_by('section_name').values_list('section_name', flat=True))
    else:
        issue_lists = FaultLibrary.objects.filter(equipment=temp_issue.equipment)
        machine_sections = []
    form_errors = []

    if request.method == 'POST':
        action = request.POST.get('action')

        # Get current engineer
        try:
            engineer = Employee.objects.get(user=request.user)
        except Employee.DoesNotExist:
            return render(request, 'user/error/404.html', {'error': 'You must be an employee to review issues'})

        print(f"\n{'='*60}")
        print(f"TEMPORARY ISSUE REVIEW SUBMISSION")
        print(f"{'='*60}")
        print(f"Temp Issue ID: {temp_issue.pk}")
        print(f"Action: {action}")
        print(f"Reviewer: {engineer.name}")

        if action == 'mark_reviewed':
            # Just mark as reviewed without promoting
            temp_issue.reviewed = True
            temp_issue.reviewed_by = engineer
            temp_issue.engineer_notes = request.POST.get('engineer_notes', '')
            temp_issue.save()
            print(f"✓ Marked as reviewed (not promoted)")
            print(f"{'='*60}\n")
            return redirect('maintenance:temp_issue_list')

        elif action == 'promote_new':
            # Create a new Fault Library entry; manufacturer-specific only if the engineer ticks it
            new_issue = FaultLibrary(
                equipment=temp_issue.equipment,
                manufacturer=machine.manufacturer if machine and request.POST.get('maker_specific') else None,
                fault_description=request.POST.get('fault_description', ''),
                fault_category=request.POST.get('fault_category', ''),
                machine_section=request.POST.get('machine_section') or None,
                fault_effect=request.POST.get('fault_effect') or None,
                restart_procedure=request.POST.get('restart_procedure') or None,
            )
            try:
                new_issue.full_clean()
            except ValidationError as e:
                form_errors = [f"{field.replace('_', ' ').capitalize()}: {msg}"
                               for field, msgs in e.message_dict.items() for msg in msgs]
            else:
                new_issue.save()

                temp_issue.reviewed = True
                temp_issue.reviewed_by = engineer
                temp_issue.promoted_to_issuelist = True
                temp_issue.promoted_issue = new_issue
                temp_issue.engineer_notes = request.POST.get('engineer_notes', '')
                temp_issue.save()

                print(f"✓ Created new Fault Library entry (ID: {new_issue.pk})")
                print(f"{'='*60}\n")
                return redirect('maintenance:temp_issue_list')

        elif action == 'link_existing':
            # Link to an existing Fault Library entry
            existing_issue_id = request.POST.get('existing_issue_id')

            if not existing_issue_id:
                return render(request, 'user/error/404.html', {'error': 'Please select an existing issue'})

            existing_issue = get_object_or_404(issue_lists, pk=existing_issue_id)

            temp_issue.reviewed = True
            temp_issue.reviewed_by = engineer
            temp_issue.promoted_to_issuelist = True
            temp_issue.promoted_issue = existing_issue
            temp_issue.engineer_notes = request.POST.get('engineer_notes', '')
            temp_issue.save()

            print(f"✓ Linked to existing Fault Library entry (ID: {existing_issue.pk})")
            print(f"{'='*60}\n")
            return redirect('maintenance:temp_issue_list')

        else:
            return render(request, 'user/error/404.html', {'error': 'Invalid action'})

    # GET request (or invalid new fault) - show review form
    context = {
        'temp_issue': temp_issue,
        'issue_lists': issue_lists,
        'machine_sections': machine_sections,
        'category_choices': FaultLibrary.CATEGORY_CHOICES,
        'form_errors': form_errors,
        'posted': request.POST if form_errors else {},
        'is_approver': is_approver,
        'is_engineer': is_engineer,
    }

    return render(request, 'maintenance/temporary-issue-review.html', context)



