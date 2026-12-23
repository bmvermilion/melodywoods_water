import unittest
from unittest.mock import MagicMock, patch
import sys
import os
import json
from datetime import datetime
import dateutil.tz

# Resolve paths relative to this file so the tests work from any cwd.
PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
# Supply handler must win over other lambdas' app.py modules
sys.path.insert(0, os.path.join(PROJECT_ROOT, 'supply'))
# The vendored layer is what gets deployed; fall back to an installed
# pysensaphone package when the layer is absent.
LAYER_DIR = os.path.join(PROJECT_ROOT, 'layers', 'pysensaphone', 'python')
if os.path.isdir(LAYER_DIR):
    sys.path.insert(0, LAYER_DIR)

import app as supply_app

# Do not inherit DRY_RUN from the environment: `make deploy DRY_RUN=true` exports
# it to every recipe, including this one, and the handler then correctly skips the
# write that these tests assert. Tests that want dry run patch it explicitly.
supply_app.water_logic.DRY_RUN = False


def tp_device(chlorine='28.466 Gal', online=True, power='On'):
    """TreatmentPlant, trimmed to the zones this code reads.

    Only the chlorine gate needs it, and it fails closed without it, so every
    test that expects a pump to start has to include it.
    """
    zones = [{'name': '88k Pump', 'zone_id': 79, 'value': 'Off'}]
    if chlorine is not None:
        zones.append({'name': 'TP Chlorine Barrel Level', 'zone_id': 10, 'value': chlorine})
    return {'name': 'TreatmentPlant', 'device_id': 40403, 'is_online': online,
            'power_value': power, 'zone': zones}


def well3_device(current='off', online=True, power='On'):
    return {'name': 'Well#3', 'device_id': 100, 'is_online': online,
            'power_value': power,
            'zone': [{'name': '#3 Well Pump', 'zone_id': 1, 'value': current}]}


