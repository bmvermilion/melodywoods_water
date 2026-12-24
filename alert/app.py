"""Turn raw alert events into one email a human can act on.

Two kinds of SNS records arrive on the raw alert topic:

- CloudWatch alarm state changes (ALARM/OK), which carry the alarm name and
  description but not the exception.
- Lambda asynchronous-invocation failure destinations, which carry the error,
  stack trace and original trigger event.

The formatter adds the context CloudWatch leaves out: recent matching log lines
for an alarm, or the error type, message and stack trace for an async failure.
It republishes the result to the notification topic, which is the only topic
with an email subscription.

OK messages are suppressed when an alarm clears only because no datapoints
arrived (nothing ran) rather than because a real datapoint showed recovery.
"""

import json
import logging
import os
import re
from datetime import datetime, timedelta, timezone

import boto3

logger = logging.getLogger()
logger.setLevel(logging.INFO)

# Log groups come from the template so function-name suffixes are not guessed.
LOG_GROUP_ENV = {
    'supply': 'SUPPLY_LOG_GROUP',
    'tank88k': 'TANK88K_LOG_GROUP',
    'email': 'EMAIL_LOG_GROUP',
    'healthcheck': 'HEALTHCHECK_LOG_GROUP',
}

# Handlers that can be the source of each alarm. Names are matched after the
# stack prefix is stripped; an unknown alarm falls back to every log group.
ALARM_HANDLERS = {
    'handler-errors': ('supply', 'tank88k', 'email'),
    'schedule-failures': (),
    'supply-not-running': ('supply',),
    'tank88k-not-running': ('tank88k',),
    'canary-failing': ('healthcheck',),
    'pump-refused-to-run': ('tank88k',),
    'pump-target-not-found': ('supply', 'tank88k'),
    'pump-refused-no-chlorine': ('supply',),
    'pump-still-blocked-no-chlorine': ('supply',),
    'alert-sender-rejected': ('email',),
    'alert-email-unreadable': ('email',),
    'alert-forwarding-paused': ('email',),
    'ssm-parameter-missing': ('supply', 'tank88k'),
    'sensaphone-auth-failing': ('supply', 'tank88k', 'email', 'healthcheck'),
}

# CloudWatch Logs filter patterns: a leading '?' means "any of these terms".
ERROR_PATTERN = '?ERROR ?CRITICAL ?WARNING ?Traceback'
SUCCESS_PATTERN = '?"API Request Success" ?"Canary passed" ?"messageId="'

MAX_LOG_LINES = 12
MAX_LINE_CHARS = 600
MAX_BODY_CHARS = 24000


def notification_topic():
    topic = os.environ.get('NOTIFICATION_TOPIC_ARN')
    if not topic:
        raise RuntimeError('NOTIFICATION_TOPIC_ARN is not set')
    return topic


def alarm_prefix():
    return os.environ.get('ALARM_PREFIX', '')


def _sns_message(record):
    """The parsed SNS message, or the raw string for non-JSON messages."""
    raw = (record.get('Sns') or {}).get('Message')
    if raw is None:
        return None
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return raw


def classify(message):
    """Return 'async_failure', 'alarm', or None."""
    if not isinstance(message, dict):
        return None
    if (isinstance(message.get('responsePayload'), dict)
            and isinstance(message.get('requestContext'), dict)
            and message['requestContext'].get('condition')):
        return 'async_failure'
    if message.get('AlarmName') and message.get('NewStateValue'):
        return 'alarm'
    return None


def _trim(text, limit=MAX_LINE_CHARS):
    text = ' '.join(str(text).split())
    return text[:limit] + ('...' if len(text) > limit else '')


def _subject(text):
    """SNS subjects are single-line and limited to 100 characters."""
    return ' '.join(str(text).split())[:100]


def _function_name(arn):
    """'supply' from a function ARN, without the CloudFormation suffix."""
    if ':function:' not in arn:
        return 'Lambda'
    name = arn.split(':function:', 1)[1].split(':', 1)[0]
    # The physical name is melody-woods-water-<logical>-<opaque suffix>.
    for logical in ('supply', 'tank88k', 'email', 'healthcheck', 'alert'):
        if f'-{logical}-' in name:
            return logical
    return name


