import json
import os
import sys
import unittest
from unittest.mock import MagicMock, patch

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
sys.path.insert(0, os.path.join(PROJECT_ROOT, 'alert'))

import app as alert_app  # noqa: E402


def async_failure():
    return {
        'version': '1.0',
        'timestamp': '2026-12-24T16:04:12.840Z',
        'requestContext': {
            'requestId': '46b636df-80b7-4476-96b5-dafc11051c82',
            'functionArn': 'arn:aws:lambda:us-east-1:1:function:melody-woods-water-supply-SacqPDTlGjRU',
            'condition': 'RetriesExhausted',
            'approximateInvokeCount': 3,
        },
        'requestPayload': {
            'sentinel_name': 'Well#3',
            'pump_name': '#3 Well Pump',
            'pump': '',
            'reason': {'type': 'well3'},
        },
        'responseContext': {'statusCode': 200, 'functionError': 'Unhandled'},
        'responsePayload': {
            'errorMessage': "POST /api/v1/device failed: Read timed out. (read timeout=20)",
            'errorType': 'SensaphoneAPIError',
            'requestId': '46b636df-80b7-4476-96b5-dafc11051c82',
            'stackTrace': [
                '  File "/var/task/app.py", line 114, in lambda_handler',
                '    devices = sensaphone_auth.with_session(get_sensaphone.system_status)',
            ],
        },
    }


def alarm(state='ALARM', old='OK', reason=None,
          name='melody-woods-water-handler-errors',
          description='A handler raised an unhandled exception.'):
    return {
        'AlarmName': name,
        'AlarmDescription': description,
        'NewStateValue': state,
        'OldStateValue': old,
        'NewStateReason': reason or (
            'Threshold Crossed: 1 datapoint [1.0 (24/12/26 16:11:00)] '
            'was greater than or equal to the threshold (1.0).'),
        'StateChangeTime': '2026-12-24T16:16:46.310+0000',
        'Region': 'US East (N. Virginia)',
        'Trigger': {'Period': 300},
    }


class TestAsyncFailureFormatting(unittest.TestCase):

    def test_identifies_function_error_and_trigger(self):
        subject, body = alert_app.format_notification(async_failure())

        self.assertIn('supply failed', subject)
        self.assertIn('SensaphoneAPIError', body)
        self.assertIn('Read timed out', body)
        self.assertIn('Well#3', body)
        self.assertIn('#3 Well Pump', body)
        self.assertIn('RetriesExhausted after 3 attempts', body)
        self.assertIn('File "/var/task/app.py"', body)

    def test_does_not_confuse_an_alarm_with_an_async_failure(self):
        self.assertEqual(alert_app.classify(alarm()), 'alarm')
        self.assertEqual(alert_app.classify(async_failure()), 'async_failure')
        self.assertIsNone(alert_app.classify({'Message': 'hello'}))