class TestSupplyLogic(unittest.TestCase):

    @patch('app.water_logic.get_ssm_param')
    @patch('app.sensaphone_auth.check_valid_session')
    @patch('app.get_sensaphone.system_status')
    @patch('app.set_sensaphone.change_device_output')
    def test_well3_timer_on(self, mock_set, mock_status, mock_auth, mock_ssm):
        """Test Well 3 turns ON if within the 15min window of the 'on' timer"""
        
        # 1. Mock Event (Well 3 timer trigger)
        event = {
            "sentinel_name": "Well#3",
            "pump_name": "#3 Well Pump",
            "pump": "",
            "reason": {"type": "well3"}
        }

        # 2. Mock SSM Timers
        pacific = dateutil.tz.gettz('US/Pacific')
        # Use a fixed reference time
        base_time = datetime(2024, 11, 15, 12, 0, 0, tzinfo=pacific)

        # The window opens at the timer, so the timer has to be at or before
        # now. 11:55 is 5 minutes back -- inside the 15-minute window.
        on_time = "11:55"
        off_time = "14:00"
        
        mock_ssm.side_effect = lambda name, default_value=None: on_time if "on" in name else off_time

        # 3. Mock System Status
        mock_status.return_value = [tp_device(), well3_device()]
        
        mock_set.return_value = {'result': {'success': True}}

        # 4. Run handler with mocked time
        with patch('datetime.datetime') as mock_date:
            mock_date.now.return_value = base_time
            # Keep original datetime behavior for other calls
            mock_date.side_effect = lambda *args, **kw: datetime(*args, **kw)
            mock_date.strptime = datetime.strptime
            
            supply_app.lambda_handler(event, None)

        # 5. Verify the pump was actually turned ON
        mock_set.assert_called_with(unittest.mock.ANY, 100, 1, 1)

    @patch('app.water_logic.get_pacific_time')
    @patch('app.water_logic.get_ssm_param')
    @patch('app.sensaphone_auth.check_valid_session')
    @patch('app.get_sensaphone.system_status')
    @patch('app.set_sensaphone.change_device_output')
    def test_power_out_logic(self, mock_set, mock_status, mock_auth, mock_ssm, mock_time):
        """Test that if power is Off, change_pump is blocked or returns 409"""
        
        event = {
            "sentinel_name": "Well#3",
            "pump_name": "#3 Well Pump",
            "pump": "on", # Email attempt to turn it on
            "reason": {"type": "email_alarm"}
        }

        # Pin an open window so the request reaches the power check
        pacific = dateutil.tz.gettz('US/Pacific')
        mock_time.return_value = datetime(2024, 11, 15, 22, 0, 0, tzinfo=pacific)
        mock_ssm.side_effect = lambda name, default_value=None: "21:00" if "_on" in name else "10:00"

        mock_status.return_value = [{
            'name': 'Well#3',
            'device_id': 100,
            'is_online': True,
            'power_value': 'Off', # POWER IS OUT
            'zone': [{'name': '#3 Well Pump', 'zone_id': 1, 'value': 'off'}]
        }]

        # Run handler
        result = supply_app.lambda_handler(event, None)
        self.assertIn("Power is Off", json.dumps(result, default=str))
        
        # Verify set_sensaphone was NEVER called because power is off
        mock_set.assert_not_called()

    @patch('app.water_logic.get_pacific_time')
    @patch('app.water_logic.get_ssm_param')
    @patch('app.sensaphone_auth.check_valid_session')
    @patch('app.get_sensaphone.system_status')
    @patch('app.set_sensaphone.change_device_output')
    def test_well3_email_alarm_on_within_hours(self, mock_set, mock_status, mock_auth, mock_ssm, mock_time):
        """email_alarm ON for Well#3 inside the allowed daily window turns the pump ON.

        Regression test: this branch previously shipped with broken indentation
        and never ran in production.
        """
        event = {
            "sentinel_name": "Well#3",
            "pump_name": "#3 Well Pump",
            "pump": "on",
            "reason": {"type": "email_alarm"}
        }

        pacific = dateutil.tz.gettz('US/Pacific')
        # 22:00 is inside the 21:00 -> 10:00 allowed window
        mock_time.return_value = datetime(2024, 11, 15, 22, 0, 0, tzinfo=pacific)
        mock_ssm.side_effect = lambda name, default_value=None: "21:00" if "_on" in name else "10:00"

        mock_status.return_value = [tp_device(), well3_device()]
        mock_set.return_value = {'result': {'success': True}}

        supply_app.lambda_handler(event, None)

        mock_set.assert_called_with(unittest.mock.ANY, 100, 1, 1)

    @patch('app.water_logic.get_pacific_time')
    @patch('app.water_logic.get_ssm_param')
    @patch('app.sensaphone_auth.check_valid_session')
    @patch('app.get_sensaphone.system_status')
    @patch('app.set_sensaphone.change_device_output')
    def test_well3_email_alarm_on_outside_hours(self, mock_set, mock_status, mock_auth, mock_ssm, mock_time):
        """email_alarm ON for Well#3 outside the allowed window must NOT touch the pump."""
        event = {
            "sentinel_name": "Well#3",
            "pump_name": "#3 Well Pump",
            "pump": "on",
            "reason": {"type": "email_alarm"}
        }

        pacific = dateutil.tz.gettz('US/Pacific')
        # 15:00 is between 10:00 and 21:00 -> outside allowed hours
        mock_time.return_value = datetime(2024, 11, 15, 15, 0, 0, tzinfo=pacific)
        mock_ssm.side_effect = lambda name, default_value=None: "21:00" if "_on" in name else "10:00"

        mock_status.return_value = [{
            'name': 'Well#3',
            'device_id': 100,
            'is_online': True,
            'power_value': 'On',
            'zone': [{'name': '#3 Well Pump', 'zone_id': 1, 'value': 'off'}]
        }]
        mock_set.return_value = {'result': {'success': True}}

        result = supply_app.lambda_handler(event, None)

        mock_set.assert_not_called()
        self.assertIn("Outside allowed hours", json.dumps(result, default=str))

    @patch('app.water_logic.get_pacific_time')
    @patch('app.water_logic.get_ssm_param')
    @patch('app.sensaphone_auth.check_valid_session')
    @patch('app.get_sensaphone.system_status')
    @patch('app.set_sensaphone.change_device_output')
    def test_well3_email_alarm_respects_minutes(self, mock_set, mock_status, mock_auth, mock_ssm, mock_time):
        """The daily window is minute-aware: 21:15 is NOT inside a 21:30 -> 10:30 window.

        An hour-only comparison would wrongly allow this and turn the pump on.
        """
        event = {
            "sentinel_name": "Well#3",
            "pump_name": "#3 Well Pump",
            "pump": "on",
            "reason": {"type": "email_alarm"}
        }

        pacific = dateutil.tz.gettz('US/Pacific')
        mock_time.return_value = datetime(2024, 11, 15, 21, 15, 0, tzinfo=pacific)
        mock_ssm.side_effect = lambda name, default_value=None: "21:30" if "_on" in name else "10:30"

        mock_status.return_value = [{
            'name': 'Well#3',
            'device_id': 100,
            'is_online': True,
            'power_value': 'On',
            'zone': [{'name': '#3 Well Pump', 'zone_id': 1, 'value': 'off'}]
        }]
        mock_set.return_value = {'result': {'success': True}}

        supply_app.lambda_handler(event, None)

        mock_set.assert_not_called()


