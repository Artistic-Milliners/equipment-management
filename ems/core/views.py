"""Notification endpoints: service worker, push subscription, polling, and opening an alert."""
import json

from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.http import HttpResponse, HttpResponseBadRequest, JsonResponse
from django.shortcuts import get_object_or_404, redirect
from django.template.loader import render_to_string
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_POST

from .models import Notification, PushSubscription
from .notifications import action_counts, action_total, target_url, unread_count, unread_issue_ids


@require_GET
def service_worker(request):
    """Served from the site root (not /static/) so the worker controls every page."""
    response = HttpResponse(render_to_string('core/sw.js', request=request),
                            content_type='application/javascript')
    response['Service-Worker-Allowed'] = '/'
    response['Cache-Control'] = 'no-cache'
    return response


@login_required
@require_POST
def subscribe(request):
    try:
        data = json.loads(request.body or '{}')
        endpoint = data['endpoint']
        keys = data['keys']
        p256dh, auth = keys['p256dh'], keys['auth']
    except (ValueError, KeyError, TypeError):
        return HttpResponseBadRequest('Invalid subscription')
    if not endpoint.startswith('https://'):
        return HttpResponseBadRequest('Invalid endpoint')
    PushSubscription.objects.update_or_create(
        endpoint=endpoint,
        defaults={'user': request.user, 'p256dh': p256dh, 'auth': auth,
                  'user_agent': request.META.get('HTTP_USER_AGENT', '')[:300]},
    )
    return JsonResponse({'status': 'subscribed'})


@login_required
@require_POST
def unsubscribe(request):
    try:
        endpoint = json.loads(request.body or '{}').get('endpoint', '')
    except ValueError:
        return HttpResponseBadRequest('Invalid body')
    PushSubscription.objects.filter(user=request.user, endpoint=endpoint).delete()
    return JsonResponse({'status': 'unsubscribed'})


@never_cache
@login_required
@require_GET
def poll(request):
    cards = action_counts(request.user)
    items = [{
        'id': n.pk,
        'title': n.title,
        'body': n.body,
        'event': n.event,
        'unread': n.read_at is None,
        'created': timezone.localtime(n.created_at).strftime('%d %b, %H:%M'),
        'url': f'/notifications/{n.pk}/open/',
    } for n in Notification.objects.filter(recipient=request.user)[:10]]
    return JsonResponse({
        'unread': unread_count(request.user),
        'items': items,
        'actions': {c['key']: c['count'] for c in cards},
        'action_total': action_total(cards),
        'unread_issue_ids': sorted(unread_issue_ids(request.user)),
    })


@login_required
@require_POST
def read_all(request):
    Notification.objects.filter(recipient=request.user, read_at__isnull=True).update(read_at=timezone.now())
    return JsonResponse({'status': 'ok'})


@login_required
def open_notification(request, pk):
    note = get_object_or_404(Notification.objects.select_related('issue'), pk=pk, recipient=request.user)
    if note.issue_id:
        # Opening one alert clears every unread alert about the same ticket
        Notification.objects.filter(recipient=request.user, issue_id=note.issue_id,
                                    read_at__isnull=True).update(read_at=timezone.now())
    elif note.read_at is None:
        note.read_at = timezone.now()
        note.save(update_fields=['read_at'])
    return redirect(target_url(request.user, note.issue))


@require_GET
def manifest(request):
    """Web app manifest: makes EMS installable ("Add to Home Screen" / "Install app")."""
    response = HttpResponse(render_to_string('core/manifest.webmanifest', request=request),
                            content_type='application/manifest+json')
    response['Cache-Control'] = 'no-cache'
    return response


@require_GET
def offline(request):
    """Shown by the service worker when the installed app is opened without a connection to the server."""
    return HttpResponse(render_to_string('core/offline.html', request=request))
