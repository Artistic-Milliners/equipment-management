from django.conf import settings
from core.access import visible_machines


def side_bar(request):
    # Group the machines this user may see under their equipment type
    eq_map = {}
    machines = visible_machines(request.user).select_related('type_of_machine').order_by('type_of_machine__name', 'name')
    for machine in machines:
        eq_map.setdefault(machine.type_of_machine, []).append(machine)
    return {
        'equipments':eq_map
    }

def base_api_url(request):
    return {
        'API_BASE_URL': settings.API_BASE_URL,
        'API_PORT': settings.API_PORT
    }


def notifications(request):
    """Header bell / sidebar badge counts and the push key, on every page for logged-in users."""
    user = getattr(request, 'user', None)
    if user is None or not user.is_authenticated:
        return {}
    from core.notifications import action_counts, action_total, unread_count
    return {
        'VAPID_PUBLIC_KEY': settings.VAPID_PUBLIC_KEY,
        'notif_unread': unread_count(user),
        'notif_action_total': action_total(action_counts(user)),
    }
