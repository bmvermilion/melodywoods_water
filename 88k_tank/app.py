from pysensaphone import sensaphone_auth, get_sensaphone, set_sensaphone, water_logic
import logging

# quiet boto3 message
logging.getLogger("boto3").setLevel(logging.WARNING)
logging.getLogger("botocore").setLevel(logging.WARNING)

logger = logging.getLogger()
logger.setLevel(logging.INFO)

# A/C Pwr is a 4-20mA reading of the tank site's AC voltage (~117-122 V).
# Below this it is either on battery backup or the loop has failed.
MIN_AC_VOLTS = 90


def parse_voltage(value):
    """Returns a float from a 4-20mA voltage reading, or None if unusable."""
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        return None


def set_pump_output(creds, device_id, zone_id, value, reason, current_value=None):
    """Writes the 88k Pump relay, skipping no-op writes and honouring DRY_RUN.

    The hourly run re-evaluates the night window every hour, so without the
    "already in the desired state" check the relay is rewritten each hour while
    the pump is already running (and again after a high-limit shutoff).
    supply.change_pump() short-circuits the same way.

    A dry-run deployment promises no Sensaphone writes at all -- safety paths
    included -- so the intent is logged and a synthetic success is returned.
    """
    desired = 'on' if value else 'off'
    if str(current_value or '').strip().lower() == desired:
        logger.info(f"Output already {desired}; skipping write ({reason})")
        return {'result': {'success': True}, 'skipped': True}

    if water_logic.DRY_RUN:
        logger.info(f"DRY RUN: Would have set Device {device_id} Zone {zone_id} "
                    f"to {value} ({reason})")
        return {'result': {'success': True}, 'dry_run': True}
    return set_sensaphone.change_device_output(creds, device_id, zone_id, value)


