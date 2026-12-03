from django.contrib import admin
from django.urls import include, path

from accounts import views as account_views


urlpatterns = [
    path("admin/", admin.site.urls),
    path("auth/", include("accounts.urls")),
    path("", account_views.entry_page, name="welcome"),
    path("dashboard/", account_views.home, name="home"),
    path("profile/student/", account_views.profile_student, name="profile_student"),
    path("profile/buddy/", account_views.profile_buddy, name="profile_buddy"),
    path("profile/consent/revoke/", account_views.consent_revoke, name="consent_revoke"),
    path("exchange/", include("exchange.urls")),
    path("ai/", include("ai.urls")),
    path("notifications/", include("reminders.urls")),
]