class TestAlarmFormatting(unittest.TestCase):

    def test_alarm_always_includes_description_and_state_reason(self):
        formatted = alert_app.format_notification(alarm(), logs_client=MagicMock())
        self.assertIsNotNone(formatted)
        subject, body = formatted
        self.assertIn('ALARM: melody-woods-water-handler-errors', subject)
        self.assertIn('A handler raised an unhandled exception', body)
        self.assertIn('24/12/26 16:11:00', body)

    def test_alarm_includes_matching_log_lines(self):
        logs = MagicMock()
        logs.filter_log_events.return_value = {'events': [
            {'message': '[ERROR] SensaphoneAPIError: POST /api/v1/device failed: Read timed out'},
            {'message': 'Traceback (most recent call last):'},
        ]}
        with patch.dict(os.environ, {'SUPPLY_LOG_GROUP': '/aws/lambda/supply'}):
            subject, body = alert_app.format_notification(
                alarm(), logs_client=logs)
        self.assertIn('Recent matching log lines', body)
        self.assertIn('Read timed out', body)

    def test_alarm_without_log_lines_still_sends_and_says_so(self):
        logs = MagicMock()
        logs.filter_log_events.return_value = {'events': []}
        with patch.dict(os.environ, {'SUPPLY_LOG_GROUP': '/aws/lambda/supply'}):
            subject, body = alert_app.format_notification(
                alarm(), logs_client=logs)
        self.assertIn('No matching log line was found', body)
        self.assertIn('/aws/lambda/supply', body)

    def test_ok_with_no_datapoints_is_suppressed(self):
        message = alarm(state='OK', old='ALARM', reason=(
            'Threshold Crossed: no datapoints were received for 1 period and '
            '1 missing datapoint was treated as [NonBreaching].'))
        self.assertFalse(alert_app.should_send_ok(message))
        self.assertIsNone(alert_app.format_notification(message, MagicMock()))

    def test_ok_without_a_previous_alarm_is_suppressed(self):
        message = alarm(state='OK', old='OK', reason=(
            'Threshold Crossed: 1 datapoint [0.0 (24/12/26 16:16:00)] was not '
            'greater than or equal to the threshold (1.0).'))
        self.assertFalse(alert_app.should_send_ok(message))

    def test_ok_after_a_real_recovery_is_sent(self):
        message = alarm(state='OK', old='ALARM', reason=(
            'Threshold Crossed: 1 datapoint [0.0 (24/12/26 16:16:00)] was not '
            'greater than or equal to the threshold (1.0).'))
        self.assertTrue(alert_app.should_send_ok(message))
        with patch.dict(os.environ, {'SUPPLY_LOG_GROUP': '/aws/lambda/supply'}):
            subject, body = alert_app.format_notification(message, MagicMock())
        self.assertIn('RECOVERED', subject)
        self.assertIn('real recovery', body)

    def test_unknown_alarm_uses_every_log_group(self):
        with patch.dict(os.environ, {
            'SUPPLY_LOG_GROUP': '/aws/lambda/supply',
            'TANK88K_LOG_GROUP': '/aws/lambda/tank88k',
            'EMAIL_LOG_GROUP': '/aws/lambda/email',
            'HEALTHCHECK_LOG_GROUP': '/aws/lambda/healthcheck',
        }):
            groups = alert_app.log_groups_for('melody-woods-water-new-alarm')
        self.assertEqual(len(groups), 4)

    def test_schedule_failures_does_not_search_handler_logs(self):
        self.assertEqual(alert_app.log_groups_for('melody-woods-water-schedule-failures'), [])

    def test_log_window_starts_before_the_reported_datapoint(self):
        start = alert_app.log_window_start(alarm())
        self.assertEqual(start.isoformat(), '2026-12-24T16:01:00+00:00')

    def test_insufficient_data_is_ignored(self):
        message = alarm(state='INSUFFICIENT_DATA', old='OK')
        self.assertIsNone(alert_app.format_notification(message, MagicMock()))

    def test_log_lookup_failure_still_sends_the_alarm(self):
        logs = MagicMock()
        logs.filter_log_events.side_effect = RuntimeError('denied')
        with patch.dict(os.environ, {'SUPPLY_LOG_GROUP': '/aws/lambda/supply'}):
            subject, body = alert_app.format_notification(alarm(), logs)
        self.assertIn('ALARM', subject)
        self.assertIn('could not read logs', body)

    def test_long_subject_is_truncated_to_the_sns_limit(self):
        message = async_failure()
        message['responsePayload']['errorType'] = 'X' * 200
        subject, _ = alert_app.format_notification(message)
        self.assertEqual(len(subject), 100)

    def test_non_alert_sns_message_is_ignored(self):
        self.assertIsNone(alert_app.format_notification(
            {'Type': 'SubscriptionConfirmation', 'Message': 'ignored'}, MagicMock()))


class TestHandler(unittest.TestCase):

    def _event(self, message):
        return {'Records': [{'Sns': {'Message': json.dumps(message)}}]}

    @patch('app.boto3.client')
    def test_publishes_a_formatted_alarm_once(self, client):
        sns = MagicMock()
        client.return_value = sns
        with patch.dict(os.environ, {'NOTIFICATION_TOPIC_ARN': 'arn:aws:sns:topic'}):
            result = alert_app.lambda_handler(self._event(alarm()), None)
        self.assertEqual(result['published'], 1)
        sns.publish.assert_called_once()
        kwargs = sns.publish.call_args.kwargs
        self.assertEqual(kwargs['TopicArn'], 'arn:aws:sns:topic')
        self.assertIn('ALARM', kwargs['Subject'])

    @patch('app.boto3.client')
    def test_does_not_publish_a_missing_data_ok(self, client):
        sns = MagicMock()
        client.return_value = sns
        message = alarm(state='OK', old='ALARM', reason=(
            'Threshold Crossed: no datapoints were received for 1 period and '
            '1 missing datapoint was treated as [NonBreaching].'))
        with patch.dict(os.environ, {'NOTIFICATION_TOPIC_ARN': 'arn:aws:sns:topic'}):
            result = alert_app.lambda_handler(self._event(message), None)
        self.assertEqual(result['published'], 0)
        sns.publish.assert_not_called()


if __name__ == '__main__':
    unittest.main()
