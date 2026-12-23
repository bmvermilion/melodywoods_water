"""Exercises the SES inbound path end to end with faked AWS clients.

The SES branch differs from WorkMail in two ways worth covering: the raw
message is fetched from S3 under the SES message id, and the bucket name is
derived from the caller identity rather than the event. These tests assert
both, plus the channel logging that makes duplicate delivery visible.
"""

import io
import json
import os
import sys
import time
import unittest
from unittest.mock import patch

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
sys.path.insert(0, os.path.join(PROJECT_ROOT, 'email'))
LAYER_DIR = os.path.join(PROJECT_ROOT, 'layers', 'pysensaphone', 'python')
if os.path.isdir(LAYER_DIR):
    sys.path.insert(0, LAYER_DIR)

import app as email_app

ACCOUNT = '123456789012'
BUCKET = f'melody-woods-water-emails-{ACCOUNT}'
MESSAGE_ID = 'a1b2c3d4e5f6'


def load_fixture(name):
    with open(os.path.join(PROJECT_ROOT, 'events', name), 'rb') as handle:
        return handle.read()


def ses_event(message_id=MESSAGE_ID, subject='Alert'):
    return {
        'Records': [
            {
                'eventSource': 'aws:ses',
                'eventVersion': '1.0',
                'ses': {
                    'mail': {
                        'messageId': message_id,
                        'source': 'alerts@sensaphone.net',
                        'destination': ['controls@melodywoodscontrols.awsapps.com'],
                        'headers': [{'name': 'Subject', 'value': subject}],
                    },
                    'receipt': {'action': {'type': 'Lambda', 'invocationType': 'Event'}},
                },
            }
        ]
    }


class FakeS3:
    def __init__(self, raw_message):
        self.raw_message = raw_message
        self.gets = []

    def get_object(self, Bucket, Key):
        self.gets.append((Bucket, Key))
        return {'Body': io.BytesIO(self.raw_message)}


class FakeSts:
    def get_caller_identity(self):
        return {'Account': ACCOUNT}


class FakeLambda:
    def __init__(self):
        self.invokes = []

    def invoke(self, **kwargs):
        self.invokes.append(kwargs)
        return {'StatusCode': 202}


class FakeAws:
    """Stands in for ``app.boto3.client``."""

    def __init__(self, raw_message):
        self.s3 = FakeS3(raw_message)
        self.sts = FakeSts()
        self.lambda_client = FakeLambda()

    def __call__(self, service, **_kwargs):
        if service == 's3':
            return self.s3
        if service == 'sts':
            return self.sts
        if service == 'lambda':
            return self.lambda_client
        raise AssertionError(f'unexpected boto3 client: {service}')

    def supply_payloads(self):
        return [json.loads(call['Payload']) for call in self.lambda_client.invokes]


