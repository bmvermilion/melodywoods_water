from .exceptions import SensaphoneAPIError
from .get_sensaphone import sensaphone_request, system_status
import logging
import pandas as pd
from typing import List, Tuple

logger = logging.getLogger(__name__)

# Public column contracts: callers get a typed empty frame rather than None.
DATA_LOG_COLUMNS = ['epoch', 'is_alarm', 'record_id', 'status', 'value', 'variable', 'when']
ID_COLUMNS = ['device_name', 'device_id', 'zone_name', 'zone_id', 'log_point']


def get_history(creds: dict, hours: int, device_name: str, zone_names: list) -> pd.DataFrame:
    """Get Sentinel Sensor History

    Parameters
    ----------
    creds : dict
        Sensaphone credentials returned from sensaphone_auth.sensaphone_login()
    hours : int
        Data window specified in hours (int)
    device_name : str
        Sentinel device name for which you want sensor history from.
    zone_names : list
        List of sensor names for which you want data.

    Returns
    -------
    DataFrame
        a DataFrame with sensor data from Sentinel for specified window.
        Empty (with the usual columns) when the API has no records yet.

    TODO
    -------
    Change 'hours' to a more flexible window variable taking a number and units.
    Example 5D (5 days), 2W (2 weeks), 1M (1 month).
    """

    # Get device_id and zone_id/s, this is needed to get log points
    id_data = get_ids(creds, device_name, zone_names)
    if id_data.empty:
        raise SensaphoneAPIError(
            f"No matching zones {zone_names!r} on device {device_name!r}")

    # Get log_points (sensor id)
    log_points, id_data = get_device_log_points(creds, id_data)
    if not log_points:
        raise SensaphoneAPIError(
            f"Device {device_name!r} has no history log points for {zone_names!r}")

    begin_offset = 0
    # hours * 4 data point every hour  * number of sensors data requested for.
    # (data point every 15 mins - configurable in Sensaphone)
    record_offset = ((hours * 4) + 1) * len(log_points)
    data_log = get_data_log(creds, begin_offset, record_offset, log_points)

    # merge the sensor data with metadata details about Sentinel and sensors
    return pd.merge(data_log, id_data, left_on='variable', right_on='log_point')


def get_ids(creds: dict, device_name: str, zone_names: list) -> pd.DataFrame:
    """Get id for Sentinel (device_name) and Sensors (zone_name)

    Parameters
    ----------
    creds : dict
        Sensaphone credentials returned from sensaphone_auth.sensaphone_login()
    device_name : str
        Sentinel device name for which you want sensor history from.
    zone_names : list
        List of sensor names for which you want data.

    Returns
    -------
    DataFrame
        a DataFrame with pairs of name and id for device and zone.
    """

    devices = system_status(creds)

    rows = []
    for d in devices:
        if d['name'] == device_name:
            for z in d['zone']:
                if z['name'] in zone_names:
                    rows.append({
                        'device_name': d['name'],
                        'device_id': d['device_id'],
                        'zone_name': z['name'],
                        'zone_id': z['zone_id'],
                        'log_point': None,
                    })
    return pd.DataFrame(rows, columns=ID_COLUMNS)


def get_device_log_points(creds: dict, df: pd.DataFrame) -> Tuple[List[int], pd.DataFrame]:
    """Obtain log_point ids (sensor data id) for Sensaphone device

    Parameters
    ----------
    creds : dict
        Sensaphone credentials returned from sensaphone_auth.sensaphone_login()
    df : pd.DataFrame
        Dataframe to append log_point (id for sensor data) to Sentinel and Sensor id.

    Returns
    -------
    tuple
        (log_point ids, df) where df has its log_point column filled in for
        every zone the device actually logs.
    """

    if len(df.device_id.unique()) == 1:
        # int() not just for typing: numpy int64 is not JSON serializable and
        # sensaphone_request json.dumps() the payload.
        device_id = int(df.device_id.unique()[0])
    else:
        logger.error('Error, why do we have more than one device id?')
        logger.error(df)
        logger.error(df.device_id.unique())
        device_id = None

    url = "https://rest.sensaphone.net/api/v1/history/data_log_points"

    payload = {
        "request_type": "read",
        "acctid": creds['acctid'],
        "session": creds['session'],
        "history":
            {
                "data_log_points": {
                    "resource_type": "device",
                    "device_id": device_id
                }
            }
    }

    data = sensaphone_request(url, payload)

    # Read defensively: an account or device with no history returns a shape
    # without the log_points list, and that is not an error.
    history = (data.get('response') or {}).get('history') or {}
    records = (history.get('data_log_points') or {}).get('log_points') or []

    # Collect the mapping first, then assign with .loc: chained assignment
    # (df['log_point'][mask] = ...) is a no-op under pandas copy-on-write.
    by_zone = {z.get('zone_id'): z.get('log_point') for z in records if isinstance(z, dict)}
    log_points = []
    for zone_id in df.zone_id.unique():
        if zone_id in by_zone:
            df.loc[df.zone_id == zone_id, 'log_point'] = by_zone[zone_id]
            log_points.append(by_zone[zone_id])

    return log_points, df


def get_data_log(creds: dict, begin_offset: int, record_offset: int, log_points: list) -> pd.DataFrame:
    """ Get the data for specified sensors.
    Specified by position from latest data point (begin_offset) and number of data points (record_offset).

    Parameters
    ----------
    creds : dict
        Sensaphone credentials returned from sensaphone_auth.sensaphone_login()
    begin_offset : int
        Offset from most recent record (0 is most recent record). 'Start'
    record_offset : int
        Number of records to retrieve, offset from the beginning record. 'End'
    log_points : list
        list of log points (sensor data id) to pull data for.

    Returns
    -------
    DataFrame
        a DataFrame with sensor data that was requested.
    """

    url = "https://rest.sensaphone.net/api/v1/history/data_log"

    payload = {
        "request_type": "read",
        "acctid": creds['acctid'],
        "session": creds['session'],
        "history":
            {
                "data_log": {
                    "log_points": log_points,
                    "begin_offset": begin_offset,
                    "record_offset": record_offset,
                }
            }
    }

    data = sensaphone_request(url, payload)

    history = (data.get('response') or {}).get('history') or {}
    rows = history.get('data_log') or []
    if rows:
        return pd.DataFrame(rows)

    logger.error('ERROR Datalog - No data returned')
    return pd.DataFrame(columns=DATA_LOG_COLUMNS)
