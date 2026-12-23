from pysensaphone import sensaphone_auth, get_sensaphone, set_sensaphone, water_logic
from pysensaphone.metrics import emit_metric
import logging

# quiet boto3 message
logging.getLogger("boto3").setLevel(logging.WARNING)
logging.getLogger("botocore").setLevel(logging.WARNING)

logger = logging.getLogger()
logger.setLevel(logging.INFO)

# The only chlorine source is the Treatment Plant barrel; Well#3 has none.
CHLORINE_DEVICE = 'TreatmentPlant'
CHLORINE_ZONE = 'TP Chlorine Barrel Level'
# Sensaphone's own low-level alarm point for the barrel. A pump must not be
# started at or below this, so the automation agrees with the alarm instead of
# restarting the well a few tenths of a gallon later.
DEFAULT_CHLORINE_MIN = 0.5


def chlorine_allows_pumping(devices):
    """Whether the Treatment Plant barrel can treat what a pump would push.

    Runs on the ``system_status`` the handler already fetched, so it costs no
    extra API call. Fails closed: a missing device, a missing zone and an
    unreadable level all refuse, because "chlorine unknown" is not "chlorine is
    fine". The minimum is an SSM parameter so it can be changed without a
    deploy.

    Returns (allowed, reason).
    """
    try:
        minimum = float(water_logic.get_ssm_param('chlorine_min_level',
                                                 default_value=DEFAULT_CHLORINE_MIN))
    except (TypeError, ValueError):
        minimum = DEFAULT_CHLORINE_MIN
        logger.error(f'chlorine_min_level is not a number; using {DEFAULT_CHLORINE_MIN}')

    tank = water_logic.find_device(devices, CHLORINE_DEVICE)
    zone = water_logic.find_zone(tank, CHLORINE_ZONE)
    if not zone:
        return False, (f'{CHLORINE_ZONE} not found on {CHLORINE_DEVICE}: chlorine level '
                       f'unknown, refusing to start a pump')

    level = water_logic.parse_tank_level(zone['value'])
    if level <= minimum:
        return False, (f'TP chlorine {zone["value"]!r} is at or below the {minimum:g} Gal '
                       f'minimum: refusing to start a pump')
    return True, ''


def change_pump(event, device_id, zone_id, power, current_pump_value, requested_pump_value,
                device_online=True, chlorine=None):
    """Change a pump output, returning (status_code, message, api_data).

    Skips the write when the requested value already matches, refuses to turn a
    pump ON when the device reports no power or its sentinel is offline -- an
    offline sentinel keeps reporting a stale power_value of "On".

    Turning a pump OFF is never blocked by any of these: off is the compensating
    action and has to stay available when the ON path is refused.

    ``chlorine`` is a callable returning (allowed, reason), consulted only before
    turning a pump ON, so the OFF path pays for neither the SSM read nor the
    lookup.
    """
    data = None
    # Record what was asked for before any early return: the summary is the audit
    # line, and "Change - None" for a skipped change hides the request.
    event['pump'] = requested_pump_value
    turning_on = requested_pump_value.lower() == 'on'

    if requested_pump_value.lower() == str(current_pump_value).lower():
        return 200, 'Requested Pump Value Change Not Required, Value Already Set', None

    if turning_on and power != "On":
        return 409, f'Power is {power}', None

    # An offline sentinel keeps returning its last known power_value ("On"), so
    # a stale power reading is not enough to justify turning a pump on.
    if turning_on and not device_online:
        return 409, 'Device offline: refusing to turn pump on', None

    if turning_on and chlorine is not None:
        allowed, reason = chlorine()
        if not allowed:
            emit_metric('ChlorineBlocked')
            logger.critical(reason)
            return 409, reason, None

    pump_value = 1 if turning_on else 0

    if water_logic.DRY_RUN:
        logger.info(f"DRY RUN: Would have set Device {device_id} Zone {zone_id} to {pump_value}")
        data = {'result': {'success': True}, 'dry_run': True}
    else:
        # A rejected session is retried once inside with_session; anything else
        # raises SensaphoneAPIError and pages rather than returning a shape the
        # caller has to interpret.
        data = sensaphone_auth.with_session(
            set_sensaphone.change_device_output, device_id, zone_id, pump_value)

    return 200, 'Success', data