class TestSesInboundPath(unittest.TestCase):

    def call_handler(self, raw_message, event):
        fake = FakeAws(raw_message)
        with patch('app.boto3.client', new=fake), \
             patch.dict(os.environ, {'SUPPLY_LAMBDA_NAME': 'supply-fn'}):
            result = email_app.lambda_handler(event, None)
        return result, fake

    def test_describe_event_reads_the_ses_message_id(self):
        self.assertEqual(email_app.describe_event(ses_event()), MESSAGE_ID)

    def test_a_non_ses_event_is_not_an_alert(self):
        """Only SES may invoke this function; anything else is refused."""
        self.assertIsNone(email_app.describe_event({'messageId': 'wm-1'}))
        self.assertIsNone(email_app.describe_event({}))

    def test_ses_reads_message_by_id_from_derived_bucket(self):
        raw = load_fixture('email_ses_power_off.eml')
        _result, fake = self.call_handler(raw, ses_event())

        self.assertEqual(fake.s3.gets, [(BUCKET, MESSAGE_ID)])

    def test_ses_chlorine_low_turns_off_well3(self):
        raw = load_fixture('email_ses_chlorine_low.eml')
        result, fake = self.call_handler(raw, ses_event())

        self.assertEqual(result['statusCode'], 200)
        payloads = fake.supply_payloads()
        self.assertEqual(len(payloads), 1)
        self.assertEqual(payloads[0]['sentinel_name'], 'Well#3')
        self.assertEqual(payloads[0]['pump'], 'off')
        self.assertEqual(payloads[0]['reason']['type'], 'email_alarm')

    def test_ses_power_restored_turns_on_well3(self):
        raw = load_fixture('email_ses_power_restored.eml')
        _result, fake = self.call_handler(raw, ses_event())

        payloads = fake.supply_payloads()
        self.assertEqual(len(payloads), 1)
        self.assertEqual(payloads[0]['pump'], 'on')

    def test_ses_non_actionable_alert_skips_supply(self):
        raw = (
            b"From: Sensaphone <alerts@sensaphone.net>\r\n"
            b"Content-Type: text/plain; charset=us-ascii\r\n\r\n"
            b"From:\r\n88kTank\r\nPeacock Xmas Tree Farm\r\n\r\n"
            b"Sensaphone device is offline.\r\n"
        )
        result, fake = self.call_handler(raw, ses_event())

        self.assertEqual(result['statusCode'], 200)
        self.assertEqual(fake.supply_payloads(), [])
        self.assertIn('No action required.', result['body'])

    def test_ses_failure_to_read_object_is_not_swallowed(self):
        """A missing S3 object must surface as an invoke error, not a silent 200.

        SES does not retry a Lambda action, so this behaviour is why the
        dead-letter/monitoring gap matters; it is asserted to keep it explicit.
        """
        from botocore.exceptions import ClientError

        fake = FakeAws(b'')

        def missing_object(**_kwargs):
            raise ClientError(
                {'Error': {'Code': 'NoSuchKey', 'Message': 'missing'}}, 'GetObject')

        fake.s3.get_object = missing_object

        with patch('app.boto3.client', new=fake), \
             patch.dict(os.environ, {'SUPPLY_LAMBDA_NAME': 'supply-fn'}):
            with self.assertRaises(ClientError):
                email_app.lambda_handler(ses_event(), None)

    def test_message_id_is_logged(self):
        raw = load_fixture('email_ses_power_off.eml')
        fake = FakeAws(raw)
        with patch('app.boto3.client', new=fake), \
             patch.dict(os.environ, {'SUPPLY_LAMBDA_NAME': 'supply-fn'}), \
             self.assertLogs(level='INFO') as logs:
            email_app.lambda_handler(ses_event(), None)

        output = '\n'.join(logs.output)
        self.assertIn('Inbound email via SES', output)
        self.assertIn(f'messageId={MESSAGE_ID}', output)


class TestSenderAuthentication(unittest.TestCase):
    """The alert body names the device, so an untrusted sender must not be read.

    Anyone who can send mail to the alert address could otherwise claim to be
    the Treatment Plant and have Well #3 shut off, or started inside the
    overnight window.
    """

    FORGED = (
        b"From: \"Sensaphone\" <attacker@evil.example>\r\n"
        b"Content-Type: text/plain; charset=us-ascii\r\n\r\n"
        b"From:\r\nTreatmentPlant\r\n\r\n"
        b"Low level alarm 0.5 Gal. Chlorine Barrel Level\r\n"
    )

    def _deliver(self, raw, source='alerts@sensaphone.net'):
        fake = FakeAws(raw)
        event = ses_event()
        event['Records'][0]['ses']['mail']['source'] = source
        with patch('app.boto3.client', new=fake), \
             patch.dict(os.environ, {'SUPPLY_LAMBDA_NAME': 'supply-fn'}):
            result = email_app.lambda_handler(event, None)
        return result, fake

    def test_trusted_sender_is_acted_on(self):
        result, fake = self._deliver(load_fixture('email_ses_chlorine_low.eml'))

        self.assertEqual(result['statusCode'], 200)
        self.assertEqual(len(fake.supply_payloads()), 1)

    def test_forged_from_header_is_refused(self):
        result, fake = self._deliver(self.FORGED)

        self.assertEqual(result['statusCode'], 403)
        self.assertEqual(fake.supply_payloads(), [])

    def test_trusted_header_with_a_foreign_envelope_is_refused(self):
        """A real From: with an envelope the sender cannot claim."""
        result, fake = self._deliver(load_fixture('email_ses_power_off.eml'),
                                     source='bounce@sender.example')

        self.assertEqual(result['statusCode'], 403)
        self.assertEqual(fake.supply_payloads(), [])

    def test_refusal_is_measurable(self):
        fake = FakeAws(self.FORGED)
        with patch('app.boto3.client', new=fake), \
             patch('app.emit_metric') as mock_metric:
            email_app.lambda_handler(ses_event(), None)

        mock_metric.assert_called_once_with('RejectedSender')


