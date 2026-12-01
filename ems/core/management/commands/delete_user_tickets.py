"""
Delete every complaint raised by one person, with everything attached to it.

    python manage.py delete_user_tickets Maaz            # dry run: lists the person and their tickets
    python manage.py delete_user_tickets Maaz --confirm  # deletes them

The person is matched by login username (exact, case-insensitive) or, failing that, by employee name
(contains, case-insensitive). If more than one person matches, nothing is deleted: re-run with the
exact username shown in the list.

Per ticket this removes the closing record, engineer review, approval remark, work sessions,
escalations and quick-review comments, then the ticket itself. The user account is not touched.
Deleted data can only be recovered from a database backup.
"""
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from core.models import Employee, IssueClosing, MachineIssue, MachineIssueReview


class Command(BaseCommand):
    help = 'Delete all complaints raised by one user (dry run unless --confirm)'

    def add_arguments(self, parser):
        parser.add_argument('who', help='Login username, or part of the employee name')
        parser.add_argument('--confirm', action='store_true', help='Actually delete (otherwise only report)')

    def handle(self, *args, who, confirm, **options):
        employees = Employee.objects.filter(user__username__iexact=who).select_related('user')
        if not employees.exists():
            employees = Employee.objects.filter(name__icontains=who).select_related('user')
        if not employees.exists():
            raise CommandError(f'No employee with username or name matching "{who}".')
        if employees.count() > 1:
            lines = '\n'.join(f'  username={e.user.username!r}  name={e.name!r}  '
                              f'tickets={MachineIssue.objects.filter(user=e).count()}' for e in employees)
            raise CommandError(f'More than one person matches "{who}":\n{lines}\n'
                               'Nothing deleted. Re-run with the exact username.')
        employee = employees.get()

        issues = MachineIssue.objects.filter(user=employee).order_by('date_time')
        self.stdout.write(f'Employee: {employee.name} (username {employee.user.username})')
        self.stdout.write(f'Tickets raised: {issues.count()}')
        for issue in issues:
            self.stdout.write(f'  {issue.ticket_num or "(no number)":<15} {issue.get_status_display():<25} '
                              f'{issue.date_time:%Y-%m-%d}  {issue.machine_id}')

        if not issues.exists():
            return
        if not confirm:
            self.stdout.write(self.style.WARNING('\nDry run - nothing deleted. Re-run with --confirm to delete '
                                                 'these tickets. Take a database backup first.'))
            return

        with transaction.atomic():
            reviews = MachineIssueReview.objects.filter(issue__in=issues)
            # IssueClosing -> review is DO_NOTHING and review -> issue is PROTECT, so delete in this order;
            # approval remarks, work sessions, escalations and comments cascade with the ticket.
            IssueClosing.objects.filter(issueReview__in=reviews).delete()
            reviews.delete()
            temp_issues = {i.temporary_issue for i in issues if i.temporary_issue_id}
            count = issues.count()
            issues.delete()
            # Drop unreviewed new-fault reports that no remaining ticket uses
            for temp in temp_issues:
                if not temp.reviewed and not temp.machine_issues.exists():
                    temp.delete()

        self.stdout.write(self.style.SUCCESS(f'\nDeleted {count} ticket(s) raised by {employee.name}.'))
