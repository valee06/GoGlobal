from accounts.analytics import queue_goal
from django.utils.translation import gettext as ui_gettext
from django.urls import reverse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST
from django.views.decorators.cache import never_cache

from accounts.decorators import curator_required
from django.contrib.auth.decorators import login_required
from accounts.models import BuddyProfile, StudentProfile, User

from . import services
from .forms import (AssignBuddyForm, ChecklistItemForm, HelpRoutingForm,
                    InstructionForm, InstructionRouteForm, ParticipationForm, ProblemCategoryForm,
                    ResponsibleContactForm, RouteForm, TaskAssignForm,
                    TaskDeadlineForm, TaskReviewForm, TaskSubmitForm,
                    UniversityForm)
from .models import (BuddyAssignment, ChecklistItem, ExchangeParticipation,
                     ExchangeRoute, HelpRouting, Instruction,
                     InstructionStatus, PersonalTask, ProblemCategory,
                     ResponsibleContact, TaskStatus, University)
from .timezones import stage_zoneinfo, task_zoneinfo
from .permissions import (buddy_has_active_ward_on_route, can_assign_item,
                          can_create_shared_item, can_edit_participation,
                          can_edit_shared_item, can_view_task,
                          is_active_buddy, is_active_curator,
                          is_responsible_for_task)

from django.db.models import Prefetch
from .models import Stage

from django.db import IntegrityError, transaction
from django.contrib import messages

from django.utils.translation import gettext as _

def _forbidden(request, message="Это действие вам недоступно."):
    return render(request, "auth/form.html", {
        "heading": ui_gettext('Недостаточно прав'), "message": ui_gettext(message),
    }, status=403)


# Вузы 

@curator_required
def university_list(request):
    universities = University.objects.filter(
        is_archived=False,
    ).order_by("name", "pk")

    return render(
        request,
        "exchange/universities.html",
        {"objects": universities},
    )


@curator_required
def university_create(request):
    if request.method == "POST":
        form = UniversityForm(request.POST)
        if form.is_valid():
            university = form.save()

            messages.success(
                request,
                _("Вуз «%(name)s» добавлен.") % {
                    "name": university.name,
                },
            )

            return redirect("exchange:university_list")
    else:
        form = UniversityForm()

    return render(request, "auth/form.html", {
        "heading": _("Новый вуз"),
        "form": form,
        "button": _("Сохранить"),
    })


@curator_required
def university_edit(request, pk):
    university = get_object_or_404(
        University,
        pk=pk,
        is_archived=False,
    )

    if request.method == "POST":
        form = UniversityForm(request.POST, instance=university)
        if form.is_valid():
            university = form.save()

            messages.success(
                request,
                _("Изменения вуза «%(name)s» сохранены.") % {
                    "name": university.name,
                },
            )

            return redirect("exchange:university_list")
    else:
        form = UniversityForm(instance=university)

    return render(request, "auth/form.html", {
        "heading": _("Редактировать вуз"),
        "form": form,
        "button": _("Сохранить"),
    })


@require_POST
@curator_required
def university_archive(request, pk):
    university = get_object_or_404(University, pk=pk)

    university.is_archived = True
    university.save(update_fields=["is_archived"])

    messages.success(
        request,
        _("Вуз «%(name)s» архивирован.") % {
            "name": university.name,
        },
    )

    return redirect("exchange:university_list")


# ---------- Маршруты (FR-30) ----------

@curator_required
def route_list(request):
    routes = (
        ExchangeRoute.objects
        .filter(is_archived=False)
        .select_related("from_university", "to_university")
        .order_by("name", "pk")
    )

    return render(
        request,
        "exchange/routes.html",
        {"objects": routes},
    )


@curator_required
def route_create(request):
    if request.method == "POST":
        form = RouteForm(request.POST)
        if form.is_valid():
            route = form.save()

            messages.success(
                request,
                _("Маршрут «%(name)s» добавлен.") % {
                    "name": route.name,
                },
            )

            return redirect("exchange:route_list")
    else:
        form = RouteForm()

    return render(request, "auth/form.html", {
        "heading": _("Новый маршрут"),
        "form": form,
        "button": _("Сохранить"),
    })


@curator_required
def route_edit(request, pk):
    route = get_object_or_404(
        ExchangeRoute,
        pk=pk,
        is_archived=False,
    )

    if request.method == "POST":
        form = RouteForm(request.POST, instance=route)
        if form.is_valid():
            route = form.save()

            messages.success(
                request,
                _("Изменения маршрута «%(name)s» сохранены.") % {
                    "name": route.name,
                },
            )

            return redirect("exchange:route_list")
    else:
        form = RouteForm(instance=route)

    return render(request, "auth/form.html", {
        "heading": _("Редактировать маршрут"),
        "form": form,
        "button": _("Сохранить"),
    })


@require_POST
@curator_required
def route_archive(request, pk):
    route = get_object_or_404(
        ExchangeRoute,
        pk=pk,
        is_archived=False,
    )

    if route.participations.filter(is_completed=False).exists():
        return render(
            request,
            "exchange/route_archive_confirm.html",
            {
                "route": route,
                "has_active_participations": True,
            },
            status=409,
        )

    route.is_archived = True
    route.save(update_fields=["is_archived"])

    messages.success(
        request,
        _("Маршрут «%(name)s» архивирован.") % {
            "name": route.name,
        },
    )

    return redirect("exchange:route_list")

