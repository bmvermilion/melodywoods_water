"""CloudWatch metrics from the code that knows about the event.

Uses the Embedded Metric Format, so CloudWatch derives the metric from the log
event itself: no metric filter patterns to keep in sync with log text, no
PutMetricData call, and no extra IAM permission.

The line is written straight to stdout rather than through `logging` because the
Lambda runtime prefixes log records with `[LEVEL] timestamp request-id`, and EMF
only works when the log event is the bare JSON document.
"""

import json
import sys
import time

NAMESPACE = 'MelodyWoods'


def emit_metric(name, value=1, unit='Count', dimensions=None):
    """Writes one EMF log event, creating `name` in the MelodyWoods namespace."""
    dimensions = dimensions or {}
    payload = {
        '_aws': {
            'Timestamp': int(time.time() * 1000),
            'CloudWatchMetrics': [
                {
                    'Namespace': NAMESPACE,
                    # A single, possibly empty, dimension set: alarms read the
                    # metric without dimensions so they aggregate across runs.
                    'Dimensions': [sorted(dimensions)],
                    'Metrics': [{'Name': name, 'Unit': unit}],
                }
            ],
        },
        name: value,
    }
    payload.update(dimensions)

    sys.stdout.write(json.dumps(payload) + '\n')
    sys.stdout.flush()
