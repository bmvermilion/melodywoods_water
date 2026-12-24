#!/usr/bin/env python3
"""Assert the deployed stack is the code this checkout would build.

Unit tests cannot see this: a stale ``.aws-sam/build`` or a deploy from the
wrong branch still yields a healthy-looking stack, just running old code. The
template records the git short SHA in ``BUILD_STAMP`` on every function, so this
compares that, the layer version, and the operational flags against the local
tree.

Exits non-zero and prints each mismatch.

Usage:
    .venv/bin/python scripts/verify_deploy.py --profile melody
"""

import argparse
import hashlib
import io
import os
import pathlib
import subprocess
import sys
import urllib.request
import zipfile

import boto3

FUNCTIONS = ("email", "supply", "tank88k", "healthcheck", "alert")
LAYER_CONTENT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                             "layers", "pysensaphone", "python")
LAYER_NAME = "pysensaphone-lib"
ALERT_TOPIC_NAME = "melody-woods-alerts"
NOTIFICATION_TOPIC_NAME = "melody-woods-notifications"


def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--profile", default=os.environ.get("AWS_PROFILE", "melody"))
    parser.add_argument("--region", default=os.environ.get("AWS_REGION", "us-east-1"))
    parser.add_argument("--stack", default="melody-woods-water")
    parser.add_argument("--expect-dry-run", choices=["true", "false"], default="false",
                        help="expected DRY_RUN value on the functions")
    parser.add_argument("--expect-log-retention", type=int, default=60,
                        help="expected CloudWatch log retention in days (0 to skip)")
    parser.add_argument("--skip-layer-digest", action="store_true",
                        help="do not download and compare the deployed layer's contents")
    return parser.parse_args(argv)


def git(*args):
    return subprocess.run(["git", *args], capture_output=True, text=True,
                          check=False, cwd=os.path.dirname(os.path.dirname(__file__)))


def local_stamp():
    """Short SHA, plus -dirty when the tree has uncommitted changes."""
    sha = git("rev-parse", "--short", "HEAD").stdout.strip()
    if not sha:
        return None, "not a git checkout"
    dirty = bool(git("status", "--porcelain").stdout.strip())
    return sha + ("-dirty" if dirty else ""), None


def _content_digest(entries):
    """SHA-256 over sorted (relative path, file hash) pairs."""
    digest = hashlib.sha256()
    for name, data in sorted(entries):
        digest.update(name.encode() + b"\0")
        digest.update(hashlib.sha256(data).digest())
    return digest.hexdigest()


def _skip(name):
    return "__pycache__" in name.split("/") or name.endswith(".pyc")


def local_layer_digest():
    root = pathlib.Path(LAYER_CONTENT)
    files = [(str(path.relative_to(root)), path.read_bytes())
             for path in root.rglob("*") if path.is_file() and not _skip(str(path.relative_to(root)))]
    return _content_digest(files), len(files)


def deployed_layer_digest(lam, layer_name, version):
    """Digest of the layer zip CloudFormation actually deployed.

    The stamp on the layer proves it was built from the right commit; this proves
    what is inside it, which the stamp cannot: layers/pysensaphone/python holds
    the credential blob, and that blob is not in any commit.
    """
    meta = lam.get_layer_version(LayerName=layer_name, VersionNumber=version)
    blob = urllib.request.urlopen(meta["Content"]["Location"], timeout=120).read()
    entries = []
    with zipfile.ZipFile(io.BytesIO(blob)) as archive:
        for item in archive.infolist():
            if item.is_dir() or _skip(item.filename):
                continue
            name = item.filename[len("python/"):] if item.filename.startswith("python/") else item.filename
            entries.append((name, archive.read(item)))
    return _content_digest(entries), len(entries)


def physical_names(cfn, stack):
    resources = cfn.describe_stack_resources(StackName=stack)["StackResources"]
    names = {r["LogicalResourceId"]: r["PhysicalResourceId"] for r in resources}
    missing = [f for f in FUNCTIONS if f not in names]
    if missing:
        raise SystemExit(f"Stack {stack} has no resources for {missing}")
    return names


