# Only the email parser is used here; auth/SSM/KMS belong to the other handlers.
from pysensaphone.email_parser import SensaphoneEmailParser
from pysensaphone.metrics import emit_metric
import boto3
import email
import os
import json
import logging
import time
from email.utils import parseaddr

# quiet boto3 message
logging.getLogger("boto3").setLevel(logging.WARNING)
logging.getLogger("botocore").setLevel(logging.WARNING)

logger = logging.getLogger()
logger.setLevel(logging.INFO)

# The only sender whose alerts are acted on. Sensaphone uses this address in the
# envelope and in the From: header, and the domain is SPF- and DKIM-aligned, so
# forging it needs control of sensaphone.net. Confirmed against the six real
# alerts in the email bucket on 2026-12-17.
ALERT_SENDERS = ('alerts@sensaphone.net',)


class UntrustedSender(Exception):
    """The alert did not come from ALERT_SENDERS."""


def describe_event(event):
    """SES message id for this invocation, or None when it is not an SES event."""
    records = event.get('Records') or []
    if records and records[0].get('eventSource') == 'aws:ses':
        return records[0].get('ses', {}).get('mail', {}).get('messageId')
    return None


def envelope_sender(event):
    """The envelope MAIL FROM that SES recorded, if any."""
    records = event.get('Records') or []
    if not records:
        return None
    return records[0].get('ses', {}).get('mail', {}).get('source')


def sender_is_trusted(parsed_msg, envelope):
    """Whether this alert is from a sender we act on. Returns (trusted, seen).

    Both addresses are checked. The envelope is the one a sender cannot point at
    someone else's domain without failing SPF, and the From: header is what the
    body's device name is read against -- a message that satisfies one but not
    the other is not an alert.
    """
    header = parseaddr(parsed_msg.get('From', ''))[1].strip().lower()
    envelope = (envelope or '').strip().lower()

    if header not in ALERT_SENDERS:
        return False, header or envelope or '<none>'
    if envelope and envelope not in ALERT_SENDERS:
        return False, envelope
    return True, header


def get_email_body(event):
    """Text body of the SES alert, or None if it cannot be read.

    Raises UntrustedSender when the alert is not from ALERT_SENDERS, so an
    unreadable message and an untrusted one are not reported as the same thing.
    """
    message_id = describe_event(event)
    if not message_id:
        logger.warning("Unrecognised email event: not an SES receipt rule invocation")
        return None

    bucket = f"melody-woods-water-emails-{boto3.client('sts').get_caller_identity()['Account']}"
    logger.info("Inbound email via SES (messageId=%s, bucket=%s)", message_id, bucket)

    response = boto3.client('s3').get_object(Bucket=bucket, Key=message_id)
    parsed_msg = email.message_from_bytes(response['Body'].read())

    trusted, seen = sender_is_trusted(parsed_msg, envelope_sender(event))
    if not trusted:
        raise UntrustedSender(seen)

    body = b""
    if parsed_msg.is_multipart():
        for part in parsed_msg.walk():
            if part.get_content_type() == 'text/plain' and 'attachment' not in str(part.get('Content-Disposition')):
                body = part.get_payload(decode=True)
                break
    else:
        body = parsed_msg.get_payload(decode=True)

    if not body:
        logger.warning("Email has no text/plain body (messageId=%s)", message_id)
        return None

    try:
        return body.decode('UTF-8')
    except UnicodeDecodeError:
        # Sensaphone alerts are ASCII. Anything else is not a message we can
        # read, so fail closed with a 400 rather than parsing replacement
        # characters into a decision.
        logger.warning("Email body is not valid UTF-8 (messageId=%s)", message_id)
        return None


# How long a marked pause is believed. Long enough for a verification run, short
# enough that one killed mid-flight starts paging instead of silencing the alarm.
PAUSE_MAINTENANCE_WINDOW_SECONDS = 900


def forwarding_paused_deliberately():
    """Whether the pause was set by something that intends to undo it.

    scripts/verify_ses_path.py sets SUPPLY_INVOKE_MAINTENANCE to the epoch it
    paused alongside SUPPLY_INVOKE=false. Without this, every verification run
    tripped alert-forwarding-paused -- the tool the README recommends guaranteed a
    page -- while a pause somebody forgot looked identical.

    The value is a timestamp, not a flag, because a run killed between pausing and
    restoring would otherwise leave forwarding off with the alarm silenced. Past
    the window the pause is treated like any other and pages.
    """
    raw = os.environ.get("SUPPLY_INVOKE_MAINTENANCE", "")
    try:
        paused_at = float(raw)
    except (TypeError, ValueError):
        return False
    return 0 <= time.time() - paused_at < PAUSE_MAINTENANCE_WINDOW_SECONDS