# Пункты чек-листа

@login_required
def checklist_item_create(request, route_pk):
    route = get_object_or_404(
        ExchangeRoute,
        pk=route_pk,
        is_archived=False,
    )
    # куратор — любые пункты;
    # buddy — только этапа stay на маршрутах своих действующих подопечных
    if not can_create_shared_item(request.user, route):
        return _forbidden(request)
    buddy_mode = not is_active_curator(request.user)

    item = ChecklistItem(route=route)
    if buddy_mode:
        item.stage = Stage.STAY

    if request.method == "POST":
        form = ChecklistItemForm(request.POST, instance=item,
                                 buddy_mode=buddy_mode)

        if form.is_valid() and _save_checklist_item(form):
            messages.success(
                request,
                _("Пункт чек-листа добавлен."),
            )
            return redirect("exchange:route_detail", pk=route.pk)
    else:
        form = ChecklistItemForm(instance=item, buddy_mode=buddy_mode)

    return render(
        request,
        "auth/form.html",
        {
            "heading": _("Новый пункт — %(route)s") % {
                "route": route.name,
            },
            "form": form,
            "button": _("Добавить пункт"),
            "checklist_route": route,
        },
    )

@login_required
def checklist_item_edit(request, pk):
    item = get_object_or_404(
        ChecklistItem.objects.select_related("route"),
        pk=pk,
        is_archived=False,
        route__is_archived=False,
    )
    # buddy редактирует только пункты этапа stay маршрутов своих подопечных
    if not can_edit_shared_item(request.user, item):
        return _forbidden(request)
    buddy_mode = not is_active_curator(request.user)

    if request.method == "POST":
        form = ChecklistItemForm(request.POST, instance=item,
                                 buddy_mode=buddy_mode)

        if form.is_valid() and _save_checklist_item(form):
            messages.success(
                request,
                _("Изменения пункта чек-листа сохранены."),
            )
            return redirect(
                "exchange:route_detail",
                pk=item.route_id,
            )
    else:
        form = ChecklistItemForm(instance=item, buddy_mode=buddy_mode)

    return render(
        request,
        "auth/form.html",
        {
            "heading": _("Редактировать пункт чек-листа"),
            "form": form,
            "button": _("Сохранить"),
            "checklist_route": item.route,
        },
    )


@require_POST
@curator_required
def checklist_item_archive(request, pk):
    item = get_object_or_404(
        ChecklistItem,
        pk=pk,
        is_archived=False,
        route__is_archived=False,
    )

    item.is_archived = True
    item.save(update_fields=["is_archived"])
    messages.success(
        request,
        _("Пункт чек-листа архивирован."),
    )

    return redirect(
        "exchange:route_detail",
        pk=item.route_id,
    )


# Студенты куратора и участие 

@curator_required
def student_list(request):
    active_participations = (
        ExchangeParticipation.objects
        .filter(is_completed=False)
        .select_related("route")
        .prefetch_related(
            Prefetch(
                "buddy_assignments",
                queryset=(
                    BuddyAssignment.objects
                    .filter(ended_at__isnull=True)
                    .select_related("buddy")
                ),
                to_attr="ui_buddy_assignments",
            )
        )
    )

    profiles = (
        request.user.students
        # в списке закреплённых студент без подтверждённой почты не отображается
        .filter(user__email_verified=True)
        .select_related("user")
        .prefetch_related(
            Prefetch(
                "user__participations",
                queryset=active_participations,
                to_attr="active_participations",
            )
        )
        .order_by("user__email")
    )

    for profile in profiles:
        for participation in profile.user.active_participations:
            participation.ui_progress = _progress_rows(
                participation,
                Stage.values,
            )   

    return render(
        request,
        "exchange/students.html",
        {"profiles": profiles},
    )


@curator_required
def participation_create(request, student_id):
    student = get_object_or_404(User, pk=student_id, role=User.Role.STUDENT)
    profile, profile_created = StudentProfile.objects.get_or_create(
        user=student,
    )
    # FR-29: участие создаётся только для СВОЕГО студента
    if profile.curator_id != request.user.id:
        return _forbidden(request, ui_gettext('Этот студент закреплён за другим куратором.'))
    if not student.email_verified:
        return _forbidden(
            request,
            ui_gettext('Студент ещё не подтвердил почту — участие можно будет создать после подтверждения.'))
    if request.method == "POST":
        form = ParticipationForm(request.POST)
        if form.is_valid():
            p = form.save(commit=False)
            p.student = student      # закрытые поля назначает сервер
            p.curator = request.user  
            p.save()
            return redirect("exchange:student_list")
    else:
        form = ParticipationForm()
    return render(request, "auth/form.html", {
        "heading": _("Новое участие — %(email)s") % {
            "email": student.email,
        },
        "form": form,
        "button": _("Создать"),
    })


