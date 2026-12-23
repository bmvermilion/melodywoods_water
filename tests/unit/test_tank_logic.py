import unittest
from unittest.mock import MagicMock, patch
import sys
import os
import json
from datetime import datetime
import dateutil.tz

# Resolve paths relative to this file so the tests work from any cwd.
PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
# Tank handler must win over other lambdas' app.py modules
sys.path.insert(0, os.path.join(PROJECT_ROOT, '88k_tank'))
# The vendored layer is what gets deployed; fall back to an installed
# pysensaphone package when the layer is absent.
LAYER_DIR = os.path.join(PROJECT_ROOT, 'layers', 'pysensaphone', 'python')
if os.path.isdir(LAYER_DIR):
    sys.path.insert(0, LAYER_DIR)

import app as tank_app

# Do not inherit DRY_RUN from the environment: `make deploy DRY_RUN=true` exports
# it to every recipe, including this one, and the handler then correctly skips the
# write that these tests assert. Tests that want dry run patch it explicitly.
tank_app.water_logic.DRY_RUN = False

class TestTankLogic(unittest.TestCase):

    @patch('app.water_logic.get_ssm_param')
    @patch('app.sensaphone_auth.check_valid_session')
    @patch('app.get_sensaphone.system_status')
    @patch('app.set_sensaphone.change_device_output')
    def test_88k_tank_full_shutoff(self, mock_set, mock_status, mock_auth, mock_ssm):
        """Test that if tank level > shutoff_level, pump is turned OFF"""
        
        # Mock SSM Parameters
        mock_ssm.side_effect = lambda Name, default_value=None: '23.3' if Name == 'shutoff_level_88k' else '22.8'

        # Mock Event (Hourly check)
        event = {"pump": "", "reason": "Hourly"}

        # Mock System Status: Tank is at 24.0 ft (OVER LIMIT)
        mock_status.return_value = [
            {
                'name': 'TreatmentPlant',
                'device_id': 200,
                'is_online': True,
                'power_value': 'On',
                'zone': [{'name': '88k Pump', 'zone_id': 10, 'value': 'on'}]
            },
            {
                'name': '88kTank',
                'is_online': True,
                'power_value': 'On',
                'zone': [{'name': '88k Level', 'value': '24.0Ft'}]
            }
        ]
        
        mock_set.return_value = {'result': {'success': True}}

        tank_app.lambda_handler(event, None)

        # Verify pump was set to 0 (OFF)
        mock_set.assert_called_with(unittest.mock.ANY, 200, 10, 0)

    @patch('app.water_logic.get_ssm_param')
    @patch('app.sensaphone_auth.check_valid_session')
    @patch('app.get_sensaphone.system_status')
    @patch('app.set_sensaphone.change_device_output')
    def test_power_out_shuts_off_without_dry_run(self, mock_set, mock_status,
                                                 mock_auth, mock_ssm):
        """The power-out safety path still writes when DRY_RUN is off."""
        mock_ssm.side_effect = lambda Name, default_value=None: '23.3' \
            if Name == 'shutoff_level_88k' else '22.8'
        mock_status.return_value = _status(tp_power='Off', level='22.0Ft')
        mock_set.return_value = {'result': {'success': True}}

        with patch.object(tank_app.water_logic, 'DRY_RUN', False):
            tank_app.lambda_handler({'pump': '', 'reason': 'Hourly'}, None)

        mock_set.assert_called_once_with(unittest.mock.ANY, 200, 10, 0)

    @patch('app.water_logic.get_ssm_param')
    @patch('app.sensaphone_auth.check_valid_session')
    @patch('app.get_sensaphone.system_status')
    @patch('app.set_sensaphone.change_device_output')
    def test_power_out_respects_dry_run(self, mock_set, mock_status,
                                        mock_auth, mock_ssm):
        """A dry-run deploy must not write, safety path included."""
        mock_ssm.side_effect = lambda Name, default_value=None: '23.3' \
            if Name == 'shutoff_level_88k' else '22.8'
        mock_status.return_value = _status(tp_power='Off', level='22.0Ft')

        with patch.object(tank_app.water_logic, 'DRY_RUN', True), \
             self.assertLogs(level='INFO') as logs:
            result = tank_app.lambda_handler({'pump': '', 'reason': 'Hourly'}, None)

        mock_set.assert_not_called()
        self.assertEqual(result['statusCode'], 503)
        self.assertIn('Would have set Device 200 Zone 10 to 0 (power out)',
                      '\n'.join(logs.output))
        self.assertIn('[DRY RUN]', result['body']['msg'])