class TestDailyWindow(unittest.TestCase):
    """Direct coverage for water_logic.is_within_daily_window."""

    def _at(self, hour, minute):
        return datetime(2024, 11, 15, hour, minute, tzinfo=dateutil.tz.gettz('US/Pacific'))

    def test_inside_after_midnight(self):
        self.assertTrue(supply_app.water_logic.is_within_daily_window("21:00", "10:00", self._at(2, 0)))

    def test_inside_evening(self):
        self.assertTrue(supply_app.water_logic.is_within_daily_window("21:00", "10:00", self._at(22, 0)))

    def test_outside_midday(self):
        self.assertFalse(supply_app.water_logic.is_within_daily_window("21:00", "10:00", self._at(15, 0)))

    def test_minute_precision_before_on(self):
        self.assertFalse(supply_app.water_logic.is_within_daily_window("21:30", "10:30", self._at(21, 15)))

    def test_minute_precision_after_off(self):
        self.assertFalse(supply_app.water_logic.is_within_daily_window("21:30", "10:30", self._at(10, 45)))

    def test_bounds_are_inclusive(self):
        self.assertTrue(supply_app.water_logic.is_within_daily_window("21:30", "10:30", self._at(21, 30)))
        self.assertTrue(supply_app.water_logic.is_within_daily_window("21:30", "10:30", self._at(10, 30)))

    def test_non_wrapping_window(self):
        self.assertTrue(supply_app.water_logic.is_within_daily_window("08:00", "17:00", self._at(12, 0)))
        self.assertFalse(supply_app.water_logic.is_within_daily_window("08:00", "17:00", self._at(18, 0)))

    def test_missing_bounds(self):
        self.assertFalse(supply_app.water_logic.is_within_daily_window(None, "10:00", self._at(12, 0)))

    def test_invalid_bounds(self):
        self.assertFalse(supply_app.water_logic.is_within_daily_window("nope", "10:00", self._at(12, 0)))


class TestStaleDeviceGuards(unittest.TestCase):
    """An offline sentinel keeps reporting power_value="On"; never trust it."""

    def _run(self, requested, current='off', online=False):
        event = {
            'sentinel_name': 'Well#3',
            'pump_name': '#3 Well Pump',
            'pump': requested,
            'reason': {'type': 'email_alarm'},
        }
        with patch('app.water_logic.get_ssm_param', return_value='00:00'), \
             patch('app.water_logic.is_within_daily_window', return_value=True), \
             patch('app.sensaphone_auth.check_valid_session'), \
             patch('app.get_sensaphone.system_status') as mock_status, \
             patch('app.set_sensaphone.change_device_output') as mock_set:
            mock_status.return_value = [tp_device(), well3_device(current, online)]
            mock_set.return_value = {'result': {'success': True}}
            result = supply_app.lambda_handler(event, None)
        return result, mock_set

    def test_offline_device_is_not_turned_on(self):
        result, mock_set = self._run('on', current='off', online=False)

        mock_set.assert_not_called()
        self.assertEqual(result['statusCode'], 409)
        self.assertIn('offline', result['body']['msg'])

    def test_offline_device_is_still_turned_off(self):
        """Turning off is the safe direction and must not be blocked."""
        result, mock_set = self._run('off', current='on', online=False)

        mock_set.assert_called_once_with(unittest.mock.ANY, 100, 1, 0)
        self.assertEqual(result['statusCode'], 200)

    def test_online_device_turns_on(self):
        result, mock_set = self._run('on', current='off', online=True)

        mock_set.assert_called_once_with(unittest.mock.ANY, 100, 1, 1)
        self.assertEqual(result['statusCode'], 200)


