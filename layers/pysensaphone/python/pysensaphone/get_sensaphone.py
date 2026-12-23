import requests
from requests.exceptions import RequestException
import json
import logging
from urllib.parse import urlparse

from .exceptions import SensaphoneAPIError, SensaphoneAuthError

logger = logging.getLogger(__name__)

# Sensaphone is a small REST service. Without a timeout a hung read blocks until
# the caller's own timeout fires, and the caller cannot tell whether its write
# landed -- so both bounds are explicit and short.
CONNECT_TIMEOUT = 5
READ_TIMEOUT = 20

# Result code the API returns when the session is no longer accepted.
SESSION_EXPIRED_CODE = 2


def sensaphone_request(url: str, data: dict) -> dict:
    """Sensaphone Sentinel POST Request

    Parameters
    ----------
    url : str
        Expects the full URL for the Sensaphone REST API endpoint.
        See - https://wiki.sensaphone.net/index.php/Sensaphone.net_API
    data : dict
        payload for the request as specified by API docs.

    Returns
    -------
    dict
        Parsed response from the Sensaphone REST API.

    Raises
    ------
    SensaphoneAuthError
        The session is no longer valid and a login is required.
    SensaphoneAPIError
        Transport failure, an unreadable response, or any other API failure.
        Callers get an exception rather than ``False``/``None``: a missing
        return value used to be subscripted by the callers and surfaced as an
        opaque ``TypeError``.
    """
    path = urlparse(url).path

    try:
        response = requests.post(url=url, data=json.dumps(data),
                                 timeout=(CONNECT_TIMEOUT, READ_TIMEOUT))
    except RequestException as err:
        raise SensaphoneAPIError(f'POST {path} failed: {err}') from err

    try:
        r = response.json()
    except ValueError as err:
        raise SensaphoneAPIError(
            f'POST {path} returned non-JSON (HTTP {response.status_code})',
            response=response.text) from err

    if not isinstance(r, dict) or not isinstance(r.get('result'), dict):
        raise SensaphoneAPIError(f'POST {path} returned no result block', response=r)

    code = r['result'].get('code')
    if not r['result'].get('success'):
        if code == SESSION_EXPIRED_CODE:
            logger.warning('Sensaphone session expired (code %s); a login is needed', code)
            raise SensaphoneAuthError('Sensaphone session expired; log in again')
        logger.error('sensaphone_request() failure, code: %s', code)
        logger.error(json.dumps(r))
        raise SensaphoneAPIError(f'POST {path} failed with code {code}',
                                 code=code, response=r)

    if 'password' in data:
        data['password'] = 'HIDDEN'
    logger.debug('sensaphone_request() data: \n%s', data)
    logger.info('API Request Success! %s', path)
    return r


def _device_records(data: dict, url: str) -> list:
    """The ``response.device`` list, or SensaphoneAPIError if it is missing."""
    response = data.get('response') if isinstance(data, dict) else None
    devices = response.get('device') if isinstance(response, dict) else None
    if not isinstance(devices, list):
        raise SensaphoneAPIError(f'{urlparse(url).path} returned no response.device list',
                                 response=data)
    return devices


def _shape_device(record: dict) -> dict:
    """Normalise one device record.

    ``name`` and ``device_id`` are required because the handlers look devices up
    by name and actuate by id. The status fields are optional: a missing one is
    passed through as ``None``, which the handlers already treat as untrustworthy
    (no power and not online), so a schema change fails closed instead of raising
    KeyError.
    """
    if not isinstance(record, dict):
        raise SensaphoneAPIError('device record is not an object', response=record)
    try:
        name = record['name']
        device_id = record['device_id']
    except KeyError as err:
        raise SensaphoneAPIError(f'device record missing {err}', response=record) from err

    zones = []
    for zone in record.get('zone') or []:
        if not zone.get('enable'):
            continue
        zones.append({'name': zone.get('name'), 'zone_id': zone.get('zone_id'),
                      'sensor_type': zone.get('type'), 'units': zone.get('units'),
                      'value': zone.get('value')})

    return {
        'name': name,
        'device_id': device_id,
        'description': record.get('description'),
        'is_online': record.get('is_online'),
        'power_value': record.get('power_value'),
        'power_status': record.get('power_status'),
        'battery_value': record.get('battery_value'),
        'battery_status': record.get('battery_status'),
        'zone': zones,
    }


def system_status(creds: dict) -> list:
    """
    Get all info of devices connected to account and gather high level system status

    Parameters
    ----------
    creds : dict
        Sensaphone credentials returned from sensaphone_auth.sensaphone_login()

    Returns
    -------
    list
        list of dictionaries that contains the device and zone (sensors) id, values and current status.
    """

    url = 'https://rest.sensaphone.net/api/v1/device'
    payload = {
        "request_type": "read",
        "resource": "device",
        "acctid": creds['acctid'],
        "session": creds['session'],
        "device": None
    }

    data = sensaphone_request(url, payload)
    return [_shape_device(record) for record in _device_records(data, url)]


def device_info(creds: dict, device_id: int) -> list:
    """
    Get information about a specific Sensaphone device

    Parameters
    ----------
    creds : dict
        Sensaphone credentials returned from sensaphone_auth.sensaphone_login()
    device_id : int
        This the Sensaphone device id for which you want data for.

    Returns
    -------
    list
        list of dictionaries that contains the device and zone (sensors) id, values and current status.
    """

    url = 'https://rest.sensaphone.net/api/v1/device'
    payload = {
        "request_type": "read",
        "resource": "device",
        "acctid": creds['acctid'],
        "session": creds['session'],
        "device": [
            {
                "device_id": device_id
            }
        ]
    }

    data = sensaphone_request(url, payload)
    return [_shape_device(record) for record in _device_records(data, url)]


def device_zone_info(creds: dict, device_id: int, zone_id: int) -> list:
    """
    Get information about a specific zone (sensor/output) on a device

    Parameters
    ----------
    creds : dict
        Sensaphone credentials returned from sensaphone_auth.sensaphone_login()
    device_id : int
        This the Sensaphone device id for which you want data for.
    zone_id: int
        This is the id for the sensor (zone) you want data for.

    Returns
    -------
    list
        list of dictionaries that contains the device and zone (sensors) id, values and current status.
    """

    url = "https://rest.sensaphone.net/api/v1/device/zone"
    payload = {
        "request_type": "read",
        "resource": "device",
        "acctid": creds['acctid'],
        "session": creds['session'],
        "device": [
            {
                "device_id": device_id,
                "zone": [
                    {
                        "zone_id": zone_id
                    }
                ]
            }
        ]
    }

    return sensaphone_request(url, payload)