def lambda_handler(event, context):
    params = {
        'well3': ['well3_on', 'well3_off'], 
        'well5': ['well5_on', 'well5_off'],
        'spring': ['spring_on', 'spring_off']
    }
    
    # Initialization. with_session logs in again once if the server rejects the
    # cached session, so a revoked session cannot leave a shutoff unissued.
    devices = sensaphone_auth.with_session(get_sensaphone.system_status)
    current_time = water_logic.get_pacific_time()

    # Find target device and zone
    device = water_logic.find_device(devices, event['sentinel_name'])
    zone = water_logic.find_zone(device, event['pump_name'])
    
    if not device or not zone:
        # A 404 is a normal result and pages nobody on its own: a renamed relay,
        # or a pump the sentinel does not have (Well#5), would otherwise look
        # like a healthy run that does nothing.
        emit_metric('DiscoveryMiss')
        logger.critical(f"Target not found: device {event['sentinel_name']!r} "
                        f"zone {event['pump_name']!r}")
        return water_logic.format_lambda_result(404, "Target Not Found", f"Device {event['sentinel_name']} or Zone {event['pump_name']} not found", None, devices, event)

    device_id = device['device_id']
    power = device['power_value']
    device_online = device['is_online']
    zone_id = zone['zone_id']
    current_pump_value = zone['value']

    # Evaluated lazily: only an ON request looks up the chlorine level.
    def chlorine_gate():
        return chlorine_allows_pumping(devices)

    status_code, msg, pdata = 200, "No action taken", None
    reason_type = event['reason']['type'].lower()

    # 1. Scheduled Timer Logic
    if reason_type in params:
        # Defaults based on standard operating documentation
        on_timer = water_logic.get_ssm_param(params[reason_type][0], default_value="21:00")
        off_timer = water_logic.get_ssm_param(params[reason_type][1], default_value="10:00")

        if water_logic.is_within_window(on_timer, current_time):
            status_code, msg, pdata = change_pump(
                event, device_id, zone_id, power, current_pump_value, 'on',
                device_online=device_online, chlorine=chlorine_gate)
        elif water_logic.is_within_window(off_timer, current_time):
            status_code, msg, pdata = change_pump(event, device_id, zone_id, power, current_pump_value, 'off', device_online=device_online)
        else:
            msg = f"{reason_type} - Not time to change pump output"

    # 2. Email/Intermittent Alert Logic
    elif reason_type == 'email_alarm':
        if event['pump'] == 'on':
            # Specific logic for Well #3: only turn on if within the broad daily window
            if event['pump_name'] == '#3 Well Pump':
                well3_on_param = water_logic.get_ssm_param('well3_on', default_value="21:00")
                well3_off_param = water_logic.get_ssm_param('well3_off', default_value="10:00")

                if water_logic.is_within_daily_window(well3_on_param, well3_off_param, current_time):
                    status_code, msg, pdata = change_pump(
                        event, device_id, zone_id, power, current_pump_value, 'on',
                        device_online=device_online, chlorine=chlorine_gate)
                else:
                    # Not an error -- a power restore outside 21:00-10:00 should not
                    # start the well -- but it is rare and worth being able to see,
                    # including the case where an async retry lands after the
                    # window closed and the request is dropped with a 200.
                    emit_metric('AlertOutsideWindow')
                    msg = f"{reason_type} Well#3 - Outside allowed hours"
            else:
                # Default behavior for others is to turn on
                status_code, msg, pdata = change_pump(
                    event, device_id, zone_id, power, current_pump_value, 'on',
                    device_online=device_online, chlorine=chlorine_gate)
        elif event['pump'] == 'off':
            status_code, msg, pdata = change_pump(event, device_id, zone_id, power, current_pump_value, 'off', device_online=device_online)

    # Result Formatting
    summary = (f"{event['sentinel_name']} - {event['pump_name']} "
               f"Change - {event.get('pump') or 'none'}")
    return water_logic.format_lambda_result(status_code, summary, msg, pdata, devices, event)