@curator_required
def participation_edit(request, pk):
    p = get_object_or_404(ExchangeParticipation, pk=pk)
    if not can_edit_participation(request.user, p):
        return _forbidden(request)
    if request.method == "POST":
        form = ParticipationForm(request.POST, instance=p)
        if form.is_valid():
            new_route = form.cleaned_data["route"]
            try:
                services.change_route(request.user, p, new_route)
            except (services.PermissionDenied_, ValueError) as e:
                return _forbidden(request, str(e))
            return redirect("exchange:student_list")
    else:
        form = ParticipationForm(instance=p)
    return render(request, "auth/form.html", {
        "heading": _("Участие — %(email)s") % {
            "email": p.student.email,
        },
        "form": form,
        "button": _("Сохранить"),
    })


@require_POST
@curator_required
def participation_advance_stage(request, pk):
    p = get_object_or_404(ExchangeParticipation, pk=pk)
    try:
        services.advance_stage(request.user, p)
    except services.PermissionDenied_:
        return _forbidden(request)
    except ValueError as e:
        return _forbidden(request, str(e))
    return redirect("exchange:student_list")


@require_POST
@curator_required
def participation_complete(request, pk):
    p = get_object_or_404(ExchangeParticipation, pk=pk)
    try:
        services.complete_exchange(request.user, p)
    except services.PermissionDenied_:
        return _forbidden(request)
    return redirect("exchange:student_list")


# Назначение buddy

@curator_required
def assign_buddy_view(request, pk):
    """Единственный легальный путь назначить buddy — через сервис."""
    p = get_object_or_404(ExchangeParticipation, pk=pk)
    if not can_edit_participation(request.user, p):
        return _forbidden(request)
    if request.method == "POST":
        form = AssignBuddyForm(request.POST)
        if form.is_valid():
            try:
                services.assign_buddy(request.user, p, form.cleaned_data["buddy"])
            except (services.PermissionDenied_, ValueError) as e:
                return _forbidden(request, str(e))
            return redirect("exchange:student_list")
    else:
        form = AssignBuddyForm()
    return render(request, "auth/form.html", {
        "heading": _("Назначить buddy — %(email)s") % {
            "email": p.student.email,
        },
        "form": form,
        "button": _("Назначить"),
    })


@require_POST
@curator_required
def end_assignment_view(request, pk):
    assignment = get_object_or_404(BuddyAssignment, pk=pk, ended_at__isnull=True)
    try:
        services.end_assignment(request.user, assignment)
    except services.PermissionDenied_:
        return _forbidden(request)
    return redirect("exchange:student_list")

@curator_required
def university_archive_confirm(request, pk):
    university = get_object_or_404(
        University,
        pk=pk,
        is_archived=False,
    )

    return render(
        request,
        "exchange/university_archive_confirm.html",
        {"university": university},
    )

@curator_required
def participation_advance_confirm(request, pk):
    participation = get_object_or_404(
        ExchangeParticipation.objects.select_related(
            "student",
            "route",
        ),
        pk=pk,
    )

    if not can_edit_participation(request.user, participation):
        return _forbidden(request)

    if participation.current_stage >= Stage.RETURN:
        return render(
            request,
            "auth/form.html",
            {
                "heading": ui_gettext('Последний этап обмена'),
                "message": (
                    ui_gettext('Студент уже находится на этапе возвращения. Следующего этапа нет.')
                ),
            },
        )

    next_stage = Stage(participation.current_stage + 1)

    return render(
        request,
        "exchange/participation_advance_confirm.html",
        {
            "participation": participation,
            "next_stage_label": next_stage.label,
        },
    )


@login_required
def route_detail(request, pk):
    route = get_object_or_404(
        ExchangeRoute.objects.select_related(
            "from_university",
            "to_university",
        ),
        pk=pk,
        is_archived=False,
    )
    # читают маршрут кураторы и buddy с действующим подопечным на нём
    if not (is_active_curator(request.user)
            or buddy_has_active_ward_on_route(request.user, route.pk)):
        return _forbidden(request)

    items = route.checklist_items.filter(
        is_archived=False,
    ).order_by("stage", "display_order", "pk")

    return render(
        request,
        "exchange/route_detail.html",
        {
            "route": route,
            "item_rows": [
                {"item": item,
                 "can_edit": can_edit_shared_item(request.user, item)}
                for item in items
            ],
            "can_add_item": can_create_shared_item(request.user, route),
            "can_archive_items": is_active_curator(request.user),
        },
    )

def _save_checklist_item(form):
    try:
        with transaction.atomic():
            form.save()
    except IntegrityError as exc:
        constraint_name = getattr(
            getattr(exc.__cause__, "diag", None),
            "constraint_name",
            None,
        )

        if constraint_name != "unique_item_order_per_stage":
            raise

        form.add_error(
            "display_order",
            _(
                "Этот номер уже занят на выбранном этапе. "
                "Укажите другой."
            ),
        )
        return False

    return True


@curator_required
def checklist_item_archive_confirm(request, pk):
    item = get_object_or_404(
        ChecklistItem.objects.select_related("route"),
        pk=pk,
        is_archived=False,
        route__is_archived=False,
    )

    return render(
        request,
        "exchange/checklist_item_archive_confirm.html",
        {"item": item},
    )


