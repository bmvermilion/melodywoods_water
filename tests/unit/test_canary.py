import os
import sys
import unittest
from unittest.mock import patch

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
sys.path.insert(0, os.path.join(PROJECT_ROOT, 'healthcheck'))
LAYER_DIR = os.path.join(PROJECT_ROOT, 'layers', 'pysensaphone', 'python')
if os.path.isdir(LAYER_DIR):
    sys.path.insert(0, LAYER_DIR)

import app as canary


# The zones each sentinel actually has, trimmed to the ones the code reads.
# Well#5 reports meters, level, current and temperature but no output zone.
ZONES = {
    'TreatmentPlant': ['88k Pump', 'TP Chlorine Barrel Level'],
    '88kTank': ['88k Level'],
    'Well#3': ['#3 Well Pump'],
    'Well#5': [],
}


def device(name, level='22.0 Ft', online=True, power='On', zones=None):
    names = ZONES[name] if zones is None else zones
    zone_list = []
    for index, zone_name in enumerate(names):
        zone_list.append({'name': zone_name, 'zone_id': index + 1,
                          'value': level if zone_name == '88k Level' else 'Off'})
    return {'name': name, 'device_id': 1, 'is_online': online, 'power_value': power,
            'zone': zone_list}


def all_devices(**overrides):
    devices = [device(n) for n in canary.REQUIRED_DEVICES]
    for d in devices:
        if d['name'] in overrides:
            d.update(overrides[d['name']])
    return devices


class TestDeviceChecks(unittest.TestCase):

    def test_healthy_system_passes(self):
        self.assertEqual(canary.check_devices(all_devices()), [])

    def test_offline_devices_are_not_a_canary_failure(self):
        """Sensaphone already alarms offline devices; that is not our breakage."""
        devices = all_devices(TreatmentPlant={'is_online': False, 'power_value': 'Off'},
                             **{'88kTank': {'is_online': False}})
        self.assertEqual(canary.check_devices(devices), [])

    def test_missing_device_fails(self):
        devices = [d for d in all_devices() if d['name'] != 'Well#5']
        problems = canary.check_devices(devices)
        self.assertEqual(len(problems), 1)
        self.assertIn('Well#5', problems[0])

    def test_missing_level_zone_fails(self):
        devices = all_devices()
        for d in devices:
            if d['name'] == '88kTank':
                d['zone'] = []
        problems = canary.check_devices(devices)
        self.assertIn('88k Level', problems[0])

    def test_unparseable_level_fails(self):
        problems = canary.check_devices(all_devices(**{'88kTank': {'zone': [
            {'name': '88k Level', 'zone_id': 2, 'value': '???'}]}}))
        self.assertEqual(len(problems), 1)
        self.assertIn('no numeric reading', problems[0])

    def test_zero_level_is_not_a_canary_failure(self):
        """A 0 reading is a sensor fault the handlers deal with, not our breakage."""
        problems = canary.check_devices(all_devices(**{'88kTank': {'zone': [
            {'name': '88k Level', 'zone_id': 2, 'value': '0.0 Ft'}]}}))
        self.assertEqual(problems, [])

    def test_missing_pump_relay_fails(self):
        """supply returns 404 for a renamed relay and pages nobody."""
        problems = canary.check_devices(
            all_devices(**{'Well#3': {'zone': []}}))
        self.assertEqual(len(problems), 1)
        self.assertIn('#3 Well Pump', problems[0])

    def test_missing_chlorine_zone_fails(self):
        """The chlorine interlock fails closed, so a rename must be caught here."""
        problems = canary.check_devices(
            all_devices(**{'TreatmentPlant': {'zone': []}}))
        self.assertEqual(len(problems), 2)
        joined = '; '.join(problems)
        self.assertIn('TP Chlorine Barrel Level', joined)
        self.assertIn('88k Pump', joined)


class TestEmailPlumbingChecks(unittest.TestCase):
    """The parser can be perfect and still never run if the receipt rule drifts."""

    ARN = 'arn:aws:lambda:us-east-1:1:function:email'
    BUCKET = 'melody-woods-water-emails-1'
    POLICY = '{"Statement":[{"Principal":{"Service":"ses.amazonaws.com"}}]}'

    @staticmethod
    def rule(**kwargs):
        base = {
            'Name': 'DirectToLambdaRule',
            'Enabled': True,
            'Actions': [
                {'S3Action': {'BucketName': TestEmailPlumbingChecks.BUCKET}},
                {'LambdaAction': {'FunctionArn': TestEmailPlumbingChecks.ARN}},
            ],
        }
        base.update(kwargs)
        return base

    def test_healthy_plumbing_passes(self):
        self.assertEqual(
            canary.check_email_plumbing([self.rule()], self.BUCKET, self.ARN, self.POLICY), [])

    def test_disabled_rule_fails(self):
        problems = canary.check_email_plumbing(
            [self.rule(Enabled=False)], self.BUCKET, self.ARN, self.POLICY)
        self.assertEqual(len(problems), 1)
        self.assertIn('no enabled receipt rule', problems[0])

    def test_missing_s3_action_fails(self):
        rule = self.rule()
        rule['Actions'] = [{'LambdaAction': {'FunctionArn': self.ARN}}]
        problems = canary.check_email_plumbing([rule], self.BUCKET, self.ARN, self.POLICY)
        self.assertIn('has no S3 action', problems[0])

    def test_wrong_bucket_fails(self):
        rule = self.rule()
        rule['Actions'][0] = {'S3Action': {'BucketName': 'somewhere-else'}}
        problems = canary.check_email_plumbing([rule], self.BUCKET, self.ARN, self.POLICY)
        self.assertIn('somewhere-else', problems[0])

    def test_bucket_policy_without_ses_fails(self):
        problems = canary.check_email_plumbing([self.rule()], self.BUCKET, self.ARN,
                                               '{"Statement":[]}')
        self.assertEqual(len(problems), 1)
        self.assertIn('does not allow ses.amazonaws.com', problems[0])

    def test_unreadable_policy_is_reported(self):
        problems = canary.check_email_plumbing([self.rule()], self.BUCKET, self.ARN, '')
        self.assertIn('does not allow ses.amazonaws.com', problems[0])


class TestParserChecks(unittest.TestCase):

    def test_samples_parse(self):
        self.assertEqual(canary.check_parser(), [])


class TestHandler(unittest.TestCase):

    def _run(self, devices):
        with patch.object(canary.sensaphone_auth, 'check_valid_session', return_value={}), \
             patch.object(canary.get_sensaphone, 'system_status', return_value=devices), \
             patch.object(canary, 'email_plumbing', return_value=[]), \
             patch.object(canary, 'publish') as mock_publish:
            result = canary.lambda_handler({}, None)
        return result, mock_publish

    def test_publishes_success_and_200(self):
        result, publish = self._run(all_devices())
        self.assertEqual(result['statusCode'], 200)
        publish.assert_called_once_with(True)

    def test_publishes_failure_and_500(self):
        result, publish = self._run([d for d in all_devices() if d['name'] != 'Well#3'])
        self.assertEqual(result['statusCode'], 500)
        publish.assert_called_once_with(False)

    def test_tolerates_appearing_offline(self):
        result, publish = self._run(all_devices(**{'88kTank': {'is_online': False}}))
        self.assertEqual(result['statusCode'], 200)
        publish.assert_called_once_with(True)


if __name__ == '__main__':
    unittest.main()
