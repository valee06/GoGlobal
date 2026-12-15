from datetime import timedelta
from unittest.mock import patch
from django.test import TestCase, RequestFactory, override_settings
from django.urls import reverse
from django.utils import timezone
from django.contrib.auth.models import AnonymousUser
from accounts.analytics import COOKIE, CONSENT, SESSION_KEY, page_data, queue_goal
from accounts import test_curator_ui as ui_fixtures
from exchange.models import PersonalTask, TaskStatus


@override_settings(METRIKA_ALLOWED_HOSTS=("testserver",))
class AnalyticsTests(TestCase):
    def setUp(self):
        fixture = ui_fixtures.CuratorWorkspaceTests()
        fixture.client = self.client
        fixture.setUp()
        self.fixture = fixture
        self.curator = fixture.curator
        self.student = fixture.student
        self.task = fixture.task
        self.factory = RequestFactory()

    def request(self, consent=True):
        req = self.factory.get('/?email=private@example.invalid')
        req.user = self.curator
        req.session = {}
        req.resolver_match = None
        req.COOKIES = {COOKIE:CONSENT} if consent else {}
        return req

    def test_no_consent_no_events_and_no_default_tracking_on_localhost(self):
        req = self.request(False)
        queue_goal(req, 'task_submit_success')
        self.assertNotIn(SESSION_KEY, req.session)
        with override_settings(METRIKA_ALLOWED_HOSTS=("goglobal-edu.ru",)):
            self.assertIsNone(page_data(req))
            queue_goal(self.request(), 'task_submit_success')

    def test_queue_and_consume_once_with_no_personal_data(self):
        req = self.request()
        queue_goal(req, 'task_submit_success')
        data = page_data(req)
        self.assertEqual(data['events'], [{'goal':'task_submit_success','role':'curator'}])
        self.assertEqual(page_data(req)['events'], [])
        self.assertNotIn('private@', str(data))
        self.assertNotIn(self.curator.email,str(data))
        self.assertNotIn(str(self.task.pk),data['url'])

    def test_declined_choice_drops_pending_events(self):
        req = self.request()
        queue_goal(req, 'task_assign_success')
        req.COOKIES = {COOKIE:'declined-v1'}
        self.assertEqual(page_data(req)['events'], [])
        self.assertNotIn(SESSION_KEY,req.session)

    def test_unknown_goal_guest_and_disabled_configuration_are_ignored(self):
        req = self.request()
        queue_goal(req, 'email_private@example.invalid')
        self.assertNotIn(SESSION_KEY,req.session)
        req.user = AnonymousUser()
        queue_goal(req, 'task_submit_success')
        self.assertNotIn(SESSION_KEY,req.session)
        with override_settings(METRIKA_ENABLED=False):
            self.assertIsNone(page_data(req))

    def test_rendered_banner_and_payload_do_not_leak_query_or_task_title(self):
        self.client.cookies[COOKIE] = CONSENT
        response = self.client.get(reverse('exchange:task_detail',args=[self.task.pk]),{'email':'private@example.invalid'})
        self.assertContains(response,'gg-metrika-data')
        import json,re
        match=re.search(r'<script id="gg-metrika-data" type="application/json">(.*?)</script>',response.content.decode(),re.S)
        data=json.loads(match.group(1))
        self.assertEqual(data['page'],'exchange:task_detail')
        self.assertNotIn('private@example.invalid',str(data))
        self.assertNotIn(self.task.item.title,str(data))
        self.assertNotIn('?email=',data['url'])

    def test_successful_submission_is_tracked_once_after_redirect(self):
        self.task.status = TaskStatus.PENDING
        self.task.save(update_fields=['status'])
        self.client.force_login(self.student)
        self.client.cookies[COOKIE] = CONSENT
        response=self.client.post(reverse('exchange:task_submit',args=[self.task.pk]),{'comment':'private submitted comment'})
        self.assertEqual(response.status_code,302)
        pending=self.client.session[SESSION_KEY]
        self.assertEqual(pending,[{'goal':'task_submit_success','role':'student'}])
        self.assertNotIn('private',str(pending))
        self.client.get(response.url)
        self.assertNotIn(SESSION_KEY,self.client.session)

    def test_invalid_or_forbidden_review_is_not_a_success(self):
        self.client.cookies[COOKIE] = CONSENT
        response=self.client.post(reverse('exchange:task_review',args=[self.task.pk]),{'decision':'revise','comment':''})
        self.assertEqual(response.status_code,200)
        self.assertNotIn(SESSION_KEY,self.client.session)
        self.client.force_login(self.fixture.other)
        response=self.client.post(reverse('exchange:task_review',args=[self.task.pk]),{'decision':'confirm','comment':''})
        self.assertEqual(response.status_code,403)
        self.assertNotIn(SESSION_KEY,self.client.session)

    def test_confirmed_and_revision_outcomes_are_distinct(self):
        self.client.cookies[COOKIE] = CONSENT
        self.client.post(reverse('exchange:task_review',args=[self.task.pk]),{'decision':'confirm','comment':''})
        self.assertEqual(self.client.session[SESSION_KEY][0]['goal'],'task_review_confirmed')
        self.client.get(reverse('home'))
        self.task.refresh_from_db()
        self.task.status = TaskStatus.AWAITING_CONFIRMATION
        self.task.save(update_fields=['status'])
        self.client.post(reverse('exchange:task_review',args=[self.task.pk]),{'decision':'revise','comment':'Please check it again'})
        self.assertEqual(self.client.session[SESSION_KEY][0]['goal'],'task_review_revision')

    def test_successful_assignment_only_when_new_tasks_are_created(self):
        self.client.cookies[COOKIE] = CONSENT
        from exchange.models import ChecklistItem
        item=ChecklistItem.objects.create(route=self.fixture.p.route,stage=1,title='New task',display_order=1)
        url=reverse('exchange:task_assign',args=[self.fixture.p.pk])
        self.assertEqual(self.client.post(url,{'items':[item.pk],'due_at':''}).status_code,302)
        self.assertEqual(self.client.session[SESSION_KEY][0]['goal'],'task_assign_success')
        self.client.get(reverse('home'))
        self.client.post(url,{'items':[item.pk],'due_at':''})
        self.assertNotIn(SESSION_KEY,self.client.session)