@curator_required
def route_archive_confirm(request, pk):
    route = get_object_or_404(
        ExchangeRoute,
        pk=pk,
        is_archived=False,
    )

    has_active_participations = route.participations.filter(
        is_completed=False,
    ).exists()

    return render(
        request,
        "exchange/route_archive_confirm.html",
        {
            "route": route,
            "has_active_participations": has_active_participations,
        },
    )


# Персональные задачи

def _progress_rows(p, stages):
    """строки прогресса для шаблона по выбранным этапам."""
    stats = services.stage_progress(p)
    return [{"label": Stage(s).label, **stats[s]} for s in stages]


@never_cache
@login_required
def my_task_list(request):
    """студент смотрит задачи своего активного участия."""
    p = (request.user.participations
         .filter(is_completed=False).select_related("route").first())
    if p is None:
        return render(request, "exchange/tasks.html",
                      {"participation": None, "tasks": []})
    # незаполненная анкета закрывает задачи — ведём в анкету
    if not request.user.profile_complete:
        return redirect("profile_student")
    try:
        tasks = services.tasks_for_participation(request.user, p)
    except services.PermissionDenied_:
        return _forbidden(request)
    for t in tasks:  # срок каждой задачи — в поясе вуза её этапа
        t.display_tz = stage_zoneinfo(p.route, t.item.stage)
    return render(request, "exchange/tasks.html", {
        "participation": p, "tasks": tasks,
        # студент видит прогресс только текущего этапа
        "progress": _progress_rows(p, [p.current_stage]),
    })


@never_cache
@login_required
def participation_task_list(request, pk):
    """Список задач участия: куратор видит все этапы, buddy — текущий."""
    p = get_object_or_404(
        ExchangeParticipation.objects.select_related("route", "student"), pk=pk)
    try:
        tasks = services.tasks_for_participation(request.user, p)
    except services.PermissionDenied_:
        return _forbidden(request)
    can_assign = any(
        can_assign_item(request.user, p, item)
        for item in p.route.checklist_items.filter(is_archived=False))
    # куратор видит статистику всех этапов, buddy — только текущего
    stages = (Stage.values if request.user.pk == p.curator_id
              else [p.current_stage])
    for t in tasks:  # срок каждой задачи — в поясе вуза её этапа
        t.display_tz = stage_zoneinfo(p.route, t.item.stage)
    return render(request, "exchange/tasks.html", {
        "participation": p, "tasks": tasks, "can_assign": can_assign,
        "progress": _progress_rows(p, stages),
    })


@never_cache
@login_required
def task_detail(request, pk):
    """карточка задачи. Связанная инструкция появится в блоке знаний."""
    task = get_object_or_404(
        PersonalTask.objects.select_related("item", "participation"), pk=pk)
    if not can_view_task(request.user, task):
        return _forbidden(request)
    p = task.participation
    can_submit = (
        request.user.pk == p.student_id
        and not task.is_archived and not p.is_completed
        and task.item.stage == p.current_stage
        and task.status in (TaskStatus.PENDING, TaskStatus.NEEDS_REVISION)
    )
    can_review = (task.status == TaskStatus.AWAITING_CONFIRMATION
                  and is_responsible_for_task(request.user, task))
    return render(request, "exchange/task_detail.html", {
        "task": task,
        "display_tz": task_zoneinfo(task),  # пояс вуза по этапу задачи
        "can_edit": is_responsible_for_task(request.user, task),
        "can_submit": can_submit,
        "can_review": can_review,
        "submit_form": TaskSubmitForm(),
        "review_form": TaskReviewForm(),
    })


@login_required
def task_assign(request, participation_pk):
    english = getattr(request, "ui_language", "ru") == "en"

    # Дальше существующий код функции.
    
    """назначение задач по пунктам текущего этапа. Повтор безопасен.

    Доступно ответственному за текущий этап.
    """
    p = get_object_or_404(
        ExchangeParticipation.objects.select_related("route", "student"),
        pk=participation_pk)
    applicable_ids = [
        item.pk for item in p.route.checklist_items
        .filter(is_archived=False).order_by("stage", "display_order", "id")
        if can_assign_item(request.user, p, item)
    ]
    if not applicable_ids:
        return _forbidden(request, ui_gettext('Сейчас нет пунктов, которые вы можете назначить.'))
    applicable = ChecklistItem.objects.filter(pk__in=applicable_ids)
    # срок вводится в поясе вуза текущего этапа участия
    due_tz = stage_zoneinfo(p.route, p.current_stage)
    timezone.activate(due_tz)
    try:
        return _task_assign_response(request, p, applicable, due_tz, english)
    finally:
        timezone.deactivate()


