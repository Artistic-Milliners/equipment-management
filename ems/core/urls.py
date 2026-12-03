from django.urls import path

from . import views

app_name = 'notifications'

urlpatterns = [
    path('sw.js', views.service_worker, name='service_worker'),
    path('manifest.webmanifest', views.manifest, name='manifest'),
    path('offline/', views.offline, name='offline'),
    path('notifications/subscribe/', views.subscribe, name='subscribe'),
    path('notifications/unsubscribe/', views.unsubscribe, name='unsubscribe'),
    path('notifications/poll/', views.poll, name='poll'),
    path('notifications/read-all/', views.read_all, name='read_all'),
    path('notifications/<int:pk>/open/', views.open_notification, name='open'),
]