def supply_forwarding_enabled():
    """Whether parsed alerts should be forwarded to the supply function.

    ``SUPPLY_INVOKE=false`` pauses forwarding without disabling the handler, so
    alerts are still parsed and recorded. ``scripts/verify_ses_path.py`` uses it
    to exercise this handler against a live stack without touching pumps.
    """
    return os.environ.get("SUPPLY_INVOKE", "true").lower() != "false"


def invoke_supply_lambda(payload):
    """Triggers the supply lambda asynchronously."""
    if not supply_forwarding_enabled():
        # Not a success: the alert is being parsed and decided on, but nothing
        # is sent. A real alarm arriving while forwarding is paused is dropped.
        logger.warning("SUPPLY_INVOKE is false; NOT forwarding to supply: %s",
                       json.dumps(payload))
        return {'success': False, 'forwarded': False, 'dry_run': True,
                'pump': payload['pump_name'], 'requested': payload.get('pump')}

    lambda_client = boto3.client('lambda')
    supply_lambda = os.environ.get("SUPPLY_LAMBDA_NAME")

    if not supply_lambda:
        return {'success': False, 'msg': 'Configuration error: SUPPLY_LAMBDA_NAME not set'}

    invoke_response = lambda_client.invoke(
        FunctionName=supply_lambda,
        InvocationType='Event',
        Payload=json.dumps(payload))

    return {'success': True if invoke_response['StatusCode'] == 202 else False,
            'HTTPStatusCode': invoke_response['StatusCode'],
            'pump': payload['pump_name'], 'requested': payload.get('pump')}


def lambda_handler(event, context):
    message_id = describe_event(event)
    if not supply_forwarding_enabled():
        if forwarding_paused_deliberately():
            logger.info("SUPPLY_INVOKE is false for a verification run (messageId=%s); "
                        "not raising alert-forwarding-paused", message_id)
        else:
            emit_metric('ForwardingPaused')
            logger.warning("SUPPLY_INVOKE is false: alerts will be parsed but not forwarded "
                           "(messageId=%s)", message_id)

    try:
        body_text = get_email_body(event)
    except UntrustedSender as untrusted:
        logger.warning("Refusing alert from untrusted sender %s (messageId=%s)",
                       untrusted, message_id)
        emit_metric('RejectedSender')
        return {'statusCode': 403, 'body': f'Untrusted sender: {untrusted}'}

    if not body_text:
        logger.warning("Could not parse email body (messageId=%s)", message_id)
        emit_metric('BadEmail')
        return {'statusCode': 400, 'body': 'Could not parse email body'}

    parser = SensaphoneEmailParser(body_text)
    sentinel = parser.get_sentinel_name()

    well3_payload = {
        "sentinel_name": "Well#3", "pump_name": "#3 Well Pump", "pump": "off",
        "reason": {"type": "email_alarm", "value": True}
    }

    actions = []

    # 1. Check for Chlorine Alarms. Only the Treatment Plant barrel is in use;
    # Well #3 chlorine alarms are intentionally ignored.
    # Zero and negative readings indicate a wiring fault or a power-loss
    # artifact, not a real low-chlorine alarm, so they are ignored.
    cl_level = parser.find_chlorine_alarm()
    if cl_level is not None and cl_level > 0:
        if sentinel == 'TreatmentPlant':
            logger.info(f"TP Chlorine Low ({cl_level} Gal). Shutting off Well #3.")
            actions.append(invoke_supply_lambda(well3_payload))

    # 2. Check for Power Status
    power_status = parser.get_power_status()
    if power_status == 'OFF':
        if sentinel in ['TreatmentPlant', 'Well#3']:
            logger.info(f"Power outage at {sentinel}. Shutting off Well #3.")
            actions.append(invoke_supply_lambda(well3_payload))

    elif power_status == 'NORMAL':
        if sentinel in ['TreatmentPlant', 'Well#3']:
            logger.info(f"Power restored at {sentinel}. Instructing Well #3 to Resume.")
            well3_payload['pump'] = 'on'
            actions.append(invoke_supply_lambda(well3_payload))

    result_msg = actions if actions else "No action required."
    logger.info("messageId=%s result=%s", message_id, result_msg)
    return {'statusCode': 200, 'body': json.dumps(result_msg)}