def _task_assign_response(request, p, applicable, due_tz, english):
    if request.method == "POST":
        form = TaskAssignForm(request.POST, items=applicable, due_tz=due_tz)
        if form.is_valid():
            created_count, skipped = 0, 0
            try:
                for item in form.cleaned_data["items"]:
                    assigned_task, created = services.assign_task(
                        request.user, p, item, form.cleaned_data["due_at"])
                    created_count += int(created)
                    skipped += int(not created)
            except (services.PermissionDenied_, ValueError) as e:
                return _forbidden(request, str(e))
            if created_count:
                queue_goal(request, "task_assign_success")
                messages.success(request, ui_gettext("Новых задач назначено: %(count)s.") % {"count": created_count})
            if skipped:
                messages.info(
                    request,
                    _(
                        "Уже назначенные задачи не изменены: %(count)s."
                    ) % {"count": skipped},
                )
            return redirect("exchange:participation_tasks", pk=p.pk)
    else:
        form = TaskAssignForm(items=applicable, due_tz=due_tz)

    return render(
        request,
        "auth/form.html",
        {
            "heading": (
                f"Assign tasks — {p.student.email}"
                if english
                else ui_gettext('Назначить задачи — %(value1)s') % {'value1': p.student.email}
            ),
            "form": form,
            "button": "Assign tasks" if english else ui_gettext('Назначить'),
            "task_participation": p,
        },
    )


@never_cache
@login_required
def task_deadline_edit(request, pk):
    """срок меняет ответственный за этап задачи."""
    task = get_object_or_404(
        PersonalTask.objects.select_related("participation", "item"), pk=pk)
    if not is_responsible_for_task(request.user, task):
        return _forbidden(request)
    # срок вводится и показывается в поясе вуза по этапу задачи
    due_tz = task_zoneinfo(task)
    timezone.activate(due_tz)  # чтобы initial отрисовался в том же поясе
    try:
        if request.method == "POST":
            form = TaskDeadlineForm(request.POST, due_tz=due_tz)
            if form.is_valid():
                try:
                    services.set_task_deadline(
                        request.user, task, form.cleaned_data["due_at"])
                except services.PermissionDenied_ as e:
                    return _forbidden(request, str(e))
                except ValueError as e:
                    form.add_error("due_at", str(e))
                else:
                    messages.success(request, ui_gettext("Срок задачи сохранён. В карточке показано актуальное значение."))
                    return redirect("exchange:task_detail", pk=task.pk)
        else:
            form = TaskDeadlineForm(
                initial={"due_at": task.due_at}, due_tz=due_tz)
        return render(request, "auth/form.html", {
            "heading": _("Срок задачи — %(title)s") % {
                "title": task.item.title,
            },
            "form": form,
            "button": _("Сохранить"),
            "deadline_task": task,
            "deadline_zone": due_tz,
        })

    finally:
        timezone.deactivate()


@require_POST
@login_required
def task_submit(request, pk):
    """отметка выполнения / повторная подача. Только POST."""
    task = get_object_or_404(PersonalTask, pk=pk)
    form = TaskSubmitForm(request.POST)
    if form.is_valid():
        try:
            services.submit_task(
                request.user, task, form.cleaned_data["comment"])
            queue_goal(request, "task_submit_success")
        except (services.PermissionDenied_, ValueError) as e:
            return _forbidden(request, str(e))
    return redirect("exchange:task_detail", pk=task.pk)


@require_POST
@login_required
def task_review(request, pk):
    """подтверждение или возврат на доработку. Только POST."""
    task = get_object_or_404(PersonalTask, pk=pk)
    form = TaskReviewForm(request.POST)
    if form.is_valid():
        try:
            services.review_task(
                request.user, task,
                approve=form.cleaned_data["decision"] == "confirm",
                comment=form.cleaned_data["comment"])
            queue_goal(request, "task_review_confirmed" if form.cleaned_data["decision"] == "confirm" else "task_review_revision")
        except (services.PermissionDenied_, ValueError) as e:
            return _forbidden(request, str(e))
        return redirect("exchange:task_detail", pk=task.pk)
    # форма невалидна — показать карточку с ошибкой;
    # права для рендера те же, что у task_detail
    if not can_view_task(request.user, task):
        return _forbidden(request)
    return render(request, "exchange/task_detail.html", {
        "task": task,
        "display_tz": task_zoneinfo(task),
        "can_edit": is_responsible_for_task(request.user, task),
        "can_submit": False,
        "can_review": True,
        "submit_form": TaskSubmitForm(),
        "review_form": form,
    })


@login_required
def my_buddy(request):
    """страница «Мой Buddy» студента.

    Показывает только действующее назначение. Если buddy
    нет или он недоступен — причину и контакт куратора при наличии.
    """
    if request.user.role != User.Role.STUDENT:
        return redirect("home")
    p = (request.user.participations
         .filter(is_completed=False)
         .select_related("route", "curator").first())
    buddy = None
    profile = None
    reason = None
    if p is None:
        reason = ui_gettext('У вас пока нет активного участия в обмене.')
    else:
        assignment = (p.buddy_assignments
                      .filter(ended_at__isnull=True)
                      .select_related("buddy").first())
        if assignment is None:
            reason = ui_gettext('Buddy пока не назначен — куратор назначит его до отъезда.')
        elif not is_active_buddy(assignment.buddy):
            reason = ui_gettext('Назначенный buddy сейчас недоступен.')
        else:
            buddy = assignment.buddy
            profile = BuddyProfile.objects.filter(user=buddy).first()
    return render(request, "exchange/my_buddy.html", {
        "participation": p,
        "buddy": buddy,
        "profile": profile,
        "reason": reason,
        "curator": p.curator if p is not None else None,
    })