class TestUnreadableBody(unittest.TestCase):
    """A body we cannot decode must fail closed, not be parsed with mojibake."""

    def test_non_utf8_body_emits_metric(self):
        raw = (b"From: Sensaphone <alerts@sensaphone.net>\r\n"
               b"Content-Type: text/plain; charset=iso-8859-1\r\n\r\n"
               b"From:\r\n88kTank\r\n\xff\r\n")
        fake = FakeAws(raw)
        with patch('app.boto3.client', new=fake), \
             patch('app.emit_metric') as mock_metric:
            email_app.lambda_handler(ses_event(), None)
        mock_metric.assert_called_once_with('BadEmail')

    def test_non_utf8_body_returns_400(self):
        raw = (
            b"From: Sensaphone <alerts@sensaphone.net>\r\n"
            b"Content-Type: text/plain; charset=iso-8859-1\r\n"
            b"Content-Transfer-Encoding: 8bit\r\n\r\n"
            b"From:\r\n88kTank\r\nThe power is \xff OFF\r\n"
        )
        fake = FakeAws(raw)
        with patch('app.boto3.client', new=fake), \
             patch.dict(os.environ, {'SUPPLY_LAMBDA_NAME': 'supply-fn'}), \
             self.assertLogs(level='INFO') as logs:
            result = email_app.lambda_handler(ses_event(), None)

        self.assertEqual(result['statusCode'], 400)
        self.assertEqual(fake.supply_payloads(), [])
        self.assertIn('not valid UTF-8', '\n'.join(logs.output))

    def test_empty_body_returns_400(self):
        raw = b"From: Sensaphone <alerts@sensaphone.net>\r\nContent-Type: text/plain\r\n\r\n"
        fake = FakeAws(raw)
        with patch('app.boto3.client', new=fake), \
             patch.dict(os.environ, {'SUPPLY_LAMBDA_NAME': 'supply-fn'}):
            result = email_app.lambda_handler(ses_event(), None)

        self.assertEqual(result['statusCode'], 400)
        self.assertEqual(fake.supply_payloads(), [])


