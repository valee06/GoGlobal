import json
import re
from types import SimpleNamespace
from unittest.mock import patch
from django.test import TestCase, RequestFactory, override_settings
from django.urls import reverse
from accounts.analytics import COOKIE, CONSENT, ai_goal, ai_outcome, page_data
from tests import test_ai_integration as fixtures
from ai.yandex import Result


@override_settings(METRIKA_ALLOWED_HOSTS=('testserver',))
class AIAnalyticsTests(TestCase):
    def setUp(self):
        f = fixtures.AIIntegrationTests()
        f.client = self.client
        f.setUp()
        self.f = f
        self.client.cookies[COOKIE] = CONSENT

    def payload(self, response):
        self.assertEqual(response.status_code, 200)
        match = re.search(r'<script id="gg-metrika-data" type="application/json">(.*?)</script>', response.content.decode(), re.S)
        self.assertIsNotNone(match)
        return json.loads(match[1])

    def goals(self, response):
        return self.payload(response)['events']

    def test_opened_only_on_get_and_no_leaked_data(self):
        data = self.payload(self.client.get(self.f.ask_url + '?email=secret@example.invalid'))
        self.assertEqual([e['goal'] for e in data['events']], ['ai_opened'])
        self.assertNotIn('secret', str(data))
        self.assertNotIn(self.f.participation.student.email, str(data))

    def test_declined_and_absent_consent_do_not_emit_ai_goals(self):
        for choice in ('declined-v1', ''):
            self.client.cookies[COOKIE] = choice
            self.assertEqual(self.goals(self.client.get(self.f.ask_url)), [])
            response = self.client.post(self.f.ask_url, {'question': 'What is the deadline for task secret?'})
            self.assertEqual(self.goals(response), [])

    def test_invalid_question_emits_no_accepted_or_result_event(self):
        for question in ('', 'x' * 2001):
            self.assertEqual(self.goals(self.client.post(self.f.ask_url, {'question': question})), [])

    @patch('ai.views.build_adapter')
    @patch('ai.views.generate_with_budget')
    def test_final_source_validation_controls_success(self, generate, build):
        build.return_value = SimpleNamespace(config=SimpleNamespace(enabled=True))
        ins = self.f.publish_instruction()
        for text, goal in ((f'Good [{ins.pk}]', 'ai_answer_shown'),
                           ('No citation', 'ai_error_shown'),
                           ('Unknown [999999999]', 'ai_error_shown')):
            generate.return_value = Result('ok', text=text)
            events = self.goals(self.client.post(self.f.ask_url, {'question': 'PRIVATE QUESTION'}))
            self.assertEqual([e['goal'] for e in events], ['ai_question_sent', goal])
            self.assertNotIn('PRIVATE', str(events))
            self.assertNotIn(ins.title, str(events))

    @patch('ai.views.build_adapter')
    @patch('ai.views.generate_with_budget')
    def test_failures_limits_and_missing_knowledge_are_distinct(self, generate, build):
        build.return_value = SimpleNamespace(config=SimpleNamespace(enabled=True))
        for reason, expected in (('timeout','ai_error_shown'), ('disabled','ai_error_shown'),
                                 ('request_limit_reached','ai_limit_reached'),
                                 ('quota_or_rate_limit','ai_limit_reached'),
                                 ('no_supported_answer','ai_no_answer'), ('no_context','ai_no_answer')):
            generate.return_value = Result(reason)
            events = self.goals(self.client.post(self.f.ask_url, {'question': 'Question'}))
            self.assertEqual(events[-1]['goal'], expected)
            self.assertEqual(events[-1]['params']['reason'], reason)

    @patch('ai.views.generate_with_budget')
    def test_deadline_results_do_not_count_as_model_answers(self, generate):
        for count, expected in ((0, 'not_found'), (1, 'found'), (2, 'choose')):
            if count:
                self.f.create_task('Example task', order=count)
            events = self.goals(self.client.post(self.f.ask_url, {'question':'What is the deadline for task Example task?'}))
            self.assertEqual([e['goal'] for e in events], ['ai_question_sent','ai_deadline_result'])
            self.assertEqual(events[-1]['params']['result'], expected)
        generate.assert_not_called()

    def test_forbidden_curator_never_emits_ai_goals(self):
        self.client.force_login(self.f.curator)
        response = self.client.get(self.f.ask_url)
        self.assertEqual(response.status_code, 403)
        self.assertNotIn(b'"goal": "ai_', response.content)

    def test_event_parameters_are_allowlisted_and_consumed_once(self):
        req = RequestFactory().get('/')
        req.user = self.f.participation.student
        req.COOKIES = {COOKIE:CONSENT}
        req.session = {}
        req.resolver_match = None
        ai_goal(req, 'ai_answer_shown', question='PRIVATE', reason='PRIVATE', result='answer')
        ai_goal(req, 'unknown_goal')
        events = page_data(req)['events']
        self.assertEqual(len(events),1)
        self.assertEqual(events[0]['params'], {'result':'answer','language':'ru'})
        self.assertEqual(page_data(req)['events'], [])

    def test_disabled_host_is_not_tracked(self):
        with override_settings(METRIKA_ALLOWED_HOSTS=('goglobal-edu.ru',)):
            response=self.client.get(self.f.ask_url)
            self.assertNotIn(b'gg-metrika-data', response.content)

    def test_wait_buckets_and_unknown_reason_are_safe(self):
        req = RequestFactory().get('/')
        req.user = self.f.participation.student
        req.COOKIES={COOKIE:CONSENT}; req.session={}; req.resolver_match=None
        for elapsed, bucket in ((1,'under_5s'),(5,'5_to_15s'),(16,'over_15s')):
            ai_outcome(req, reason='PRIVATE ERROR', elapsed=elapsed)
            event=page_data(req)['events'][0]
            self.assertEqual(event['params']['wait_bucket'],bucket)
            self.assertEqual(event['params']['reason'],'other')