@login_required
def buddy_wards(request):
    if not is_active_buddy(request.user):
        return _forbidden(request)

    wards = (
        request.user.assignments
        .filter(
            ended_at__isnull=True,
            participation__is_completed=False,
        )
        .select_related(
            "participation__student",
            "participation__route",
        )
        .order_by("participation__student__email")
    )

    for ward in wards:
        ward.ui_progress = _progress_rows(
            ward.participation,
            [ward.participation.current_stage],
        )

    return render(
        request,
        "exchange/buddy_wards.html",
        {"wards": wards},
    )



# Инструкции маршрута

def _can_view_route_instructions(user, route):
    """Опубликованные инструкции маршрута видят куратор, студент маршрута
    и buddy с активным подопечным на маршруте."""
    if is_active_curator(user):
        return True
    if (user.is_authenticated and user.role == User.Role.STUDENT
            and ExchangeParticipation.objects.filter(
                student=user, route=route).exists()):
        return True
    return buddy_has_active_ward_on_route(user, route.pk)


@curator_required
def instruction_list(request):
    """Список инструкций куратора: все статусы, пометка просроченных."""
    instructions = (Instruction.objects
                    .select_related("route")
                    .order_by("route__name", "title", "id"))
    routes = ExchangeRoute.objects.filter(is_archived=False).order_by("name", "pk")
    route_form = InstructionRouteForm(request.GET if "route" in request.GET else None)
    route_form.fields["route"].queryset = routes
    if route_form.is_valid():
        url = reverse("exchange:instruction_create", args=[route_form.cleaned_data["route"].pk])
        return redirect(url)
    return render(request, "exchange/instructions_manage.html", {
        "instructions": instructions,
        "route_form": route_form,
        "has_routes": routes.exists(),
    })


@curator_required
def instruction_create(request, route_pk):
    route = get_object_or_404(ExchangeRoute, pk=route_pk, is_archived=False)
    if request.method == "POST":
        form = InstructionForm(request.POST)
        if form.is_valid():
            cd = form.cleaned_data
            try:
                services.save_instruction(
                    request.user, None, route=route, title=cd["title"],
                    body=cd["body"], source=cd["source"],
                    verified_at=cd["verified_at"])
            except (services.PermissionDenied_, ValueError) as e:
                return _forbidden(request, str(e))
            messages.success(request, _('Инструкция сохранена черновиком.'))
            return redirect("exchange:instruction_list")
    else:
        form = InstructionForm()
    return render(request, "auth/form.html", {
        "heading": _('Новая инструкция — %(value1)s') % {'value1': route.name},
        "form": form, "button": _('Сохранить черновик'),
        "is_instruction_form": True,
    })


@curator_required
def instruction_edit(request, pk):
    instruction = get_object_or_404(Instruction, pk=pk)
    if request.method == "POST":
        form = InstructionForm(request.POST)
        if form.is_valid():
            cd = form.cleaned_data
            try:
                services.save_instruction(
                    request.user, instruction, route=instruction.route,
                    title=cd["title"], body=cd["body"], source=cd["source"],
                    verified_at=cd["verified_at"])
            except (services.PermissionDenied_, ValueError) as e:
                return _forbidden(request, str(e))
            messages.success(request, _('Инструкция обновлена.'))
            return redirect("exchange:instruction_list")
    else:
        form = InstructionForm(initial={
            "title": instruction.title, "body": instruction.body,
            "source": instruction.source,
            "verified_at": instruction.verified_at,
        })
    return render(request, "auth/form.html", {
        "heading": _('Инструкция — %(value1)s') % {'value1': instruction.title},
        "form": form, "button": _('Сохранить'),
        "is_instruction_form": True,
    })


@require_POST
@curator_required
def instruction_publish(request, pk):
    instruction = get_object_or_404(Instruction, pk=pk)
    try:
        services.publish_instruction(request.user, instruction)
    except (services.PermissionDenied_, ValueError) as e:
        return _forbidden(request, str(e))
    messages.success(request, _('Инструкция опубликована.'))
    return redirect("exchange:instruction_list")


@require_POST
@curator_required
def instruction_archive(request, pk):
    instruction = get_object_or_404(Instruction, pk=pk)
    try:
        services.archive_instruction(request.user, instruction)
    except (services.PermissionDenied_, ValueError) as e:
        return _forbidden(request, str(e))
    messages.success(request, _('Инструкция в архиве.'))
    return redirect("exchange:instruction_list")


@require_POST
@curator_required
def instruction_verify(request, pk):
    """Куратор подтверждает перепроверку: дата проверки = сейчас."""
    instruction = get_object_or_404(Instruction, pk=pk)
    try:
        services.mark_instruction_verified(request.user, instruction)
    except (services.PermissionDenied_, ValueError) as e:
        return _forbidden(request, str(e))
    messages.success(request, _('Актуальность подтверждена.'))
    return redirect("exchange:review_due")


