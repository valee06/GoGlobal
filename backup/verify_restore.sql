\set ON_ERROR_STOP on

BEGIN TRANSACTION READ ONLY;

DO $$
BEGIN
    IF current_database() <> 'goglobal_restore' THEN
        RAISE EXCEPTION 'wrong_restore_database';
    END IF;

    -- Обязательные миграции актуальной схемы.
    IF NOT EXISTS (
        SELECT 1
        FROM django_migrations
        WHERE app = 'accounts'
          AND name =
              '0007_buddyprofile_contact_type_buddyprofile_contact_value_and_more'
    ) THEN
        RAISE EXCEPTION 'accounts_schema_outdated';
    END IF;

    IF NOT EXISTS (
        SELECT 1
        FROM django_migrations
        WHERE app = 'exchange'
          AND name =
              '0003_problemcategory_responsiblecontact_instruction_and_more'
    ) THEN
        RAISE EXCEPTION 'exchange_schema_outdated';
    END IF;

    -- Восстановленные ограничения должны быть проверены PostgreSQL.
    IF EXISTS (
        SELECT 1
        FROM pg_constraint c
        JOIN pg_namespace n ON n.oid = c.connamespace
        WHERE n.nspname = 'public'
          AND c.contype IN ('f', 'c')
          AND NOT c.convalidated
    ) THEN
        RAISE EXCEPTION 'unvalidated_constraints';
    END IF;

    IF EXISTS (
        SELECT 1
        FROM accounts_user
        WHERE role NOT IN ('student', 'buddy', 'curator')
    ) THEN
        RAISE EXCEPTION 'invalid_user_role';
    END IF;

    IF EXISTS (
        SELECT 1
        FROM exchange_exchangeparticipation
        WHERE current_stage NOT IN (1, 2, 3)
    ) OR EXISTS (
        SELECT 1
        FROM exchange_checklistitem
        WHERE stage NOT IN (1, 2, 3)
    ) THEN
        RAISE EXCEPTION 'invalid_exchange_stage';
    END IF;

    IF EXISTS (
        SELECT 1
        FROM exchange_personaltask
        WHERE status NOT IN (
            'pending',
            'awaiting_confirmation',
            'confirmed',
            'needs_revision'
        )
    ) THEN
        RAISE EXCEPTION 'invalid_task_status';
    END IF;

    IF EXISTS (
        SELECT participation_id
        FROM exchange_buddyassignment
        WHERE ended_at IS NULL
        GROUP BY participation_id
        HAVING COUNT(*) > 1
    ) THEN
        RAISE EXCEPTION 'multiple_active_buddies';
    END IF;

    IF EXISTS (
        SELECT student_id
        FROM exchange_exchangeparticipation
        WHERE NOT is_completed
        GROUP BY student_id
        HAVING COUNT(*) > 1
    ) THEN
        RAISE EXCEPTION 'multiple_active_participations';
    END IF;

    IF EXISTS (
        SELECT 1
        FROM exchange_exchangeparticipation p
        JOIN accounts_user student ON student.id = p.student_id
        JOIN accounts_user curator ON curator.id = p.curator_id
        WHERE student.role <> 'student'
           OR curator.role <> 'curator'
    ) THEN
        RAISE EXCEPTION 'participation_role_mismatch';
    END IF;

    IF EXISTS (
        SELECT 1
        FROM exchange_buddyassignment a
        JOIN accounts_user buddy ON buddy.id = a.buddy_id
        JOIN accounts_user curator ON curator.id = a.assigned_by_id
        WHERE buddy.role <> 'buddy'
           OR curator.role <> 'curator'
    ) THEN
        RAISE EXCEPTION 'assignment_role_mismatch';
    END IF;
END
$$;

SELECT 'users' AS entity, COUNT(*) AS records
FROM accounts_user
UNION ALL
SELECT 'participations', COUNT(*)
FROM exchange_exchangeparticipation
UNION ALL
SELECT 'tasks', COUNT(*)
FROM exchange_personaltask
UNION ALL
SELECT 'buddy_assignments', COUNT(*)
FROM exchange_buddyassignment;

SELECT
    'restore.validation_passed' AS event,
    false AS released;

COMMIT;