def _status(tp_power='On', power_value=None, level='24.0Ft',
            tp_online=True, tank_online=True, pump='on', ac='119.5'):
    tank_zones = [{'name': '88k Level', 'value': level}]
    if ac is not None:
        tank_zones.append({'name': 'A/C Pwr', 'value': ac})
    return [
        {
            'name': 'TreatmentPlant',
            'device_id': 200,
            'is_online': tp_online,
            'power_value': tp_power,
            'zone': [{'name': '88k Pump', 'zone_id': 10, 'value': pump}]
        },
        {
            'name': '88kTank',
            'is_online': tank_online,
            'power_value': power_value or 'On',
            'zone': tank_zones
        }
    ]

class TestOfflineSentinelGuards(unittest.TestCase):
    """The 2026-12-14 incident: 88kTank offline, power_value still "On"."""

    def _run(self, event, **status_kwargs):
        with patch('app.water_logic.get_ssm_param') as mock_ssm, \
             patch('app.sensaphone_auth.check_valid_session'), \
             patch('app.get_sensaphone.system_status') as mock_status, \
             patch('app.set_sensaphone.change_device_output') as mock_set, \
             patch.object(tank_app.water_logic, 'DRY_RUN', False):
            mock_ssm.side_effect = lambda Name, default_value=None: '23.3' \
                if Name == 'shutoff_level_88k' else '22.8'
            mock_status.return_value = _status(**status_kwargs)
            mock_set.return_value = {'result': {'success': True}}
            result = tank_app.lambda_handler(event, None)
        return result, mock_set

    def test_tank_offline_never_turns_pump_on_at_9pm(self):
        """Stale level 22.886 + stale power "On" must not start the 5hp."""
        with patch.object(tank_app.water_logic, 'get_pacific_time') as mock_time:
            mock_time.return_value = datetime(
                2026, 12, 14, 21, 0, tzinfo=dateutil.tz.gettz('US/Pacific'))
            result, mock_set = self._run(
                {'pump': 'on', 'reason': '9PM'},
                tank_online=False, level='22.886 Ft', pump='off')

        mock_set.assert_not_called()
        self.assertEqual(result['statusCode'], 503)
        self.assertIn('88kTank offline', result['body']['msg'])

    def test_tank_offline_stops_a_running_pump(self):
        result, mock_set = self._run(
            {'pump': '', 'reason': 'Hourly'},
            tank_online=False, level='22.886 Ft', pump='on')

        mock_set.assert_called_once_with(unittest.mock.ANY, 200, 10, 0)
        self.assertEqual(result['statusCode'], 503)
        self.assertIn('requested OFF', result['body']['msg'])

    def test_refusal_emits_metric(self):
        with patch.object(tank_app, 'emit_metric') as mock_metric:
            self._run({'pump': '', 'reason': 'Hourly'},
                      tank_online=False, level='22.0 Ft', pump='off')
        mock_metric.assert_called_once_with('RefusedActuation')

    def test_zero_level_is_treated_as_invalid(self):
        """A dead 4-20mA loop reads 0.0; it must not look like an empty tank."""
        result, mock_set = self._run(
            {'pump': 'on', 'reason': '9PM'},
            level='0.0 Ft', pump='off')

        mock_set.assert_not_called()
        self.assertEqual(result['statusCode'], 503)
        self.assertIn('level reading invalid', result['body']['msg'])
        self.assertIn('assumed sensor fault', result['body']['msg'])
        self.assertIn('operate manually', result['body']['msg'])

    def test_9pm_on_skipped_when_already_at_high_limit(self):
        with patch.object(tank_app.water_logic, 'get_pacific_time') as mock_time:
            mock_time.return_value = datetime(
                2026, 12, 18, 21, 0, tzinfo=dateutil.tz.gettz('US/Pacific'))
            result, mock_set = self._run(
                {'pump': 'on', 'reason': '9PM'}, level='23.35 Ft', pump='off')

        mock_set.assert_not_called()
        self.assertEqual(result['statusCode'], 200)
        self.assertIn('9PM ON skipped', result['body']['msg'])

    def test_9pm_on_allowed_just_below_high_limit(self):
        with patch.object(tank_app.water_logic, 'get_pacific_time') as mock_time:
            mock_time.return_value = datetime(
                2026, 12, 18, 21, 0, tzinfo=dateutil.tz.gettz('US/Pacific'))
            result, mock_set = self._run(
                {'pump': 'on', 'reason': '9PM'}, level='23.2 Ft', pump='off')

        mock_set.assert_called_once_with(unittest.mock.ANY, 200, 10, 1)
        self.assertEqual(result['statusCode'], 200)

    def test_tp_offline_refuses_to_actuate(self):
        result, mock_set = self._run(
            {'pump': '', 'reason': 'Hourly'},
            tp_online=False, level='21.0 Ft', pump='off')

        mock_set.assert_not_called()
        self.assertEqual(result['statusCode'], 503)
        self.assertIn('TreatmentPlant offline', result['body']['msg'])

    def test_tp_offline_emits_metric(self):
        """The pump site going offline has to page, not just log."""
        with patch.object(tank_app, 'emit_metric') as mock_metric:
            self._run({'pump': '', 'reason': 'Hourly'},
                      tp_online=False, level='21.0 Ft', pump='off')

        mock_metric.assert_called_once_with('RefusedActuation')

    def test_unknown_power_shuts_the_pump_off(self):
        """Anything that is not 'on' is a power failure: never skip the shutoff."""
        result, mock_set = self._run(
            {'pump': '', 'reason': 'Hourly'},
            tp_power='Unknown', level='25.0 Ft', pump='On')

        mock_set.assert_called_once_with(unittest.mock.ANY, 200, 10, 0)
        self.assertEqual(result['statusCode'], 503)
        self.assertIn('Power Out', result['body']['msg'])

    def test_missing_power_value_shuts_the_pump_off(self):
        result, mock_set = self._run(
            {'pump': '', 'reason': 'Hourly'},
            tp_power=None, level='25.0 Ft', pump='On')

        mock_set.assert_called_once_with(unittest.mock.ANY, 200, 10, 0)
        self.assertEqual(result['statusCode'], 503)

    def test_lowercase_power_value_is_still_power(self):
        """Normalised, so a casing change in the API cannot disable the shutoff."""
        result, mock_set = self._run(
            {'pump': '', 'reason': 'Hourly'},
            tp_power='on', level='25.0 Ft', pump='On')

        mock_set.assert_called_once_with(unittest.mock.ANY, 200, 10, 0)
        self.assertEqual(result['statusCode'], 200)
        self.assertIn('High Limit', result['body']['msg'])

    def test_low_ac_does_not_stop_the_pump(self):
        """The 88k runs on battery/UPS: a live level is trustworthy without AC."""
        with patch.object(tank_app.water_logic, 'get_pacific_time') as mock_time:
            mock_time.return_value = datetime(
                2026, 12, 20, 22, 5, tzinfo=dateutil.tz.gettz('US/Pacific'))
            result, mock_set = self._run(
                {'pump': '', 'reason': 'Hourly'},
                power_value='Off', level='22.0 Ft', ac='12.5', pump='off')

        mock_set.assert_called_once_with(unittest.mock.ANY, 200, 10, 1)
        self.assertEqual(result['statusCode'], 200)

    def test_low_ac_is_logged(self):
        with patch('app.water_logic.get_pacific_time') as mock_time, \
             self.assertLogs(level='WARNING') as logs:
            mock_time.return_value = datetime(
                2026, 12, 20, 22, 5, tzinfo=dateutil.tz.gettz('US/Pacific'))
            self._run({'pump': '', 'reason': 'Hourly'},
                      power_value='Off', level='22.0 Ft', ac='12.5', pump='off')

        self.assertIn('88kTank reports no utility power', '\n'.join(logs.output))

    def test_healthy_tank_still_turns_on(self):
        """The guards must not block normal operation."""
        with patch.object(tank_app.water_logic, 'get_pacific_time') as mock_time:
            mock_time.return_value = datetime(
                2026, 12, 18, 21, 0, tzinfo=dateutil.tz.gettz('US/Pacific'))
            result, mock_set = self._run(
                {'pump': 'on', 'reason': '9PM'}, level='22.0 Ft', pump='off')

        mock_set.assert_called_once_with(unittest.mock.ANY, 200, 10, 1)
        self.assertEqual(result['statusCode'], 200)


