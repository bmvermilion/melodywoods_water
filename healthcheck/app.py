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
import os
import re

logging.getLogger("boto3").setLevel(logging.WARNING)
logging.getLogger("botocore").setLevel(logging.WARNING)

logger = logging.getLogger()
logger.setLevel(logging.INFO)

# Names the tank and supply logic looks up by string; a rename breaks them.
REQUIRED_DEVICES = ('TreatmentPlant', '88kTank', 'Well#3', 'Well#5')

# Zones the handlers look up by exact name. A rename does not raise: supply and
# tank88k return a 404 result, which is a normal response and pages nobody. The
# pump relays and the chlorine interlock therefore have to be asserted here.
# Well#5 has no output zone at all -- it is monitored, not controlled.
REQUIRED_ZONES = {
    'TreatmentPlant': ('88k Pump', 'TP Chlorine Barrel Level'),
    'Well#3': ('#3 Well Pump',),
    '88kTank': ('88k Level',),
}

METRIC_NAMESPACE = 'MelodyWoodsHealth'
METRIC_NAME = 'CanarySuccess'

# Known-good alert bodies. If the parser stops understanding these, real alerts
# are being dropped while every run still returns 200.
#
# The wording and punctuation below are verbatim from real Sensaphone alerts
# captured 2026-12-17. Only the zone name in the chlorine sample is inferred: the
# captured ones were all 88k Level, so "Zone 10: TP Chlorine Barrel Level" is
# substituted into the observed sentence.
SAMPLE_CHLORINE = (
    "From:\n"
    "TreatmentPlant\n"
    "Melody Treatment Plant\n"
    "\n"
    "Low level alarm detected on Zone 10: TP Chlorine Barrel Level. "
    "Alarm occurred on 12/17/2026 09:46:16 PST. It is now 0.4 Gal. "
    "Level crossed limit of 0.5.\n"
)

# Not yet observed: no real power alert has arrived since this was written. Kept
# so the canary still fails if the phrasing drifts, but replace it with a verbatim
# alert the next time one arrives.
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

    for device_name, zone_names in REQUIRED_ZONES.items():
        device = water_logic.find_device(devices, device_name)
        for zone_name in zone_names:
            if not water_logic.find_zone(device, zone_name):
                problems.append(f"{device_name} has no {zone_name!r} zone")

    tank = water_logic.find_device(devices, '88kTank')
    level_zone = water_logic.find_zone(tank, '88k Level')
    if level_zone and not re.search(r'-?\d+(?:\.\d+)?', str(level_zone['value'])):
        # parse_tank_level falls back to 0.0 for garbage, so check the raw text.
        problems.append(f"'88k Level' has no numeric reading: {level_zone['value']!r}")

    return problems


def check_parser():
    """Failures found in the email parser."""
    problems = []

    chlorine = SensaphoneEmailParser(SAMPLE_CHLORINE)
    if chlorine.get_sentinel_name() != 'TreatmentPlant':
        problems.append(f"parser sentinel: {chlorine.get_sentinel_name()!r}")
    if chlorine.find_chlorine_alarm() != 0.4:
        problems.append(f"parser chlorine level: {chlorine.find_chlorine_alarm()!r}")

    power = SensaphoneEmailParser(SAMPLE_POWER_OFF)
    if power.get_power_status() != 'OFF':
        problems.append(f"parser power status: {power.get_power_status()!r}")

    return problems


def check_email_plumbing(rules, bucket, function_arn, bucket_policy):
    """Failures in the SES -> S3 -> Lambda wiring.

    The parser can be perfect and still never run if the receipt rule drifts:
    disabled, missing its S3 action, saving to the wrong bucket, or its bucket
    policy no longer allowing SES to write.
    """
    problems = []
    enabled = [r for r in rules if r.get('Enabled')]

    def invokes_handler(rule):
        return any(a.get('LambdaAction', {}).get('FunctionArn') == function_arn
                   for a in rule.get('Actions', []))

    matching = [r for r in enabled if invokes_handler(r)]
    if not matching:
        problems.append(f"no enabled receipt rule invokes {function_arn}")
    else:
        rule = matching[0]
        buckets = [a['S3Action'].get('BucketName') for a in rule.get('Actions', [])
                   if 'S3Action' in a]
        if not buckets:
            problems.append(f"receipt rule {rule.get('Name')!r} has no S3 action")
        elif bucket not in buckets:
            problems.append(f"receipt rule saves to {buckets}, expected {bucket}")

    if 'ses.amazonaws.com' not in (bucket_policy or ''):
        problems.append(f"bucket policy for {bucket} does not allow ses.amazonaws.com")

    return problems


def check(devices, email_plumbing=None):
    """All canary failures as a list of strings."""
    problems = check_devices(devices) + check_parser()
    if email_plumbing:
        problems += email_plumbing
    return problems


def publish(success):
    boto3.client('cloudwatch').put_metric_data(
        Namespace=METRIC_NAMESPACE,
        MetricData=[{'MetricName': METRIC_NAME, 'Value': 1 if success else 0,
                     'Unit': 'Count'}])


def email_plumbing():
    """Reads the SES rules and bucket policy, then checks them."""
    function_arn = os.environ.get('EMAIL_FUNCTION_ARN')
    bucket = os.environ.get('EMAIL_BUCKET')
    if not (function_arn and bucket):
        return ['canary is misconfigured: EMAIL_FUNCTION_ARN / EMAIL_BUCKET unset']

    ses = boto3.client('ses')
    try:
        active = ses.describe_active_receipt_rule_set().get('Metadata', {}).get('Name')
        rules = ses.describe_receipt_rule_set(RuleSetName=active).get('Rules', []) if active else []
    except Exception as exc:
        # A missing permission is a canary failure, not an unhandled exception:
        # report it through CanarySuccess so the message is actionable.
        logger.error("Cannot read SES receipt rules: %s", exc)
        return [f"cannot read SES receipt rules: {exc}"]
    if not active:
        return ['no active SES receipt rule set']

    try:
        policy = boto3.client('s3').get_bucket_policy(Bucket=bucket)['Policy']
    except Exception as exc:  # NoSuchBucketPolicy, or a missing permission
        logger.warning("Cannot read bucket policy for %s: %s", bucket, exc)
        policy = ''

    return check_email_plumbing(rules, bucket, function_arn, policy)


def lambda_handler(event, context):
    devices = get_sensaphone.system_status(sensaphone_auth.check_valid_session())
    problems = check(devices, email_plumbing())

    if problems:
        logger.critical("Canary failed: %s", "; ".join(problems))
        publish(False)
        return {'statusCode': 500, 'body': problems}

    logger.info("Canary passed: %d devices, parser OK", len(devices))
    publish(True)
    return {'statusCode': 200, 'body': 'ok'}
