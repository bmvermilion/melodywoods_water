"""Canary for the automation itself, not for the water system.

Answers one question on a schedule: can this stack still read Sensaphone and
still understand a Sensaphone alert? Every other alarm in the template watches
for errors, but the dangerous failures here are silent ones that return HTTP 200:

- login "succeeds" into an unusable session,
- the device list arrives without the names the logic depends on,
- the email parser stops matching, so alerts become "No action required".

Device power and online state are deliberately ignored. An offline sentinel is
already alarmed by Sensaphone and is handled by the tank/supply logic; alerting
on it again would just duplicate that.
"""

from pysensaphone import sensaphone_auth, get_sensaphone, water_logic
from pysensaphone.email_parser import SensaphoneEmailParser
import boto3
import logging
import re

logging.getLogger("boto3").setLevel(logging.WARNING)
logging.getLogger("botocore").setLevel(logging.WARNING)

logger = logging.getLogger()
logger.setLevel(logging.INFO)

# Names the tank and supply logic looks up by string; a rename breaks them.
REQUIRED_DEVICES = ('TreatmentPlant', '88kTank', 'Well#3', 'Well#5')

METRIC_NAMESPACE = 'MelodyWoodsHealth'
METRIC_NAME = 'CanarySuccess'

# Known-good alert bodies. If the parser stops understanding these, real alerts
# are being dropped while every run still returns 200.
SAMPLE_CHLORINE = (
    "From:\n"
    "TreatmentPlant\n"
    "Melody Treatment Plant\n"
    "\n"
    "Low level alarm 0.5 Gal. Chlorine Barrel Level\n"
)

SAMPLE_POWER_OFF = (
    "From:\n"
    "TreatmentPlant\n"
    "Melody Treatment Plant\n"
    "\n"
    "The power is OFF. Alarm occurred at 1:00:00 AM.\n"
)


def check_devices(devices):
    """Failures found in the device list. Ignores online/power state."""
    problems = []
    names = {d['name'] for d in devices}
    missing = [name for name in REQUIRED_DEVICES if name not in names]

    if missing:
        problems.append(f"device(s) missing from system_status: {missing}")
        return problems

    tank = water_logic.find_device(devices, '88kTank')
    level_zone = water_logic.find_zone(tank, '88k Level')
    if not level_zone:
        problems.append("88kTank has no '88k Level' zone")
    elif not re.search(r'-?\d+(?:\.\d+)?', str(level_zone['value'])):
        # parse_tank_level falls back to 0.0 for garbage, so check the raw text.
        problems.append(f"'88k Level' has no numeric reading: {level_zone['value']!r}")

    return problems


def check_parser():
    """Failures found in the email parser."""
    problems = []

    chlorine = SensaphoneEmailParser(SAMPLE_CHLORINE)
    if chlorine.get_sentinel_name() != 'TreatmentPlant':
        problems.append(f"parser sentinel: {chlorine.get_sentinel_name()!r}")
    if chlorine.find_chlorine_alarm() != 0.5:
        problems.append(f"parser chlorine level: {chlorine.find_chlorine_alarm()!r}")

    power = SensaphoneEmailParser(SAMPLE_POWER_OFF)
    if power.get_power_status() != 'OFF':
        problems.append(f"parser power status: {power.get_power_status()!r}")

    return problems


def check(devices):
    """All canary failures as a list of strings."""
    return check_devices(devices) + check_parser()


def publish(success):
    boto3.client('cloudwatch').put_metric_data(
        Namespace=METRIC_NAMESPACE,
        MetricData=[{'MetricName': METRIC_NAME, 'Value': 1 if success else 0,
                     'Unit': 'Count'}])


def lambda_handler(event, context):
    devices = get_sensaphone.system_status(sensaphone_auth.check_valid_session())
    problems = check(devices)

    if problems:
        logger.critical("Canary failed: %s", "; ".join(problems))
        publish(False)
        return {'statusCode': 500, 'body': problems}

    logger.info("Canary passed: %d devices, parser OK", len(devices))
    publish(True)
    return {'statusCode': 200, 'body': 'ok'}