def _trigger_summary(request):
    if not isinstance(request, dict):
        return _trim(request, 300) if request else '(none)'
    fields = []
    for key in ('sentinel_name', 'pump_name', 'pump', 'reason'):
        if request.get(key) is not None:
            fields.append(f"{key}={request[key]!r}")
    return ', '.join(fields) if fields else _trim(request, 300)


def format_async_failure(message):
    """Subject and body for a Lambda async failure destination event."""
    context = message.get('requestContext') or {}
    response = message.get('responsePayload') or {}
    request = message.get('requestPayload') or {}

    function = _function_name(context.get('functionArn', ''))
    error_type = response.get('errorType') or 'UnhandledError'
    error_message = _trim(response.get('errorMessage') or '(no error message)')
    condition = context.get('condition') or 'Unknown'
    attempts = context.get('approximateInvokeCount')
    request_id = response.get('requestId') or context.get('requestId') or 'unknown'

    stack = response.get('stackTrace') or []
    if isinstance(stack, str):
        stack = [stack]
    stack_lines = [f"  {_trim(frame)}" for frame in stack[:8]]

    subject = _subject(f"[Melody Woods] {function} failed: {error_type}")
    parts = [
        f"Lambda async invocation failed: {function}",
        '',
        f"Condition:   {condition}" + (f" after {attempts} attempts" if attempts else ''),
        f"Request ID:  {request_id}",
        f"Time:        {message.get('timestamp') or 'unknown'}",
        f"Trigger:     {_trigger_summary(request)}",
        '',
        f"Error: {error_type}: {error_message}",
    ]
    if stack_lines:
        parts += ['', 'Stack trace (first 8 frames):'] + stack_lines
    parts += [
        '',
        'What to check: the invocation failed before returning a result. The raw',
        'event is above; the full log is in CloudWatch Logs for this function.',
    ]
    return subject, '\n'.join(parts)


def is_missing_data(reason):
    """Whether an OK state reason means "no data arrived", not "it recovered"."""
    text = str(reason or '').lower()
    return 'no datapoints were received' in text or 'missing datapoint' in text


def should_send_ok(message):
    """Send recovery only for a real datapoint that cleared an ALARM."""
    if message.get('NewStateValue') != 'OK':
        return False
    if message.get('OldStateValue') != 'ALARM':
        return False
    return not is_missing_data(message.get('NewStateReason'))


def alarm_suffix(name):
    prefix = alarm_prefix()
    if prefix and name.startswith(prefix):
        return name[len(prefix):]
    return name


def log_groups_for(alarm_name):
    """Log group names to search for this alarm's context."""
    handlers = ALARM_HANDLERS.get(alarm_suffix(alarm_name))
    if handlers is None:
        handlers = tuple(LOG_GROUP_ENV)
    groups = []
    for handler in handlers:
        group = os.environ.get(LOG_GROUP_ENV[handler])
        if group:
            groups.append(group)
    return groups


def _reason_datapoint_time(message):
    """The UTC timestamp CloudWatch reports in its state-reason string."""
    reason = str(message.get('NewStateReason') or '')
    match = re.search(r'\((\d{2}/\d{2}/\d{2} \d{2}:\d{2}:\d{2})\)', reason)
    if not match:
        return None
    try:
        return datetime.strptime(match.group(1), '%d/%m/%y %H:%M:%S').replace(
            tzinfo=timezone.utc)
    except ValueError:
        return None


def log_window_start(message):
    """Start time for the log lookup: a little before the reported datapoint."""
    datapoint = _reason_datapoint_time(message)
    if datapoint:
        return datapoint - timedelta(minutes=10)
    trigger = message.get('Trigger') or {}
    try:
        period = int(trigger.get('Period') or 300)
    except (TypeError, ValueError):
        period = 300
    return datetime.now(timezone.utc) - timedelta(seconds=max(period * 2, 600))


