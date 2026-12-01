\set ON_ERROR_STOP on

BEGIN;

DO $$
DECLARE
    curator_id bigint;
    student_id bigint;
    old_buddy_id bigint;
    new_buddy_id bigint;
    from_id bigint;
    to_id bigint;
    route_id bigint;
    participation_id bigint;
    item_id bigint;
    task_status text;
    position integer := 0;
BEGIN
    IF current_database() <> 'goglobal_restore' THEN
        RAISE EXCEPTION 'wrong_restore_database';
    END IF;

    -- Повторный запуск запрещён; существующие записи не перезаписываем.
    IF EXISTS (
        SELECT 1 FROM accounts_user
        WHERE email IN (
            'd07-curator@example.invalid',
            'd07-student@example.invalid',
            'd07-old-buddy@example.invalid',
            'd07-new-buddy@example.invalid'
        )
    ) THEN
        RAISE EXCEPTION 'test_fixture_already_exists';
    END IF;

    INSERT INTO accounts_user (
        password, is_superuser, first_name, last_name,
        is_staff, is_active, date_joined, email, role,
        is_approved, full_name, email_verified,
        consent_version, consented_at, approved_by, approved_at
    )
    SELECT
        '!disabled-d07-test',
        false, '', '',
        false, true, now(), email, role,
        true, 'D07 synthetic test', true,
        'd07-test', now(), 'd07-test', now()
    FROM (
        VALUES
            ('d07-curator@example.invalid', 'curator'),
            ('d07-student@example.invalid', 'student'),
            ('d07-old-buddy@example.invalid', 'buddy'),
            ('d07-new-buddy@example.invalid', 'buddy')
    ) AS fixture(email, role);

    SELECT id INTO curator_id FROM accounts_user
    WHERE email = 'd07-curator@example.invalid';

    SELECT id INTO student_id FROM accounts_user
    WHERE email = 'd07-student@example.invalid';

    SELECT id INTO old_buddy_id FROM accounts_user
    WHERE email = 'd07-old-buddy@example.invalid';

    SELECT id INTO new_buddy_id FROM accounts_user
    WHERE email = 'd07-new-buddy@example.invalid';

    INSERT INTO accounts_curatorprofile (user_id)
    VALUES (curator_id);

    INSERT INTO accounts_studentprofile (user_id, curator_id)
    VALUES (student_id, curator_id);

    INSERT INTO accounts_buddyprofile (
        user_id, contact_type, contact_value,
        language, responsible_time, role_boundaries
    )
    VALUES
        (old_buddy_id, '', '', 'en', '', ''),
        (new_buddy_id, '', '', 'en', '', '');

    INSERT INTO exchange_university (
        name, city, country, timezone, is_archived
    )
    VALUES (
        'D07 Test Sending University',
        '', '', 'Europe/Moscow', false
    )
    RETURNING id INTO from_id;

    INSERT INTO exchange_university (
        name, city, country, timezone, is_archived
    )
    VALUES (
        'D07 Test Receiving University',
        '', '', 'Europe/Moscow', false
    )
    RETURNING id INTO to_id;

    INSERT INTO exchange_exchangeroute (
        name, from_university_id, to_university_id, is_archived
    )
    VALUES ('D07 Test Route', from_id, to_id, false)
    RETURNING id INTO route_id;

    INSERT INTO exchange_exchangeparticipation (
        student_id, curator_id, route_id,
        current_stage, is_completed, completed_at, created_at
    )
    VALUES (
        student_id, curator_id, route_id,
        2, false, NULL, now() - interval '10 days'
    )
    RETURNING id INTO participation_id;

    -- Завершённое историческое назначение.
    INSERT INTO exchange_buddyassignment (
        participation_id, buddy_id, assigned_by_id,
        assigned_at, ended_at
    )
    VALUES (
        participation_id, old_buddy_id, curator_id,
        now() - interval '10 days',
        now() - interval '2 days'
    );

    -- Единственное действующее назначение.
    INSERT INTO exchange_buddyassignment (
        participation_id, buddy_id, assigned_by_id,
        assigned_at, ended_at
    )
    VALUES (
        participation_id, new_buddy_id, curator_id,
        now() - interval '2 days', NULL
    );

    FOREACH task_status IN ARRAY ARRAY[
        'pending',
        'awaiting_confirmation',
        'confirmed',
        'needs_revision'
    ]
    LOOP
        position := position + 1;

        INSERT INTO exchange_checklistitem (
            route_id, stage, title, display_order, is_archived
        )
        VALUES (
            route_id, 2, 'D07 ' || task_status, position, false
        )
        RETURNING id INTO item_id;

        INSERT INTO exchange_personaltask (
            participation_id, item_id, status,
            due_at, assigned_by_id,
            submission_comment, submitted_at,
            reviewed_by_id, reviewed_at, review_comment,
            is_archived, created_at, updated_at
        )
        VALUES (
            participation_id, item_id, task_status,
            now() + interval '7 days', old_buddy_id,
            CASE WHEN task_status = 'pending'
                THEN '' ELSE 'D07 synthetic submission' END,
            CASE WHEN task_status = 'pending'
                THEN NULL ELSE now() - interval '4 days' END,
            CASE WHEN task_status IN ('confirmed', 'needs_revision')
                THEN old_buddy_id ELSE NULL END,
            CASE WHEN task_status IN ('confirmed', 'needs_revision')
                THEN now() - interval '3 days' ELSE NULL END,
            CASE WHEN task_status = 'needs_revision'
                THEN 'D07 synthetic revision reason' ELSE '' END,
            false,
            now() - interval '5 days',
            now()
        );
    END LOOP;
END
$$;

COMMIT;

SELECT 'restore.fixture_created' AS event;