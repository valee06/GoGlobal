from django.urls import path

from . import views

app_name = "ai"

urlpatterns = [
    path("", views.workspace, name="home"),
    path("participations/<int:participation_pk>/", views.ask, name="ask"),
]
