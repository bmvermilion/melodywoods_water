from pysensaphone import sensaphone_auth, get_sensaphone, set_sensaphone, water_logic
from pysensaphone.metrics import emit_metric
import logging

# quiet boto3 message
logging.getLogger("boto3").setLevel(logging.WARNING)
logging.getLogger("botocore").setLevel(logging.WARNING)

logger = logging.getLogger()
logger.setLevel(logging.INFO)

def set_pump_output(device_id, zone_id, value, reason, current_value=None):
    """Writes the 88k Pump relay, skipping no-op writes and honouring DRY_RUN.

    The hourly run re-decides the night window every hour, so a write only
    happens on a real state change (as supply.change_pump() already does).
    Under DRY_RUN the intent is logged and a synthetic success returned.
    """
    desired = 'on' if value else 'off'
    if str(current_value or '').strip().lower() == desired:
        logger.info(f"Output already {desired}; skipping write ({reason})")
        return {'result': {'success': True}, 'skipped': True}

    if water_logic.DRY_RUN:
        logger.info(f"DRY RUN: Would have set Device {device_id} Zone {zone_id} "
                    f"to {value} ({reason})")
        return {'result': {'success': True}, 'dry_run': True}
    return sensaphone_auth.with_session(
        set_sensaphone.change_device_output, device_id, zone_id, value)


def lambda_handler(event, context):
    # Initialization. with_session logs in again once if the server rejects the
    # cached session, so a revoked session cannot leave the pump uncontrolled.
    devices = sensaphone_auth.with_session(get_sensaphone.system_status)
    current_time = water_logic.get_pacific_time()

    # Load Dynamic Thresholds
    shutoff_level = float(water_logic.get_ssm_param('shutoff_level_88k', default_value=23.3))
    shutoff_noon_level = float(water_logic.get_ssm_param('shutoff_noon_level_88k', default_value=22.8))

    # Locate Devices
    tp_device = water_logic.find_device(devices, 'TreatmentPlant')
    tank_device = water_logic.find_device(devices, '88kTank')

    # A 404 is a normal-looking result, so it pages nobody on its own: a renamed
    # device or zone would stop the pump being controlled and look healthy.
    if not tp_device or not tank_device:
        emit_metric('DiscoveryMiss')
        return water_logic.format_lambda_result(404, "Device Discovery Failure", "TP or Tank device not found", None, devices, event)

    # TP Data
    pump_zone = water_logic.find_zone(tp_device, '88k Pump')
    if not pump_zone:
        emit_metric('DiscoveryMiss')
        return water_logic.format_lambda_result(404, "Zone Discovery Failure", "88k Pump zone not found on TreatmentPlant", None, devices, event)
    device_id = tp_device['device_id']
    zone_id = pump_zone['zone_id']
    tp_power = str(tp_device['power_value']).strip().lower()

    # Tank Data
    level_zone = water_logic.find_zone(tank_device, '88k Level')
    if not level_zone:
        emit_metric('DiscoveryMiss')
        return water_logic.format_lambda_result(404, "Zone Discovery Failure", "88k Level zone not found on 88kTank", None, devices, event)
    tank_power = str(tank_device['power_value']).strip().lower()
    level_88k = water_logic.parse_tank_level(level_zone['value'])

    data = None

    # Only the pump site's power gates the pump; the 88k's own AC does not. The
    # tank runs on battery/UPS, so while it is online and reporting a level the
    # measurement is live even if utility power is out. Log it and carry on.
    if tank_power != 'on':
        ac_zone = water_logic.find_zone(tank_device, 'A/C Pwr')
        logger.warning("88kTank reports no utility power (power=%s, A/C Pwr=%s); "
                       "level is live, continuing", tank_power,
                       ac_zone['value'] if ac_zone else 'unknown')

    # An offline sentinel keeps returning its last known values: is_online goes
    # false, but power_value stays "On" and the level and A/C voltage freeze
    # (2026-12-14: 22.886 Ft reported while the real level passed 24 Ft).
    if not tp_device['is_online']:
        msg = f'TreatmentPlant offline (last power {tp_power}); refusing to actuate 88k Pump'
        logger.critical(msg)
        emit_metric('RefusedActuation')
        return water_logic.format_lambda_result(503, "88k Pump Control", msg, None, devices, event)

    # A level that is offline or non-positive cannot be trusted: 0 reads come
    # from a dead 4-20mA loop, so treat them as a sensor fault for a person to
    # inspect -- never as an empty tank.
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
        emit_metric('RefusedActuation')
        if str(pump_zone['value']).lower() == 'on':
            data = set_pump_output(device_id, zone_id, 0,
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
        # Scheduled ON. Do not start a tank already at/above the high limit.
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
            # Night fill, 21:00-07:59. Evaluated hourly too, so a blocked 9 PM
            # attempt recovers the same night. Gated below the noon level so a
            # high-limit shutoff cannot start an hourly on/off cycle.
            pump_value = 1
            msg = f'88k Night Fill {level_88k} (below {shutoff_noon_level} Ft)'

    # Execution with Power Safety. Anything that is not "on" is treated as a
    # power failure, so an unexpected value cannot silently discard a decision:
    # a high-limit shutoff has to happen, and a start must not be attempted.
    status_code = 200

    if tp_power == "on" and pump_value is not None:
        data = set_pump_output(device_id, zone_id, pump_value, msg, pump_zone['value'])
    elif tp_power != "on":
        msg = f'Power Out - TreatmentPlant {tp_power!r}. Shutting off for safety.'
        data = set_pump_output(device_id, zone_id, 0, 'power out', pump_zone['value'])
        status_code = 503

    return water_logic.format_lambda_result(status_code, "88k Pump Control", msg, data, devices, event)