class TestNightFillCatchUp(unittest.TestCase):
    """A blocked 9 PM attempt must not leave the tank unfilled all night."""

    def _hourly(self, hour, level, pump='off'):
        with patch('app.water_logic.get_ssm_param') as mock_ssm, \
             patch('app.sensaphone_auth.check_valid_session'), \
             patch('app.get_sensaphone.system_status') as mock_status, \
             patch('app.set_sensaphone.change_device_output') as mock_set, \
             patch.object(tank_app.water_logic, 'DRY_RUN', False), \
             patch.object(tank_app.water_logic, 'get_pacific_time') as mock_time:
            mock_ssm.side_effect = lambda Name, default_value=None: '23.3' \
                if Name == 'shutoff_level_88k' else '22.8'
            mock_status.return_value = _status(level=f'{level} Ft', pump=pump)
            mock_set.return_value = {'result': {'success': True}}
            mock_time.return_value = datetime(2026, 12, 18, hour, 5,
                                              tzinfo=dateutil.tz.gettz('US/Pacific'))
            result = tank_app.lambda_handler({'pump': '', 'reason': 'Hourly'}, None)
        return result, mock_set

    def test_hour_after_missed_9pm_starts_the_pump(self):
        result, mock_set = self._hourly(22, 22.5)

        mock_set.assert_called_once_with(unittest.mock.ANY, 200, 10, 1)
        self.assertIn('Night Fill', result['body']['msg'])
        self.assertEqual(result['statusCode'], 200)

    def test_early_morning_still_starts_the_pump(self):
        _result, mock_set = self._hourly(6, 22.5)
        mock_set.assert_called_once_with(unittest.mock.ANY, 200, 10, 1)

    def test_high_level_is_not_restarted_so_no_cycle(self):
        """23.0 is above the noon level: leave it alone, do not hourly cycle."""
        _result, mock_set = self._hourly(22, 23.0)
        mock_set.assert_not_called()

    def test_daytime_does_not_start_a_fill(self):
        _result, mock_set = self._hourly(10, 22.5)
        mock_set.assert_not_called()


