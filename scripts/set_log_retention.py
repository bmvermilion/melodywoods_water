#!/usr/bin/env python3
"""Apply CloudWatch log retention to every function's log group.

The log groups are created implicitly by Lambda, so they cannot simply be added
to the template: CloudFormation would collide with the existing resources and
adopting them needs an import. This runs after each deploy instead, which keeps
the setting reproducible and reviewed rather than a console edit.

Usage:
    .venv/bin/python scripts/set_log_retention.py --profile melody --days 60
"""

import argparse
import os
import sys

import boto3

FUNCTIONS = ("email", "supply", "tank88k", "healthcheck", "alert")


def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--profile", default=os.environ.get("AWS_PROFILE", "melody"))
    parser.add_argument("--region", default=os.environ.get("AWS_REGION", "us-east-1"))
    parser.add_argument("--stack", default="melody-woods-water")
    parser.add_argument("--days", type=int, default=60)
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    session = boto3.Session(profile_name=args.profile, region_name=args.region)
    cfn = session.client("cloudformation")
    logs = session.client("logs")

    resources = cfn.describe_stack_resources(StackName=args.stack)["StackResources"]
    names = {r["LogicalResourceId"]: r["PhysicalResourceId"] for r in resources}

    failures = 0
    for logical in FUNCTIONS:
        function_name = names.get(logical)
        if not function_name:
            print(f"{logical}: not in stack {args.stack}")
            failures += 1
            continue
        group = f"/aws/lambda/{function_name}"
        try:
            logs.put_retention_policy(logGroupName=group, retentionInDays=args.days)
            print(f"{logical}: {group} retention -> {args.days} days")
        except logs.exceptions.ResourceNotFoundException:
            # No invocations yet, so Lambda has not created the group.
            print(f"{logical}: {group} does not exist yet, skipped")

    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
