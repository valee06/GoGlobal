from django.urls import path

from . import views

app_name = "exchange"

urlpatterns = [
    # Вузы
    path("universities/", views.university_list, name="university_list"),
    path("universities/create/", views.university_create, name="university_create"),
    path("universities/<int:pk>/edit/", views.university_edit, name="university_edit"),
    path("universities/<int:pk>/archive/", views.university_archive, name="university_archive"),
    path("universities/<int:pk>/archive/confirm/", views.university_archive_confirm, name="university_archive_confirm",),

    # Маршруты 
    path("routes/", views.route_list, name="route_list"),
    path("routes/create/", views.route_create, name="route_create"),
    path("routes/<int:pk>/edit/", views.route_edit, name="route_edit"),
    path("routes/<int:pk>/archive/", views.route_archive, name="route_archive"),
        path(
        "routes/<int:pk>/",
        views.route_detail,
        name="route_detail",
    ),
    path(
        "routes/<int:pk>/archive/confirm/",
        views.route_archive_confirm,
        name="route_archive_confirm",
    ),

    # Пункты чек-листа 
    path("routes/<int:route_pk>/items/create/", views.checklist_item_create, name="item_create"),
    path("items/<int:pk>/edit/", views.checklist_item_edit, name="item_edit"),
    path("items/<int:pk>/archive/", views.checklist_item_archive, name="item_archive"),
        path(
        "items/<int:pk>/archive/confirm/",
        views.checklist_item_archive_confirm,
        name="item_archive_confirm",
    ),

    # Студенты куратора и участие 
    path("students/", views.student_list, name="student_list"),
    path("students/<int:student_id>/participation/create/", views.participation_create, name="participation_create"),
    path("participations/<int:pk>/edit/", views.participation_edit, name="participation_edit"),
    path("participations/<int:pk>/advance/", views.participation_advance_stage, name="participation_advance"),
    path("participations/<int:pk>/complete/", views.participation_complete, name="participation_complete"),
        path(
        "participations/<int:pk>/advance/confirm/",
        views.participation_advance_confirm,
        name="participation_advance_confirm",
    ),

    # buddy 
    path("participations/<int:pk>/assign-buddy/", views.assign_buddy_view, name="assign_buddy"),
    path("assignments/<int:pk>/end/", views.end_assignment_view, name="end_assignment"),
    path("my-buddy/", views.my_buddy, name="my_buddy"),
    path("wards/", views.buddy_wards, name="buddy_wards"),

     # Персональные задачи
    path("tasks/", views.my_task_list, name="my_tasks"),
    path("participations/<int:pk>/tasks/", views.participation_task_list, name="participation_tasks"),
    path("participations/<int:participation_pk>/tasks/assign/", views.task_assign, name="task_assign"),
    path("tasks/<int:pk>/", views.task_detail, name="task_detail"),
    path("tasks/<int:pk>/deadline/", views.task_deadline_edit, name="task_deadline"),
    path("tasks/<int:pk>/submit/", views.task_submit, name="task_submit"),
    path("tasks/<int:pk>/review/", views.task_review, name="task_review"),
]