class TestChlorineGate(unittest.TestCase):
    """A pump must not be started on an empty chlorine barrel at the TP.

    Chlorine is dosed only at the Treatment Plant, so that barrel gates every
    pump; Well#3 has no chlorine sensor of its own. The gate exists because a
    power-restore or the daily timer would otherwise restart a well that had
    been stopped for low chlorine.
    """

    def _run(self, requested='on', chlorine='28.466 Gal', current='off', power='On',
             zone_present=True, min_level=None):
        event = {'sentinel_name': 'Well#3', 'pump_name': '#3 Well Pump',
                 'pump': requested, 'reason': {'type': 'email_alarm'}}
        timers = {'well3_on': '21:00', 'well3_off': '10:00'}
        if min_level is not None:
            timers['chlorine_min_level'] = min_level

        def ssm(name, default_value=None):
            return timers.get(name, default_value)

        tp = tp_device(chlorine=chlorine if zone_present else None)
        with patch('app.water_logic.get_ssm_param', side_effect=ssm), \
             patch('app.water_logic.is_within_daily_window', return_value=True), \
             patch('app.sensaphone_auth.check_valid_session'), \
             patch('app.get_sensaphone.system_status',
                   return_value=[tp, well3_device(current, power=power)]), \
             patch('app.set_sensaphone.change_device_output') as mock_set, \
             patch('app.emit_metric') as mock_metric:
            mock_set.return_value = {'result': {'success': True}}
            result = supply_app.lambda_handler(event, None)
        return result, mock_set, mock_metric

    def test_healthy_barrel_allows_the_start(self):
        result, mock_set, mock_metric = self._run(chlorine='28.466 Gal')

        mock_set.assert_called_once_with(unittest.mock.ANY, 100, 1, 1)
        self.assertEqual(result['statusCode'], 200)
        mock_metric.assert_not_called()

    def test_empty_barrel_blocks_the_start(self):
        result, mock_set, mock_metric = self._run(chlorine='0 Gal')

        mock_set.assert_not_called()
        self.assertEqual(result['statusCode'], 409)
        self.assertIn('chlorine', result['body']['msg'])
        mock_metric.assert_called_once_with('ChlorineBlocked')

    def test_alarm_point_blocks_the_start(self):
        """0.5 Gal is Sensaphone's own low-level alarm: do not restart there."""
        _r, mock_set, _m = self._run(chlorine='0.5 Gal')
        mock_set.assert_not_called()

    def test_just_above_the_minimum_allows_the_start(self):
        _r, mock_set, _m = self._run(chlorine='0.6 Gal')
        mock_set.assert_called_once()

    def test_negative_reading_blocks_the_start(self):
        """A dropped 4-20mA loop reads negative; that is not a full barrel."""
        _r, mock_set, _m = self._run(chlorine='-0.5 Gal')
        mock_set.assert_not_called()

    def test_unparseable_reading_blocks_the_start(self):
        _r, mock_set, _m = self._run(chlorine='Offline')
        mock_set.assert_not_called()

    def test_missing_zone_blocks_the_start(self):
        result, mock_set, mock_metric = self._run(zone_present=False)

        mock_set.assert_not_called()
        self.assertEqual(result['statusCode'], 409)
        self.assertIn('TP Chlorine Barrel Level', result['body']['msg'])
        mock_metric.assert_called_once_with('ChlorineBlocked')

    def test_empty_barrel_does_not_block_the_off_command(self):
        """The compensating OFF stays available whatever the chlorine reads."""
        _r, mock_set, mock_metric = self._run(requested='off', current='on',
                                              chlorine='0 Gal')

        mock_set.assert_called_once_with(unittest.mock.ANY, 100, 1, 0)
        mock_metric.assert_not_called()

    def test_ssm_minimum_overrides_the_default(self):
        _r, mock_set, _m = self._run(chlorine='2.0 Gal', min_level='3')
        mock_set.assert_not_called()

    def test_non_numeric_minimum_falls_back_to_the_default(self):
        _r, mock_set, _m = self._run(chlorine='2.0 Gal', min_level='0.5 Gal')
        mock_set.assert_called_once()