def collect_log_lines(message, logs_client=None):
    """Recent error/success lines from the log groups related to the alarm."""
    groups = log_groups_for(message.get('AlarmName', ''))
    if not groups:
        return []

    logs = logs_client or boto3.client('logs')
    now = datetime.now(timezone.utc)
    start = min(log_window_start(message), now)
    state = message.get('NewStateValue')
    pattern = ERROR_PATTERN if state == 'ALARM' else SUCCESS_PATTERN

    lines = []
    for group in groups:
        try:
            response = logs.filter_log_events(
                logGroupName=group,
                startTime=int(start.timestamp() * 1000),
                endTime=int(now.timestamp() * 1000),
                filterPattern=pattern,
                limit=MAX_LOG_LINES,
                interleaved=True,
            )
        except Exception as exc:  # a missing permission must not lose the alarm
            lines.append(f"[{group}] could not read logs: {exc}")
            continue
        for event in response.get('events', []):
            message_text = (event.get('message') or '').strip()
            if message_text:
                lines.append(f"[{group}] {_trim(message_text)}")
            if len(lines) >= MAX_LOG_LINES:
                break
        if len(lines) >= MAX_LOG_LINES:
            break
    return lines[:MAX_LOG_LINES]


def _format_alarm(message, log_lines):
    name = message.get('AlarmName') or 'unknown alarm'
    state = message.get('NewStateValue')
    old_state = message.get('OldStateValue') or 'unknown'
    recovered = state == 'OK'
    title = 'RECOVERED' if recovered else 'ALARM'

    subject = _subject(f"[Melody Woods] {title}: {alarm_suffix(name)}")
    parts = [
        f"{title}: {name}",
        '',
        f"State:    {old_state} -> {state}",
        f"Changed:  {message.get('StateChangeTime') or 'unknown'}",
        f"Region:   {message.get('Region') or 'unknown'}",
        '',
        'What this means:',
        f"  {message.get('AlarmDescription') or '(no description)'}",
        '',
        'Why it fired:',
        f"  {message.get('NewStateReason') or '(no state reason)'}",
    ]

    groups = log_groups_for(name)
    if log_lines:
        parts += ['', 'Recent matching log lines:'] + [f"  {line}" for line in log_lines]
    elif groups:
        parts += [
            '',
            'No matching log line was found in the alert window. The alarm is still',
            'real; check the log groups below around the state-change time:',
        ]
        parts += [f"  {group}" for group in groups]
    else:
        parts += [
            '',
            'This alarm is not tied to a Lambda log group. See the description above',
            'and the CloudWatch alarm history for the state-change details.',
        ]

    if recovered:
        parts += [
            '',
            'This is a real recovery: a datapoint showed the alarm condition cleared',
            '(not merely an absence of data because nothing was running).',
        ]

    body = '\n'.join(parts)
    if len(body) > MAX_BODY_CHARS:
        body = body[:MAX_BODY_CHARS] + '\n[truncated]'
    return subject, body


def format_notification(message, logs_client=None):
    """Return (subject, body) for an SNS message, or None to send nothing."""
    kind = classify(message)
    if kind == 'async_failure':
        return format_async_failure(message)
    if kind != 'alarm':
        return None

    state = message.get('NewStateValue')
    if state == 'OK':
        if not should_send_ok(message):
            logger.info('suppressing OK for %s: no real recovery datapoint',
                        message.get('AlarmName'))
            return None
    elif state != 'ALARM':
        return None

    lines = collect_log_lines(message, logs_client) if log_groups_for(
        message.get('AlarmName', '')) else []
    return _format_alarm(message, lines)


def lambda_handler(event, context):
    sns = boto3.client('sns')
    topic = notification_topic()
    published = 0

    for record in event.get('Records') or []:
        message = _sns_message(record)
        formatted = format_notification(message)
        if not formatted:
            continue
        subject, body = formatted
        sns.publish(TopicArn=topic, Subject=subject, Message=body)
        published += 1

    logger.info('published %d formatted alert(s)', published)
    return {'statusCode': 200, 'published': published}