class TestNoOpWrites(unittest.TestCase):
    """The hourly run re-decides the same thing; do not rewrite the relay."""

    def _run(self, event, hour, level, pump):
        with patch('app.water_logic.get_ssm_param') as mock_ssm, \
             patch('app.sensaphone_auth.check_valid_session'), \
             patch('app.get_sensaphone.system_status') as mock_status, \
             patch('app.set_sensaphone.change_device_output') as mock_set, \
             patch.object(tank_app.water_logic, 'DRY_RUN', False), \
             patch.object(tank_app.water_logic, 'get_pacific_time') as mock_time:
            mock_ssm.side_effect = lambda Name, default_value=None: '23.3' \
                if Name == 'shutoff_level_88k' else '22.8'
            mock_status.return_value = _status(level=f'{level} Ft', pump=pump)
            mock_set.return_value = {'result': {'success': True}}
            mock_time.return_value = datetime(2026, 12, 20, hour, 5,
                                              tzinfo=dateutil.tz.gettz('US/Pacific'))
            result = tank_app.lambda_handler(event, None)
        return result, mock_set

    def test_night_fill_skips_write_when_already_running(self):
        result, mock_set = self._run({'pump': '', 'reason': 'Hourly'}, 22, 21.5, 'On')

        mock_set.assert_not_called()
        self.assertEqual(result['statusCode'], 200)

    def test_9pm_skips_write_when_already_running(self):
        _result, mock_set = self._run({'pump': 'on', 'reason': '9PM'}, 21, 21.5, 'On')

        mock_set.assert_not_called()

    def test_high_limit_skips_write_when_already_stopped(self):
        _result, mock_set = self._run({'pump': '', 'reason': 'Hourly'}, 14, 23.6, 'Off')

        mock_set.assert_not_called()

    def test_still_writes_when_state_differs(self):
        _result, mock_set = self._run({'pump': '', 'reason': 'Hourly'}, 22, 21.5, 'Off')

        mock_set.assert_called_once_with(unittest.mock.ANY, 200, 10, 1)