@login_required
def route_instructions(request, route_pk):
    """Опубликованные инструкции маршрута для студента и buddy.

    Просроченные показываются с предупреждением и не представляются
    как подтверждённое текущее основание.
    """
    route = get_object_or_404(ExchangeRoute, pk=route_pk, is_archived=False)
    if not _can_view_route_instructions(request.user, route):
        return _forbidden(request)
    instructions = list(services.published_instructions(route))
    return render(request, "exchange/instructions.html", {
        "route": route,
        "rows": [{"instruction": i, "stale": i.is_stale()}
                 for i in instructions],
    })


@curator_required
def review_due_list(request):
    """Материалы, у которых наступил срок перепроверки."""
    stale_instructions = [
        i for i in Instruction.objects.filter(
            status=InstructionStatus.PUBLISHED).select_related("route")
        if i.is_stale()
    ]
    stale_contacts = [
        c for c in ResponsibleContact.objects.filter(is_active=True)
        if not c.is_verified()
    ]
    return render(request, "exchange/review_due.html", {
        "stale_instructions": stale_instructions,
        "stale_contacts": stale_contacts,
    })


# Справочник помощи: категории, контакты, правила

@curator_required
def category_list(request):
    categories = ProblemCategory.objects.order_by("display_order", "name", "id")
    return render(request, "exchange/categories.html", {
        "categories": categories})


@curator_required
def category_create(request):
    if request.method == "POST":
        form = ProblemCategoryForm(request.POST)
        if form.is_valid():
            cd = form.cleaned_data
            try:
                services.save_category(
                    request.user, None, name=cd["name"],
                    description=cd["description"],
                    display_order=cd["display_order"],
                    is_active=cd["is_active"])
            except (services.PermissionDenied_, ValueError) as e:
                return _forbidden(request, str(e))
            messages.success(request, _('Категория сохранена.'))
            return redirect("exchange:category_list")
    else:
        form = ProblemCategoryForm()
    return render(request, "auth/form.html", {
        "heading": _('Новая категория проблем'),
        "form": form, "button": _('Сохранить'),
    })


@curator_required
def category_edit(request, pk):
    category = get_object_or_404(ProblemCategory, pk=pk)
    if request.method == "POST":
        form = ProblemCategoryForm(request.POST)
        if form.is_valid():
            cd = form.cleaned_data
            try:
                services.save_category(
                    request.user, category, name=cd["name"],
                    description=cd["description"],
                    display_order=cd["display_order"],
                    is_active=cd["is_active"])
            except (services.PermissionDenied_, ValueError) as e:
                return _forbidden(request, str(e))
            messages.success(request, _('Категория обновлена.'))
            return redirect("exchange:category_list")
    else:
        form = ProblemCategoryForm(initial={
            "name": category.name, "description": category.description,
            "display_order": category.display_order,
            "is_active": category.is_active,
        })
    return render(request, "auth/form.html", {
        "heading": _('Категория — %(value1)s') % {'value1': category.name},
        "form": form, "button": _('Сохранить'),
    })


@curator_required
def contact_list(request):
    contacts = ResponsibleContact.objects.order_by("name", "id")
    return render(request, "exchange/contacts.html", {
        "rows": [{"contact": c, "verified": c.is_verified()}
                 for c in contacts],
    })


@curator_required
def contact_create(request):
    if request.method == "POST":
        form = ResponsibleContactForm(request.POST)
        if form.is_valid():
            cd = form.cleaned_data
            try:
                services.save_contact(
                    request.user, None, name=cd["name"],
                    contact_type=cd["contact_type"],
                    contact_value=cd["contact_value"],
                    responsibility=cd["responsibility"],
                    work_schedule=cd["work_schedule"],
                    is_active=cd["is_active"])
            except (services.PermissionDenied_, ValueError) as e:
                return _forbidden(request, str(e))
            messages.success(request, _('Контакт сохранён.'))
            return redirect("exchange:contact_list")
    else:
        form = ResponsibleContactForm()
    return render(request, "auth/form.html", {
        "heading": _('Новый контакт ответственного'),
        "form": form, "button": _('Сохранить'),
    })


@curator_required
def contact_edit(request, pk):
    contact = get_object_or_404(ResponsibleContact, pk=pk)
    if request.method == "POST":
        form = ResponsibleContactForm(request.POST)
        if form.is_valid():
            cd = form.cleaned_data
            try:
                services.save_contact(
                    request.user, contact, name=cd["name"],
                    contact_type=cd["contact_type"],
                    contact_value=cd["contact_value"],
                    responsibility=cd["responsibility"],
                    work_schedule=cd["work_schedule"],
                    verified_at=contact.verified_at,  # дату меняет только перепроверка
                    is_active=cd["is_active"])
            except (services.PermissionDenied_, ValueError) as e:
                return _forbidden(request, str(e))
            messages.success(request, _('Контакт обновлён.'))
            return redirect("exchange:contact_list")
    else:
        form = ResponsibleContactForm(initial={
            "name": contact.name, "responsibility": contact.responsibility,
            "contact_type": contact.contact_type,
            "contact_value": contact.contact_value,
            "work_schedule": contact.work_schedule,
            "is_active": contact.is_active,
        })
    return render(request, "auth/form.html", {
        "heading": _('Контакт — %(value1)s') % {'value1': contact.name},
        "form": form, "button": _('Сохранить'),
    })