def main(argv=None):
    args = parse_args(argv)
    session = boto3.Session(profile_name=args.profile, region_name=args.region)
    cfn = session.client("cloudformation")
    lam = session.client("lambda")

    expected_stamp, problem = local_stamp()
    if problem:
        raise SystemExit(f"Cannot determine the local revision: {problem}")

    names = physical_names(cfn, args.stack)
    versions = lam.list_layer_versions(LayerName=LAYER_NAME).get("LayerVersions", [])
    if not versions:
        raise SystemExit(f"No layer versions found for {LAYER_NAME}")
    newest = max(versions, key=lambda v: v["Version"])
    newest_layer = newest["Version"]
    # The stamp on the functions proves the handlers; this proves the layer that
    # goes with them came from the same build. Comparing only the version number
    # could not tell a rebuilt layer from a reused one.
    layer_description = newest.get("Description") or ""

    failures = []
    print(f"expected BUILD_STAMP: {expected_stamp}   newest layer version: {newest_layer}\n")
    print(f"layer {LAYER_NAME} v{newest_layer}: {layer_description}")
    if expected_stamp not in layer_description:
        failures.append(f"layer {LAYER_NAME} v{newest_layer} description is "
                        f"{layer_description!r}, which does not carry {expected_stamp!r} "
                        "(stale build, or the layer was not built from this commit)")

    if not args.skip_layer_digest:
        try:
            deployed_digest, deployed_files = deployed_layer_digest(lam, LAYER_NAME, newest_layer)
            local_digest, local_files = local_layer_digest()
        except Exception as exc:                       # network, S3, zip: report, do not crash
            failures.append(f"could not compare the layer's contents: {exc}")
        else:
            print(f"layer content: {local_files} files local, {deployed_files} deployed "
                  f"({local_digest[:12]}… / {deployed_digest[:12]}…)")
            if deployed_digest != local_digest:
                failures.append("the deployed layer's contents differ from "
                                f"{LAYER_CONTENT}: it was not built from this tree")
    print(f"{'function':10} {'stamp':18} {'layer':6} {'DRY_RUN':8} {'SUPPLY_INVOKE':14} last modified")
    for logical in FUNCTIONS:
        cfg = lam.get_function_configuration(FunctionName=names[logical])
        env = cfg.get("Environment", {}).get("Variables", {})
        layer_arn = (cfg.get("Layers") or [{}])[0].get("Arn", "")
        layer_version = int(layer_arn.rsplit(":", 1)[-1]) if layer_arn.count(":") else None
        stamp = env.get("BUILD_STAMP", "<missing>")

        print(f"{logical:10} {stamp:18} {str(layer_version):6} "
              f"{env.get('DRY_RUN', '-'):8} {env.get('SUPPLY_INVOKE', '-'):14} "
              f"{cfg['LastModified']}")

        if stamp != expected_stamp:
            failures.append(f"{logical}: BUILD_STAMP={stamp!r}, expected {expected_stamp!r}"
                            " (stale build, wrong branch, or deployed by hand)")
        if layer_version != newest_layer:
            failures.append(f"{logical}: layer version {layer_version}, newest is {newest_layer}")
        if logical != "alert" and env.get("DRY_RUN") != args.expect_dry_run:
            failures.append(f"{logical}: DRY_RUN={env.get('DRY_RUN')!r}, "
                            f"expected {args.expect_dry_run!r}")

    # An unconfirmed SNS email subscription silently delivers nothing, which is
    # the same class of failure as an unconfirmed receipt rule. The raw topic
    # must reach the formatter; only the notification topic sends email.
    sns = session.client("sns")
    topics = {t["TopicArn"].rsplit(":", 1)[-1]: t["TopicArn"]
              for t in sns.list_topics()["Topics"]}

    def check_topic(name, require_email=False, require_lambda=False):
        topic_arn = topics.get(name)
        if not topic_arn:
            failures.append(f"SNS topic {name!r} does not exist")
            return
        subs = sns.list_subscriptions_by_topic(TopicArn=topic_arn)["Subscriptions"]
        confirmed = [s for s in subs if s["SubscriptionArn"] != "PendingConfirmation"]
        print(f"\n{name}: {len(subs)} subscription(s), {len(confirmed)} confirmed")
        if not subs:
            failures.append(f"SNS topic {name!r} has no subscriptions")
            return
        if not confirmed:
            failures.append(f"SNS topic {name!r} has no confirmed subscription; "
                            "nothing will be delivered until the link is clicked")
            return
        if require_email and not any(s.get("Protocol") == "email" for s in confirmed):
            failures.append(f"SNS topic {name!r} has no confirmed email subscription")
        if require_lambda and not any(s.get("Protocol") == "lambda" for s in confirmed):
            failures.append(f"SNS topic {name!r} has no confirmed Lambda subscription")

    check_topic(ALERT_TOPIC_NAME, require_lambda=True)
    check_topic(NOTIFICATION_TOPIC_NAME, require_email=True)

    # An async invoke with no failure destination is discarded after two
    # retries, so the message that should have reached the alert path is gone.
    for logical in ("supply", "alert"):
        invoke_config = lam.get_function_event_invoke_config(FunctionName=names[logical])
        on_failure = invoke_config.get("DestinationConfig", {}).get("OnFailure", {})
        if not on_failure.get("Destination"):
            failures.append(f"{logical} has no async on-failure destination")

    if args.expect_log_retention:
        log_groups = session.client("logs")
        for logical in FUNCTIONS:
            group = f"/aws/lambda/{names[logical]}"
            found = log_groups.describe_log_groups(logGroupNamePrefix=group)["logGroups"]
            retention = found[0].get("retentionInDays") if found else None
            if found and retention != args.expect_log_retention:
                failures.append(f"{logical}: log retention {retention!r}, "
                                f"expected {args.expect_log_retention}")

    email_env = lam.get_function_configuration(
        FunctionName=names["email"])["Environment"]["Variables"]
    if email_env.get("SUPPLY_INVOKE", "").lower() != "true":
        failures.append(f"email: SUPPLY_INVOKE={email_env.get('SUPPLY_INVOKE')!r}, "
                        "expected 'true' (alert forwarding is paused)")

    sys.stdout.flush()
    if failures:
        print("\nFAIL: the deployed stack does not match this checkout:", file=sys.stderr)
        for failure in failures:
            print(f"  - {failure}", file=sys.stderr)
        return 1

    print("\nPASS: deployed stack matches this checkout")
    return 0


if __name__ == "__main__":
    sys.exit(main())
