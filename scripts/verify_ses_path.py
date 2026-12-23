#!/usr/bin/env python3
"""Deliver a synthetic Sensaphone alert through the real SES code path.

The SES branch of the email Lambda reads the raw message out of the S3 bucket
under the SES message id. This script reproduces that contract end to end
without SES (and therefore without touching the receipt rules):

  1. upload an ``.eml`` fixture to the bucket under a throwaway key;
  2. hand-invoke the deployed ``email`` function with an SES-shaped event that
     carries that key as ``messageId``;
  3. assert the handler returned 200 and took the expected action;
  4. delete the fixture object again (``--keep`` leaves it for inspection).

The email handler forwards parsed alerts to ``supply`` asynchronously. To make
that safe without a whole-stack ``DRY_RUN=true`` deploy (which would suspend the
timer automation), this script temporarily sets ``SUPPLY_INVOKE=false`` on the
email function, verifies the change, runs the fixtures, and restores the
previous value in a ``finally`` block.

Usage:
    .venv/bin/python scripts/verify_ses_path.py --fixture events/email_ses_chlorine_low.eml --expect off
"""

import argparse
import json
import os
import sys
import uuid
from datetime import datetime, timezone

import boto3

RECIPIENT = "controls@melodywoodscontrols.awsapps.com"
EXPECTATIONS = ("off", "on", "none")


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--fixture", required=True,
                        help="raw .eml file to deliver (e.g. events/email_ses_chlorine_low.eml)")
    parser.add_argument("--expect", choices=EXPECTATIONS, default="off",
                        help="expected pump action passed to the supply function")
    parser.add_argument("--profile", default=os.environ.get("AWS_PROFILE", "melody"))
    parser.add_argument("--region", default=os.environ.get("AWS_REGION", "us-east-1"))
    parser.add_argument("--stack", default="melody-woods-water")
    parser.add_argument("--keep", action="store_true",
                        help="leave the uploaded object in the bucket")
    parser.add_argument("--force", action="store_true",
                        help="do not toggle SUPPLY_INVOKE (assume forwarding is already paused)")
    return parser.parse_args(argv)


def email_function_name(cfn, stack):
    """Resolves the email function name from the stack's ``emailArn`` output."""
    stacks = cfn.describe_stacks(StackName=stack)["Stacks"]
    outputs = {o["OutputKey"]: o["OutputValue"] for o in stacks[0].get("Outputs", [])}
    if "emailArn" not in outputs:
        raise SystemExit(f"Stack {stack} has no emailArn output; cannot locate the email function.")
    return outputs["emailArn"].rsplit(":", 1)[-1]


def pause_forwarding(lam, function_name, variables):
    """Sets SUPPLY_INVOKE=false, waits for the update, and confirms it stuck."""
    variables = dict(variables)
    variables["SUPPLY_INVOKE"] = "false"
    # When this pause began. The handler treats a pause within the last 15
    # minutes as deliberate and does not raise alert-forwarding-paused; a run
    # killed before it can restore this therefore starts paging rather than
    # silencing the alarm.
    variables["SUPPLY_INVOKE_MAINTENANCE"] = str(int(datetime.now(timezone.utc).timestamp()))
    lam.update_function_configuration(
        FunctionName=function_name, Environment={"Variables": variables})
    lam.get_waiter("function_updated").wait(FunctionName=function_name)

    observed = lam.get_function_configuration(FunctionName=function_name)
    value = observed.get("Environment", {}).get("Variables", {}).get("SUPPLY_INVOKE")
    if str(value).lower() != "false":
        raise SystemExit(
            f"Could not pause forwarding: SUPPLY_INVOKE reads {value!r} after update. "
            f"Refusing to deliver fixtures.")


def resume_forwarding(lam, function_name, original_value):
    variables = lam.get_function_configuration(
        FunctionName=function_name).get("Environment", {}).get("Variables", {})
    variables.pop("SUPPLY_INVOKE_MAINTENANCE", None)
    variables["SUPPLY_INVOKE"] = original_value
    lam.update_function_configuration(
        FunctionName=function_name, Environment={"Variables": variables})
    lam.get_waiter("function_updated").wait(FunctionName=function_name)
    print(f"Restored SUPPLY_INVOKE={original_value}")