class TestDiscoveryMiss(unittest.TestCase):
    """A pump the sentinel does not have must page, not just log a 404.

    Well#5 has no output zone (it reports meters, level, pump current and
    temperature only), so an enabled well5-timer would return 404 on every run.
    """

    def test_well5_has_no_relay_so_it_emits_a_metric(self):
        event = {'sentinel_name': 'Well#5', 'pump_name': '#5 Well Pump',
                 'pump': '', 'reason': {'type': 'well5'}}
        well5 = {'name': 'Well#5', 'device_id': 60145, 'is_online': True,
                 'power_value': 'On',
                 'zone': [{'name': '#5 Meter', 'zone_id': 3, 'value': '128370.46 Gal'}]}
        with patch('app.water_logic.get_ssm_param', return_value='21:00'), \
             patch('app.sensaphone_auth.check_valid_session'), \
             patch('app.get_sensaphone.system_status', return_value=[tp_device(), well5]), \
             patch('app.set_sensaphone.change_device_output') as mock_set, \
             patch('app.emit_metric') as mock_metric:
            result = supply_app.lambda_handler(event, None)

        self.assertEqual(result['statusCode'], 404)
        mock_set.assert_not_called()
        mock_metric.assert_called_once_with('DiscoveryMiss')


class TestCompensatingOff(unittest.TestCase):
    """A pump OFF must never be blocked by the gates that guard ON."""

    def _run(self, power, requested, current='on', online=True):
        event = {'sentinel_name': 'Well#3', 'pump_name': '#3 Well Pump',
                 'pump': requested, 'reason': {'type': 'email_alarm'}}
        with patch('app.water_logic.get_ssm_param', return_value='21:00'), \
             patch('app.water_logic.is_within_daily_window', return_value=True), \
             patch('app.sensaphone_auth.check_valid_session'), \
             patch('app.get_sensaphone.system_status',
                   return_value=[tp_device(), well3_device(current, online, power)]), \
             patch('app.set_sensaphone.change_device_output') as mock_set:
            mock_set.return_value = {'result': {'success': True}}
            result = supply_app.lambda_handler(event, None)
        return result, mock_set

    def test_power_out_still_allows_turning_the_pump_off(self):
        """No power at the well is the moment its relay most needs clearing."""
        result, mock_set = self._run(power='Off', requested='off')

        mock_set.assert_called_once_with(unittest.mock.ANY, 100, 1, 0)
        self.assertEqual(result['statusCode'], 200)

    def test_power_out_still_refuses_to_turn_the_pump_on(self):
        result, mock_set = self._run(power='Off', requested='on', current='off')

        mock_set.assert_not_called()
        self.assertEqual(result['statusCode'], 409)
        self.assertIn('Power is Off', json.dumps(result, default=str))



class TestSessionRecovery(unittest.TestCase):
    """A rejected session must be recoverable on the write, not just the read.

    with_session is what retries after a re-login. Calling change_device_output
    directly would fail the shutoff and then fail again on every retry, because
    the cache it reads is the one being rejected.
    """

    def test_both_api_calls_go_through_with_session(self):
        used = []

        def passthrough(call, *args, **kwargs):
            used.append(call)
            return call({'acctid': 1, 'session': 's'}, *args, **kwargs)

        event = {'sentinel_name': 'Well#3', 'pump_name': '#3 Well Pump',
                 'pump': 'off', 'reason': {'type': 'email_alarm'}}
        with patch('app.water_logic.get_ssm_param', return_value='21:00'), \
             patch('app.sensaphone_auth.with_session', side_effect=passthrough), \
             patch('app.get_sensaphone.system_status',
                   return_value=[tp_device(), well3_device('on')]), \
             patch('app.set_sensaphone.change_device_output') as mock_set:
            mock_set.return_value = {'result': {'success': True}}
            supply_app.lambda_handler(event, None)

        # Named rather than compared: the patched attribute is restored once the
        # block exits, but the mock names survive in the call log.
        self.assertEqual([call._mock_name for call in used],
                         ['system_status', 'change_device_output'])


