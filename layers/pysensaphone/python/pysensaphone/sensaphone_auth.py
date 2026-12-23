import boto3
import os
import datetime
import json
import logging
from pathlib import Path
from botocore.exceptions import ClientError
from . import __version__
from .get_sensaphone import sensaphone_request
from .metrics import emit_metric
from .exceptions import SensaphoneAPIError, SensaphoneAuthError

logger = logging.getLogger(__name__)

# Cache configuration
SSM_PARAMETER_NAME = os.environ.get("SENSAPHONE_CACHE_PARAMETER", "/sensaphone/session")
# Local development only: this holds a live session token, so keep it out of any
# checkout (SENSAPHONE_CREDS_FILE can point it elsewhere).
CREDS_FILE = os.environ.get("SENSAPHONE_CREDS_FILE", "creds.json")
# Reuse a cached session only while it has at least this many hours left.
MIN_HOURS_LEFT = 1.0

# Legacy cache entries were written as a naive local timestamp. Reading them the
# same way keeps an existing entry from being misjudged; everything written now
# carries an explicit UTC offset, so the ambiguity only lives in old data.
LEGACY_EXPIRATION_FORMAT = '%Y-%m-%d %H:%M:%S'


def _format_expiration(timestamp: float) -> str:
    """Session expiry as an ISO-8601 timestamp with an explicit UTC offset."""
    return datetime.datetime.fromtimestamp(
        timestamp, datetime.timezone.utc).isoformat(timespec='seconds')


def _parse_expiration(value: str) -> datetime.datetime:
    """Parse a cached expiry, always returning a timezone-aware datetime."""
    try:
        parsed = datetime.datetime.fromisoformat(value)
    except (TypeError, ValueError):
        parsed = datetime.datetime.strptime(value, LEGACY_EXPIRATION_FORMAT)
        logger.info('Session cache uses the legacy naive timestamp; reading it as local time')
    if parsed.tzinfo is None:
        parsed = parsed.astimezone()
    return parsed


def store_session_ssm(creds: dict):
    """Store session credentials in AWS SSM Parameter Store"""
    ssm = boto3.client('ssm')
    try:
        ssm.put_parameter(
            Name=SSM_PARAMETER_NAME,
            Value=json.dumps(creds),
            Type='SecureString',
            Overwrite=True
        )
        logger.info(f"Successfully cached session in SSM: {SSM_PARAMETER_NAME}")
    except ClientError as e:
        # Not fatal: the next invocation logs in again.
        logger.error(f"Failed to cache session in SSM: {e}")


def get_session_ssm() -> dict:
    """Retrieve session credentials from AWS SSM Parameter Store"""
    ssm = boto3.client('ssm')
    try:
        parameter = ssm.get_parameter(Name=SSM_PARAMETER_NAME, WithDecryption=True)
        return json.loads(parameter['Parameter']['Value'])
    except (ClientError, json.JSONDecodeError, KeyError):
        logger.info("No valid session found in SSM cache")
        return None


def invalidate_session() -> None:
    """Expire the cached session so the next run logs in again.

    Overwrites the cache instead of deleting the parameter: the functions are
    already granted ssm:PutParameter but not ssm:DeleteParameter. Needed when the
    server stops accepting a session the local expiry still considers valid.
    """
    expired = {
        'session': None,
        'acctid': None,
        'session_expiration': _format_expiration(0),
    }
    if os.environ.get("AWS_EXECUTION_ENV"):
        store_session_ssm(expired)
        return
    Path(CREDS_FILE).unlink(missing_ok=True)


def sensaphone_login() -> dict:
    """Login to Sensaphone and collect session, acctid and session_expiration.

    Raises SensaphoneAuthError (or SensaphoneAPIError for a transport failure)
    rather than returning False: callers used to subscript the failure value and
    surface it as a TypeError.
    """
    username = os.environ.get("SENSAPHONE_USERNAME", 'controls@melodywoodscontrols.awsapps.com')
    password = decrypt_password()
    login_data = {"request_type": "create", "resource": "login", "user_name": username, "password": password}
    url = 'https://rest.sensaphone.net/api/v1/login'

    logger.info('Attempting to Login to Sensaphone')
    try:
        r = sensaphone_request(url, login_data)
    except (SensaphoneAPIError, SensaphoneAuthError):
        emit_metric('AuthFailure')
        logger.error('Auth Failure Sensaphone Account')
        raise

    response = r.get('response') or {}
    try:
        expiration_timestamp = (float(response['session_expiration'])
                                + float(response['login_timestamp']))
        creds = {
            'session': response['session'],
            'acctid': response['acctid'],
            'session_expiration': _format_expiration(expiration_timestamp),
        }
    except (KeyError, TypeError, ValueError) as err:
        emit_metric('AuthFailure')
        raise SensaphoneAuthError(f'Login response is missing session fields: {err}') from err

    if os.environ.get("AWS_EXECUTION_ENV"):
        store_session_ssm(creds)
    else:
        with open(CREDS_FILE, 'w') as fp:
            json.dump(creds, fp)

    logger.info('Auth Success (pysensaphone %s)', __version__)
    return creds


def with_session(call, *args, **kwargs):
    """Run ``call(creds, *args, **kwargs)``, logging in again once if the server
    rejects the cached session.

    The cache is shared by every handler and holds one session, so a revocation, a
    conflicting login from another invocation, or a clock disagreement leaves the
    local expiry looking valid while the API answers with code 2. Without this the
    rejection repeats on every run until the cached expiry passes, paging each
    time and never recovering on its own.

    Only ``SensaphoneAuthError`` is retried -- a transport failure or an API error
    is not a session problem. A second rejection propagates.
    """
    creds = check_valid_session()
    try:
        return call(creds, *args, **kwargs)
    except SensaphoneAuthError:
        logger.warning('Sensaphone rejected the cached session; logging in again')
        invalidate_session()
        creds = check_valid_session()
        return call(creds, *args, **kwargs)


def check_valid_session() -> dict:
    """Check if current session id is valid. If not then login using sensaphone_login()"""
    creds = None

    if os.environ.get("AWS_EXECUTION_ENV"):
        creds = get_session_ssm()
    else:
        try:
            with open(CREDS_FILE, 'r') as fp:
                creds = json.load(fp)
        except FileNotFoundError:
            pass

    if creds:
        try:
            session_expiration = _parse_expiration(creds['session_expiration'])
            time_till_expire = (session_expiration
                                - datetime.datetime.now(datetime.timezone.utc))

            # If session is valid for more than MIN_HOURS_LEFT, reuse it
            if time_till_expire.total_seconds() / 3600 > MIN_HOURS_LEFT:
                return creds
            logger.info("Sensaphone Credentials Expired or near expiration")
        except (ValueError, KeyError, TypeError) as exc:
            logger.warning(f"Malformed credentials found in cache: {exc!r}")

    return sensaphone_login()


def decrypt_password() -> str:
    """Decrypt password stored in .pem file using AWS Key Management Service (KMS)."""
    path = Path(__file__).parent / "encrypted_controls.pem"
    with open(path, 'rb') as encrypted_pem:
        pem_file = encrypted_pem.read()

    kms = boto3.client('kms')
    return kms.decrypt(CiphertextBlob=pem_file)['Plaintext'].decode("utf-8")