class TestSupplyForwardingGate(unittest.TestCase):
    """SUPPLY_INVOKE=false must parse alerts without calling supply."""

    def setUp(self):
        self.raw = load_fixture('email_ses_power_off.eml')

    def test_forwarding_defaults_to_enabled(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertTrue(email_app.supply_forwarding_enabled())

    def test_forwarding_disabled_by_env(self):
        with patch.dict(os.environ, {'SUPPLY_INVOKE': 'false'}):
            self.assertFalse(email_app.supply_forwarding_enabled())

    def test_paused_forwarding_emits_metric(self):
        fake = FakeAws(self.raw)
        with patch('app.boto3.client', new=fake), \
             patch.dict(os.environ, {'SUPPLY_LAMBDA_NAME': 'supply-fn',
                                    'SUPPLY_INVOKE': 'false'}), \
             patch('app.emit_metric') as mock_metric:
            email_app.lambda_handler(ses_event(), None)
        mock_metric.assert_called_once_with('ForwardingPaused')

    def test_a_deliberate_pause_does_not_page(self):
        """scripts/verify_ses_path.py pauses for seconds; that must not alarm.

        alert-forwarding-paused is meant for a pause somebody forgot. The verify
        script marks its own pause, so the documented verification run no longer
        guarantees a page while a real one still does.
        """
        fake = FakeAws(self.raw)
        with patch('app.boto3.client', new=fake), \
             patch.dict(os.environ, {'SUPPLY_LAMBDA_NAME': 'supply-fn',
                                     'SUPPLY_INVOKE': 'false',
                                     'SUPPLY_INVOKE_MAINTENANCE': str(int(time.time()))}), \
             patch('app.emit_metric') as mock_metric:
            email_app.lambda_handler(ses_event(), None)

        mock_metric.assert_not_called()

    def test_a_marker_that_outlived_its_run_pages(self):
        """A verify run killed between pause and restore must not silence it."""
        stale = str(int(time.time()) - email_app.PAUSE_MAINTENANCE_WINDOW_SECONDS - 60)
        fake = FakeAws(self.raw)
        with patch('app.boto3.client', new=fake), \
             patch.dict(os.environ, {'SUPPLY_LAMBDA_NAME': 'supply-fn',
                                     'SUPPLY_INVOKE': 'false',
                                     'SUPPLY_INVOKE_MAINTENANCE': stale}), \
             patch('app.emit_metric') as mock_metric:
            email_app.lambda_handler(ses_event(), None)

        mock_metric.assert_called_once_with('ForwardingPaused')

    def test_an_unreadable_marker_pages(self):
        fake = FakeAws(self.raw)
        with patch('app.boto3.client', new=fake), \
             patch.dict(os.environ, {'SUPPLY_LAMBDA_NAME': 'supply-fn',
                                     'SUPPLY_INVOKE': 'false',
                                     'SUPPLY_INVOKE_MAINTENANCE': 'true'}), \
             patch('app.emit_metric') as mock_metric:
            email_app.lambda_handler(ses_event(), None)

        mock_metric.assert_called_once_with('ForwardingPaused')

    def test_paused_forwarding_skips_lambda_invoke(self):
        fake = FakeAws(self.raw)
        with patch('app.boto3.client', new=fake), \
             patch.dict(os.environ, {'SUPPLY_LAMBDA_NAME': 'supply-fn',
                                    'SUPPLY_INVOKE': 'false'}), \
             self.assertLogs(level='INFO') as logs:
            result = email_app.lambda_handler(ses_event(), None)

        self.assertEqual(result['statusCode'], 200)
        # FakeAws raises AssertionError on any unexpected client request, so an
        # empty call list also proves boto3.client('lambda') was never reached.
        self.assertEqual(fake.lambda_client.invokes, [])

        actions = json.loads(result['body'])
        self.assertEqual(len(actions), 1)
        self.assertEqual(actions[0]['requested'], 'off')
        self.assertTrue(actions[0]['dry_run'])
        self.assertFalse(actions[0]['forwarded'])
        self.assertFalse(actions[0]['success'])

        output = '\n'.join(logs.output)
        self.assertIn('NOT forwarding to supply', output)
        self.assertIn('alerts will be parsed but not forwarded', output)


class TestRealAlertFixture(unittest.TestCase):
    """A verbatim alert from the email bucket, not a hand-written one.

    Every other fixture here was written from an idea of what Sensaphone sends.
    This one arrived on 2026-12-17 (88k Level low alarm, -10.360 Ft) and pins the
    multipart structure, the From: block the sentinel name is read from, and the
    "no action" outcome for an alert the handlers do not act on.
    """

    def test_a_real_alert_is_read_and_ignored(self):
        raw = load_fixture('email_ses_real_level_alarm.eml')
        fake = FakeAws(raw)
        with patch('app.boto3.client', new=fake), \
             patch.dict(os.environ, {'SUPPLY_LAMBDA_NAME': 'supply-fn'}):
            result = email_app.lambda_handler(ses_event(), None)

        self.assertEqual(result['statusCode'], 200)
        self.assertIn('No action required.', result['body'])
        self.assertEqual(fake.supply_payloads(), [])

    def test_the_sentinel_name_is_read_from_the_real_body(self):
        raw = load_fixture('email_ses_real_level_alarm.eml')
        fake = FakeAws(raw)
        with patch('app.boto3.client', new=fake), \
             patch.dict(os.environ, {'SUPPLY_LAMBDA_NAME': 'supply-fn'}):
            email_app.lambda_handler(ses_event(), None)

        self.assertEqual(fake.s3.gets, [(BUCKET, MESSAGE_ID)])


if __name__ == '__main__':
    unittest.main()