class TestAlertOutsideWindow(unittest.TestCase):
    """An email-triggered ON refused for being outside the window is measurable.

    The refusal is correct behaviour, so it must not page -- but it is the case
    where a retried async invocation quietly drops an alert, and nothing else
    records it.
    """

    def _run(self, reason_type='email_alarm'):
        event = {'sentinel_name': 'Well#3', 'pump_name': '#3 Well Pump',
                 'pump': 'on', 'reason': {'type': reason_type}}
        with patch('app.water_logic.get_ssm_param',
                   side_effect=lambda n, default_value=None: '21:00' if '_on' in n else '10:00'), \
             patch('app.sensaphone_auth.with_session',
                   side_effect=lambda call, *a, **k: call({}, *a, **k)), \
             patch('app.get_sensaphone.system_status',
                   return_value=[tp_device(), well3_device('off')]), \
             patch('app.set_sensaphone.change_device_output') as mock_set, \
             patch('app.emit_metric') as mock_metric:
            # 15:00 is outside 21:00 -> 10:00
            with patch('app.water_logic.get_pacific_time',
                       return_value=datetime(2024, 11, 15, 15, 0,
                                             tzinfo=dateutil.tz.gettz('US/Pacific'))):
                result = supply_app.lambda_handler(event, None)
        return result, mock_set, mock_metric

    def test_refused_alert_on_is_measured_not_paged(self):
        result, mock_set, mock_metric = self._run()

        mock_set.assert_not_called()
        self.assertIn('Outside allowed hours', result['body']['msg'])
        mock_metric.assert_called_once_with('AlertOutsideWindow')

    def test_it_is_not_emitted_for_the_scheduled_path(self):
        """The timer says "not time" 96 times a day; that is not a signal."""
        event = {'sentinel_name': 'Well#3', 'pump_name': '#3 Well Pump',
                 'pump': '', 'reason': {'type': 'well3'}}
        with patch('app.water_logic.get_ssm_param',
                   side_effect=lambda n, default_value=None: '21:00' if '_on' in n else '10:00'), \
             patch('app.sensaphone_auth.with_session',
                   side_effect=lambda call, *a, **k: call({}, *a, **k)), \
             patch('app.get_sensaphone.system_status',
                   return_value=[tp_device(), well3_device('off')]), \
             patch('app.set_sensaphone.change_device_output'), \
             patch('app.emit_metric') as mock_metric:
            with patch('app.water_logic.get_pacific_time',
                       return_value=datetime(2024, 11, 15, 15, 0,
                                             tzinfo=dateutil.tz.gettz('US/Pacific'))):
                supply_app.lambda_handler(event, None)

        mock_metric.assert_not_called()

class TestAuditSummary(unittest.TestCase):
    """The summary is the audit line for a run that changed nothing."""

    def test_skipped_change_still_reports_the_request(self):
        event = {'sentinel_name': 'Well#3', 'pump_name': '#3 Well Pump',
                 'pump': 'off', 'reason': {'type': 'email_alarm'}}
        with patch('app.water_logic.get_ssm_param', return_value='21:00'), \
             patch('app.sensaphone_auth.with_session',
                   side_effect=lambda call, *a, **k: call({}, *a, **k)), \
             patch('app.get_sensaphone.system_status',
                   return_value=[tp_device(), well3_device('off')]), \
             patch('app.set_sensaphone.change_device_output') as mock_set:
            result = supply_app.lambda_handler(event, None)

        mock_set.assert_not_called()          # already off
        self.assertEqual(result['body']['summary'], 'Well#3 - #3 Well Pump Change - off')

    def test_no_decision_reports_none(self):
        """Outside both windows the run decided nothing, and says so."""
        event = {'sentinel_name': 'Well#3', 'pump_name': '#3 Well Pump',
                 'pump': '', 'reason': {'type': 'well3'}}
        with patch('app.water_logic.get_ssm_param',
                   side_effect=lambda n, default_value=None: '21:00' if '_on' in n else '10:00'), \
             patch('app.water_logic.get_pacific_time',
                   return_value=datetime(2024, 11, 15, 15, 0,
                                         tzinfo=dateutil.tz.gettz('US/Pacific'))), \
             patch('app.sensaphone_auth.with_session',
                   side_effect=lambda call, *a, **k: call({}, *a, **k)), \
             patch('app.get_sensaphone.system_status',
                   return_value=[tp_device(), well3_device('off')]), \
             patch('app.set_sensaphone.change_device_output'):
            result = supply_app.lambda_handler(event, None)

        self.assertEqual(result['body']['summary'], 'Well#3 - #3 Well Pump Change - none')


if __name__ == '__main__':
    unittest.main()


