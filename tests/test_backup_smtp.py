import os
import smtplib
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import MagicMock, patch

from backup.backup import Settings, BackupError, notify_team


class SmtpTests(unittest.TestCase):
    def setUp(self):
        self.settings = Settings(
            Path('/tmp/test-backups'), 'goglobal', {}, 'encryption-secret',
            smtp_host='smtp.example.test', smtp_user='sender@example.test',
            smtp_password='smtp-secret', smtp_from='sender@example.test',
        )

    @patch('backup.backup.smtplib.SMTP')
    def test_starttls_authenticates_then_sends_minimal_alert(self, factory):
        smtp = factory.return_value.__enter__.return_value
        smtp.send_message.return_value = {}
        self.assertTrue(notify_team(self.settings, 'event-123', 'backup_command_failed_1'))
        smtp.starttls.assert_called_once()
        smtp.login.assert_called_once_with('sender@example.test', 'smtp-secret')
        message = smtp.send_message.call_args.args[0]
        self.assertEqual(str(message['To']), 'goglobal.care@yandex.ru')
        body = message.get_content()
        self.assertIn('event-123', body)
        self.assertNotIn('smtp-secret', body)
        self.assertNotIn('encryption-secret', body)
        calls = [c[0] for c in smtp.method_calls]
        self.assertLess(calls.index('starttls'), calls.index('login'))
        self.assertLess(calls.index('login'), calls.index('send_message'))

    @patch('backup.backup.smtplib.SMTP_SSL')
    def test_implicit_tls(self, factory):
        smtp = factory.return_value.__enter__.return_value
        smtp.send_message.return_value = {}
        self.assertTrue(notify_team(replace(self.settings, smtp_port=465,
                         smtp_use_tls=False, smtp_use_ssl=True), 'id', 'failure'))
        smtp.starttls.assert_not_called()

    @patch('backup.backup.smtplib.SMTP')
    def test_authentication_failure_is_reported_as_unsent(self, factory):
        smtp = factory.return_value.__enter__.return_value
        smtp.login.side_effect = smtplib.SMTPAuthenticationError(535, b'private error')
        self.assertFalse(notify_team(self.settings, 'id', 'failure'))
        smtp.send_message.assert_not_called()

    @patch('backup.backup.smtplib.SMTP')
    def test_refused_recipient(self, factory):
        smtp = factory.return_value.__enter__.return_value
        smtp.send_message.return_value = {'goglobal.care@yandex.ru': (550, b'refused')}
        self.assertFalse(notify_team(self.settings, 'id', 'failure'))

    @patch('backup.backup.smtplib.SMTP')
    def test_plaintext_smtp_is_not_used(self, factory):
        self.assertFalse(notify_team(replace(self.settings, smtp_use_tls=False), 'id', 'failure'))
        factory.assert_not_called()

    def test_optional_webhook_and_smtp_settings_from_environment(self):
        env = dict(PGHOST='db', PGDATABASE='test', PGUSER='test', PGPASSWORD='secret',
                   BACKUP_ENCRYPTION_PASSPHRASE='passphrase')
        with patch.dict(os.environ, env, clear=True):
            settings = Settings.from_env()
        self.assertIsNone(settings.alert_webhook_url)
        self.assertEqual(settings.smtp_to, 'goglobal.care@yandex.ru')

    def test_conflicting_tls_modes_rejected(self):
        env = dict(PGHOST='db', PGDATABASE='test', PGUSER='test', PGPASSWORD='secret',
                   BACKUP_ENCRYPTION_PASSPHRASE='passphrase',
                   BACKUP_SMTP_USE_TLS='1', BACKUP_SMTP_USE_SSL='1')
        with patch.dict(os.environ, env, clear=True):
            with self.assertRaises(BackupError):
                Settings.from_env()


if __name__ == '__main__':
    unittest.main()