class TestParseTankLevelInLayer(unittest.TestCase):
    """The tank handler gates on level <= 0, so the sign must survive parsing."""

    def test_negative_reading_keeps_its_sign(self):
        self.assertAlmostEqual(tank_app.water_logic.parse_tank_level('-10.360 Ft'), -10.36)

    def test_normal_readings(self):
        self.assertAlmostEqual(tank_app.water_logic.parse_tank_level('23.423 Ft'), 23.423)
        self.assertAlmostEqual(tank_app.water_logic.parse_tank_level('24 Ft'), 24.0)


class TestSessionRecovery(unittest.TestCase):
    """A rejected session must be recoverable on the relay write too."""

    def test_both_api_calls_go_through_with_session(self):
        used = []

        def passthrough(call, *args, **kwargs):
            used.append(call)
            return call({'acctid': 1, 'session': 's'}, *args, **kwargs)

        with patch('app.water_logic.get_ssm_param') as mock_ssm, \
             patch('app.sensaphone_auth.with_session', side_effect=passthrough), \
             patch('app.get_sensaphone.system_status',
                   return_value=_status(level='25.0 Ft', pump='On')), \
             patch('app.set_sensaphone.change_device_output') as mock_set, \
             patch.object(tank_app.water_logic, 'DRY_RUN', False):
            mock_ssm.side_effect = lambda Name, default_value=None: '23.3' \
                if Name == 'shutoff_level_88k' else '22.8'
            mock_set.return_value = {'result': {'success': True}}
            tank_app.lambda_handler({'pump': '', 'reason': 'Hourly'}, None)

        # Named rather than compared: the patched attribute is restored once the
        # block exits, but the mock names survive in the call log.
        self.assertEqual([call._mock_name for call in used],
                         ['system_status', 'change_device_output'])


class TestDiscoveryMiss(unittest.TestCase):
    """A 404 is a normal-looking result: it has to emit a metric to page."""

    def _run(self, devices):
        with patch('app.water_logic.get_ssm_param') as mock_ssm, \
             patch('app.sensaphone_auth.check_valid_session'), \
             patch('app.get_sensaphone.system_status', return_value=devices), \
             patch('app.set_sensaphone.change_device_output') as mock_set, \
             patch.object(tank_app, 'emit_metric') as mock_metric, \
             patch.object(tank_app.water_logic, 'DRY_RUN', False):
            mock_ssm.side_effect = lambda Name, default_value=None: '23.3' \
                if Name == 'shutoff_level_88k' else '22.8'
            mock_set.return_value = {'result': {'success': True}}
            result = tank_app.lambda_handler({'pump': '', 'reason': 'Hourly'}, None)
        return result, mock_set, mock_metric

    def test_missing_device(self):
        result, mock_set, mock_metric = self._run(
            [d for d in _status() if d['name'] != '88kTank'])

        self.assertEqual(result['statusCode'], 404)
        mock_set.assert_not_called()
        mock_metric.assert_called_once_with('DiscoveryMiss')

    def test_missing_pump_zone(self):
        devices = _status()
        devices[0]['zone'] = []
        result, mock_set, mock_metric = self._run(devices)

        self.assertEqual(result['statusCode'], 404)
        mock_set.assert_not_called()
        mock_metric.assert_called_once_with('DiscoveryMiss')

    def test_missing_level_zone(self):
        devices = _status()
        devices[1]['zone'] = []
        result, mock_set, mock_metric = self._run(devices)

        self.assertEqual(result['statusCode'], 404)
        mock_set.assert_not_called()
        mock_metric.assert_called_once_with('DiscoveryMiss')


if __name__ == '__main__':
    unittest.main()