def lambda_handler(event, context):
    # Initialization
    creds = sensaphone_auth.check_valid_session()
    devices = get_sensaphone.system_status(creds)
    current_time = water_logic.get_pacific_time()

    # Load Dynamic Thresholds
    shutoff_level = float(water_logic.get_ssm_param('shutoff_level_88k', default_value=23.3))
    shutoff_noon_level = float(water_logic.get_ssm_param('shutoff_noon_level_88k', default_value=22.8))

    # Locate Devices
    tp_device = water_logic.find_device(devices, 'TreatmentPlant')
    tank_device = water_logic.find_device(devices, '88kTank')

    if not tp_device or not tank_device:
        return water_logic.format_lambda_result(404, "Device Discovery Failure", "TP or Tank device not found", None, devices, event)

    # TP Data
    pump_zone = water_logic.find_zone(tp_device, '88k Pump')
    if not pump_zone:
        return water_logic.format_lambda_result(404, "Zone Discovery Failure", "88k Pump zone not found on TreatmentPlant", None, devices, event)
    device_id = tp_device['device_id']
    zone_id = pump_zone['zone_id']
    tp_power = tp_device['power_value']

    # Tank Data
    level_zone = water_logic.find_zone(tank_device, '88k Level')
    if not level_zone:
        return water_logic.format_lambda_result(404, "Zone Discovery Failure", "88k Level zone not found on 88kTank", None, devices, event)
    tank_power = tank_device['power_value']
    level_88k = water_logic.parse_tank_level(level_zone['value'])

    ac_zone = water_logic.find_zone(tank_device, 'A/C Pwr')
    tank_ac = parse_voltage(ac_zone['value']) if ac_zone else None
    if tank_ac is not None and tank_ac <= 0:
        tank_ac = None  # sensor gap, not a measurement
    tank_has_ac = tank_ac is None or tank_ac >= MIN_AC_VOLTS

    data = None

    # Freshness guards. An offline sentinel keeps returning its last known
    # values: is_online flips to false, but power_value stays "On" and the A/C
    # voltage and tank level freeze. On 2026-12-14 the 88kTank lost only its
    # internet connection; the API kept reporting 22.886 Ft while the real
    # level climbed past 24 Ft, and the 9PM job pumped ~3,000 Gal into it.
    if not tp_device['is_online']:
        msg = f'TreatmentPlant offline (last power {tp_power}); refusing to actuate 88k Pump'
        logger.critical(msg)
        return water_logic.format_lambda_result(503, "88k Pump Control", msg, None, devices, event)

    # Without a live sentinel the level is whatever it last reported. A level
    # that is offline, or not a positive depth, must never start the 5hp pump.
    # A reading of 0 or below is a sensor fault (a dead 4-20mA loop), not an
    # empty tank: the site is left for someone to inspect and run manually.
    blocked = None
    if not tank_device['is_online']:
        blocked = (f'88kTank offline: level unknown (last {level_88k} Ft, '
                   f'last power {tank_power})')
    elif level_88k <= 0:
        blocked = (f'88kTank level reading invalid ({level_zone["value"]!r}): '
                   f'assumed sensor fault')

    if blocked:
        msg = f'{blocked}. Refusing to run the 5hp pump; inspect and operate manually.'
        logger.critical(msg)
        if str(pump_zone['value']).lower() == 'on':
            data = set_pump_output(creds, device_id, zone_id, 0,
                                   'no trustworthy level', pump_zone['value'])
            msg += ' Pump was running; requested OFF.'
        return water_logic.format_lambda_result(503, "88k Pump Control", msg, data, devices, event)

    # Logic Engine
    pump_value = None
    msg = "No Output Change Needed"

    if event.get('pump') == 'off':
        pump_value = 0
        msg = "Explicit OFF requested"
    elif event.get('pump') == 'on':
        # Scheduled ON (9PM). Never start on a tank already at/above the high
        # limit: this branch used to ignore the level entirely.
        if current_time.hour == 21:
            if level_88k < shutoff_level:
                pump_value = 1
                msg = "Scheduled 9PM ON triggered"
            else:
                msg = (f'9PM ON skipped: level {level_88k} Ft is at/above '
                       f'high limit {shutoff_level} Ft')
        else:
            msg = f"Currently {current_time.strftime('%I%p %Z')} - Pump will turn on at 9PM"
    else:
        # Autonomous Level Checks
        if level_88k > shutoff_level:
            pump_value = 0
            msg = f'88k Level at High Limit {level_88k}'
        elif level_88k > shutoff_noon_level and (12 <= current_time.hour < 21):
            pump_value = 0
            msg = f'88k Level at Noon High Limit {level_88k}'
        elif level_88k < shutoff_noon_level and (
                current_time.hour >= 21 or current_time.hour <= 7):
            # Night fill window, 21:00-07:59. Evaluating it on the hourly run as
            # well as at 9 PM is the catch-up: the 9 PM schedule is a single
            # attempt per night, so a blocked one (offline sentinel, bad level)
            # would otherwise wait for the next night. Gated below the noon
            # level so a high-limit shutoff cannot start an hourly on/off cycle.
            pump_value = 1
            msg = f'88k Night Fill {level_88k} (below {shutoff_noon_level} Ft)'

    # Execution with Power Safety
    status_code = 200

    if tp_power == "On" and tank_power == "On" and tank_has_ac and pump_value is not None:
        data = set_pump_output(creds, device_id, zone_id, pump_value, msg, pump_zone['value'])
        if not data['result']['success']:
            status_code = data['result']['code']
    elif tp_power == "Off" or tank_power == "Off" or not tank_has_ac:
        ac_desc = f'{tank_ac} V' if tank_ac is not None else 'unknown'
        msg = (f'Power Out - TP {tp_power} - 88k {tank_power} - AC {ac_desc}. '
               f'Shutting off for safety.')
        data = set_pump_output(creds, device_id, zone_id, 0, 'power out', pump_zone['value'])
        status_code = 503

    return water_logic.format_lambda_result(status_code, "88k Pump Control", msg, data, devices, event)