def ses_event(message_id, subject):
    """Builds the SES invocation event AWS delivers to the Lambda."""
    timestamp = datetime.now(timezone.utc).isoformat()
    return {
        "Records": [
            {
                "eventSource": "aws:ses",
                "eventVersion": "1.0",
                "ses": {
                    "mail": {
                        "timestamp": timestamp,
                        "messageId": message_id,
                        "source": "alerts@sensaphone.net",
                        "destination": [RECIPIENT],
                        "headers": [{"name": "Subject", "value": subject}],
                    },
                    "receipt": {
                        "action": {"type": "Lambda", "invocationType": "Event"},
                        "recipients": [RECIPIENT],
                    },
                },
            }
        ]
    }


def main(argv=None):
    args = parse_args(argv)

    fixture_path = args.fixture
    if not os.path.isfile(fixture_path):
        raise SystemExit(f"Fixture not found: {fixture_path}")
    with open(fixture_path, "rb") as handle:
        raw_message = handle.read()

    session = boto3.Session(profile_name=args.profile, region_name=args.region)
    account = session.client("sts").get_caller_identity()["Account"]
    bucket = f"melody-woods-water-emails-{account}"

    cfn = session.client("cloudformation")
    lam = session.client("lambda")
    s3 = session.client("s3")

    function_name = email_function_name(cfn, args.stack)

    config = lam.get_function_configuration(FunctionName=function_name)
    variables = config.get("Environment", {}).get("Variables", {})
    original_invoke = variables.get("SUPPLY_INVOKE")
    if original_invoke is None:
        raise SystemExit(
            f"{function_name} has no SUPPLY_INVOKE variable, so forwarding cannot be "
            f"paused safely.\nDeploy the current template first: 'make deploy'.")

    already_paused = str(original_invoke).lower() == "false"
    pausing = not args.force and not already_paused
    if pausing:
        print(f"Pausing forwarding on {function_name} (SUPPLY_INVOKE=false)")
        pause_forwarding(lam, function_name, variables)
    elif already_paused:
        print("Forwarding already paused; leaving the function configuration alone")
    else:
        print(f"WARNING: --force with SUPPLY_INVOKE={original_invoke!r}: the fixtures will "
              f"invoke supply for real.", file=sys.stderr)

    message_id = f"verify-{uuid.uuid4().hex}"
    subject = os.path.basename(fixture_path)
    response = None
    payload = None
    try:
        print(f"Uploading fixture to s3://{bucket}/{message_id}")
        s3.put_object(Bucket=bucket, Key=message_id, Body=raw_message)
        try:
            response = lam.invoke(
                FunctionName=function_name,
                InvocationType="RequestResponse",
                Payload=json.dumps(ses_event(message_id, subject)),
            )
            payload = response["Payload"].read().decode()
            print(f"FunctionError: {response.get('FunctionError', 'none')}")
            print(f"Handler payload: {payload}")
        finally:
            if args.keep:
                print(f"Kept s3://{bucket}/{message_id}")
            else:
                s3.delete_object(Bucket=bucket, Key=message_id)
                print(f"Deleted s3://{bucket}/{message_id}")
    finally:
        if pausing:
            resume_forwarding(lam, function_name, original_invoke)
    if not response or response.get("FunctionError"):
        print("FAIL: the SES branch raised or failed to invoke", file=sys.stderr)
        return 1

    handler_response = json.loads(payload)
    if handler_response.get("statusCode") != 200:
        print(f"FAIL: handler returned {handler_response.get('statusCode')}: "
              f"{handler_response.get('body')}", file=sys.stderr)
        return 1

    body = json.loads(handler_response.get("body") or "null")
    actions = body if isinstance(body, list) else []
    pumps = [a.get("requested") for a in actions if isinstance(a, dict)]

    print(f"Expected action: {args.expect}; observed pumps: {pumps or 'none'}")
    if args.expect == "none" and pumps:
        print("FAIL: expected no supply call", file=sys.stderr)
        return 1
    if args.expect != "none" and args.expect not in pumps:
        print(f"FAIL: expected a '{args.expect}' pump action", file=sys.stderr)
        return 1

    print("PASS: delivered and parsed through the SES path")
    return 0


if __name__ == "__main__":
    sys.exit(main())