@require_POST
@curator_required
def contact_verify(request, pk):
    contact = get_object_or_404(ResponsibleContact, pk=pk)
    try:
        services.mark_contact_verified(request.user, contact)
    except (services.PermissionDenied_, ValueError) as e:
        return _forbidden(request, str(e))
    messages.success(request, _('Проверка контакта отмечена.'))
    return redirect("exchange:contact_list")


@curator_required
def routing_list(request, route_pk):
    route = get_object_or_404(ExchangeRoute, pk=route_pk)
    routings = (HelpRouting.objects
                .filter(route=route)
                .select_related("category", "contact")
                .order_by("is_archived", "priority", "id"))
    return render(request, "exchange/routings.html", {
        "route": route, "routings": routings,
    })


@curator_required
def routing_create(request, route_pk):
    route = get_object_or_404(ExchangeRoute, pk=route_pk, is_archived=False)
    if request.method == "POST":
        form = HelpRoutingForm(request.POST)
        if form.is_valid():
            cd = form.cleaned_data
            try:
                services.save_help_routing(
                    request.user, None, route=route,
                    category=cd["category"], contact=cd["contact"],
                    first_steps=cd["first_steps"],
                    priority=cd["priority"])
            except (services.PermissionDenied_, ValueError) as e:
                return _forbidden(request, str(e))
            messages.success(request, _('Правило сохранено.'))
            return redirect("exchange:routing_list", route_pk=route.pk)
    else:
        form = HelpRoutingForm()

    return render(request, "auth/form.html", {
        "heading": _('Новое правило помощи — %(value1)s') % {'value1': route.name},
        "form": form,
        "button": _('Сохранить'),
        "help_routing_route": route,
    })


@require_POST
@curator_required
def routing_archive(request, pk):
    routing = get_object_or_404(HelpRouting, pk=pk)
    try:
        services.save_help_routing(
            request.user, routing, route=routing.route,
            category=routing.category, contact=routing.contact,
            first_steps=routing.first_steps, priority=routing.priority,
            is_archived=True)
    except (services.PermissionDenied_, ValueError) as e:
        return _forbidden(request, str(e))
    messages.success(request, _('Правило в архиве.'))
    return redirect("exchange:routing_list", route_pk=routing.route_id)


# Поиск помощи для студента и buddy

@login_required
def help_page(request, participation_pk):
    """Помощь по маршруту участия: категории, первые действия, контакты.

    Доступ: студент-владелец участия, действующий buddy участия,
    куратор. Резервный контакт — закреплённый куратор участия.
    """
    participation = get_object_or_404(
        ExchangeParticipation.objects.select_related("route", "curator"),
        pk=participation_pk)
    user = request.user
    allowed = (
        is_active_curator(user)
        or participation.student_id == user.id
        or participation.buddy_assignments.filter(
            buddy=user, ended_at__isnull=True).exists()
    )
    if not allowed:
        return _forbidden(request)
    entries = services.help_entries(
        participation.route, curator=participation.curator)
    return render(request, "exchange/help.html", {
        "participation": participation,
        "route": participation.route,
        "entries": entries,
    })


@login_required
def my_help(request):
    """Студенческий вход в помощь: активное участие текущего студента."""
    participation = (ExchangeParticipation.objects
                     .filter(student=request.user, is_completed=False)
                     .first())
    if participation is None:
        return _forbidden(
            request, ui_gettext('У вас нет активного участия в обмене.'))
    return redirect("exchange:help_page", participation_pk=participation.pk)


@login_required
def task_review_queue(request):
    from django.db.models import F

    user = request.user

    if not (is_active_curator(user) or is_active_buddy(user)):
        return _forbidden(request)

    candidates = (
        PersonalTask.objects
        .filter(
            status=TaskStatus.AWAITING_CONFIRMATION,
            is_archived=False,
            participation__is_completed=False,
            item__stage=F("participation__current_stage"),
        )
        .select_related(
            "item",
            "participation",
            "participation__student",
            "participation__route",
        )
    )

    if user.role == User.Role.CURATOR:
        candidates = candidates.filter(
            participation__curator=user,
        )
    else:
        candidates = candidates.filter(
            participation__buddy_assignments__buddy=user,
            participation__buddy_assignments__ended_at__isnull=True,
        ).distinct()

    tasks = [
        task
        for task in candidates.order_by("submitted_at", "pk")
        if can_view_task(user, task)
        and is_responsible_for_task(user, task)
    ]

    return render(
        request,
        "exchange/task_review_queue.html",
        {"tasks": tasks},
    )


@curator_required
def end_assignment_confirm(request, pk):
    assignment = get_object_or_404(
        BuddyAssignment.objects.select_related(
            "buddy",
            "participation",
            "participation__student",
        ),
        pk=pk,
        ended_at__isnull=True,
    )

    if not can_edit_participation(
        request.user,
        assignment.participation,
    ):
        return _forbidden(request)

    return render(
        request,
        "exchange/end_assignment_confirm.html",
        {"assignment": assignment},
    )
