"""
Send a complaint back to Pending, as if it had just been raised: removes the engineer review and
everything that followed it.

    python manage.py reset_ticket <ticket_num>            # dry run: shows what would be removed
    python manage.py reset_ticket <ticket_num> --confirm  # does it

Removed: engineer review (MachineIssueReview), its closing record (IssueClosing), approval remark,
work sessions (timer history), escalations, quick-review comments, the engineer-identified fault,
and every quick-review / feedback / documentation / closure timestamp and metric.
If the department was set by an engineer accepting an untagged complaint, it is cleared again so
Electrical and Mechanical both see it. The reporter's own details, photos and tagged department stay.
"""
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from core.models import IssueClosing, MachineIssue, MachineIssueApproval, MachineIssueReview


RESET_FIELDS = [
    'quick_review_timestamp', 'user_confirmation_timestamp', 'documentation_timestamp', 'closure_timestamp',
    'total_downtime_hours', 'engineer_response_hours', 'user_response_hours', 'documentation_hours',
    'closure_hours',
]


class Command(BaseCommand):
    help = 'Send a complaint back to Pending and remove its engineer review (dry run unless --confirm)'

    def add_arguments(self, parser):
        parser.add_argument('ticket_num', help='Ticket number as shown on the complaint, e.g. 3-12-45')
        parser.add_argument('--confirm', action='store_true', help='Apply the reset (otherwise only report)')

    def handle(self, *args, ticket_num, confirm, **options):
        issues = MachineIssue.objects.filter(ticket_num=ticket_num)
        if not issues.exists():
            raise CommandError(f'No complaint with ticket number "{ticket_num}".')
        if issues.count() > 1:
            raise CommandError(f'{issues.count()} complaints share ticket number "{ticket_num}"; fix that first.')
        issue = issues.get()

        review = MachineIssueReview.objects.filter(issue=issue).first()
        closing = IssueClosing.objects.filter(issueReview=review).first() if review else None
        approval = MachineIssueApproval.objects.filter(complain_id=issue).first()
        sessions = issue.work_sessions.all()
        escalations = issue.escalations.all()
        comments = issue.quick_review_comments.all()
        clear_acceptance = issue.accepted_by_id is not None

        self.stdout.write(f'Ticket {issue.ticket_num} (id {issue.pk}) - status "{issue.get_status_display()}"')
        self.stdout.write(f'  engineer review        : {"yes (by " + review.reviewer.name + ")" if review else "none"}')
        self.stdout.write(f'  closing record         : {"yes" if closing else "none"}')
        self.stdout.write(f'  approval remark        : {"yes" if approval else "none"}')
        self.stdout.write(f'  work sessions          : {sessions.count()}')
        self.stdout.write(f'  escalations            : {escalations.count()}')
        self.stdout.write(f'  quick-review comments  : {comments.count()}')
        self.stdout.write(f'  engineer-set fault     : {issue.selected_issue or issue.temporary_issue or "none"}')
        if clear_acceptance:
            self.stdout.write(f'  department acceptance  : {issue.error_department} by {issue.accepted_by} '
                              f'-> cleared (back to Electrical / Mechanical)')
        self.stdout.write('  status                 -> Pending, all review/closure timestamps cleared')

        if not confirm:
            self.stdout.write(self.style.WARNING('\nDry run - nothing changed. Re-run with --confirm to apply.'))
            return

        with transaction.atomic():
            # IssueClosing points at the review with DO_NOTHING, so it must go first
            if closing:
                closing.delete()
            if review:
                review.delete()
            if approval:
                approval.delete()
            sessions.delete()
            escalations.delete()
            comments.delete()

            temp = issue.temporary_issue
            issue.selected_issue = None
            issue.temporary_issue = None
            for field in RESET_FIELDS:
                setattr(issue, field, None)
            if clear_acceptance:
                issue.error_department = None
                issue.accepted_by = None
                issue.accepted_at = None
            issue.status = MachineIssue.STATUS_PENDING
            issue.save()

            # Drop an unreviewed new-fault report the engineer raised that nothing else uses
            if temp and not temp.reviewed and not temp.machine_issues.exists():
                temp.delete()

        self.stdout.write(self.style.SUCCESS(f'\nTicket {issue.ticket_num} is back to Pending.'))
