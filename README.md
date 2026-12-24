# Melody Woods Water Automation

This serverless application automates the water extraction and distribution
system for Melody Woods Water Company using AWS Lambda and Amazon EventBridge.

## Core Functions

### 1. 88k Tank Control (`tank88k`)
Autonomous management of the main 88k storage tank.

- **Fill Schedule**: Turns the 5hp pump on at 9:00 PM Pacific. Two UTC cron
  entries cover PST and PDT.
- **Level Optimization**:
  - Shuts off above **23.3 ft** (safety high).
  - Shuts off above **22.8 ft** between noon and 9:00 PM (peak-hour savings).
  - Turns on below **22.8 ft** during the night fill window (21:00-07:59). The
    hourly run checks the same window, so a blocked 9 PM attempt (offline
    sentinel, invalid level) still recovers that night instead of waiting for
    the next one.
  - There is deliberately **no low-level override**. A falling level does not
    mean water is needed: during a burst pipe or an isolation between the TP and
    the 88k the level drops while the pump must stay off.
- **Monitoring**: Hourly check at 5 minutes past the hour. The relay is only
  written when the output actually has to change, so a 10-hour fill is one write
  rather than one per hourly run.
- **Offline safety**: If the Treatment Plant or 88kTank sentinel is offline the
  handler refuses to actuate; a running pump is commanded off when the tank is
  offline or its level reading is not a positive depth. A level of `0` or below
  is treated as a **sensor fault, not an empty tank** -- the automation stops and
  the site needs to be inspected and run manually. The 88k's own utility power is
  logged but does not stop the pump: the site runs on battery/UPS, so a live level
  is still trustworthy. Only the Treatment Plant's power gates the pump, and
  **any** value other than `On` (including an unexpected or missing one) is
  treated as power-out: the pump is shut off and the run returns 503, so a casing
  change or a new state in the API can never silently skip the shutoff.
- **Level check before starting**: the 9 PM ON only fires when the (live) level
  is below the high limit. An offline sentinel reports its last known level
  forever, so the cloud payload cannot distinguish "modem rebooted" from "site
  is dead" -- both look like frozen values with `power_value: "On"`.
- **Thresholds**: Read from SSM (`shutoff_level_88k`, `shutoff_noon_level_88k`)
  with the values above as fallbacks.

### 2. Water Extraction (`supply`)
Scheduled control of the supply pumps.

- **Timers**: Runs every 15 minutes and compares Pacific time against
  `well3_on` / `well3_off` in SSM. The window opens *at* the configured time and
  stays open for 15 minutes, so a delayed run still acts but nothing switches
  early. Well #5 and the spring use the same timer pattern (`well5_*`,
  `spring_*`). The Well #5 schedule is disabled in the template; the spring is
  not scheduled, and email/power alerts do not trigger it. Well #5's Sentinel
  reports meters, level, pump current and temperature but has **no output
  zone**: it is monitored, not controlled, and enabling `well5-timer` would only
  log a 404.
- **Flexible Scheduling**: Adjust the SSM timers instead of redeploying.
- **Chlorine interlock**: A pump is never started while the Treatment Plant
  chlorine barrel (`TP Chlorine Barrel Level`) is at or below
  `chlorine_min_level` (SSM, default 0.5 Gal -- Sensaphone's own low-level alarm
  point), and never while that level is unreadable or the zone is missing. The
  check reads the same `system_status` the handler already fetched, so it costs
  no extra API call. It needs no latch: it is re-evaluated on every start, so
  neither the daily timer nor a power-restore email can resume a well with an
  empty barrel. A refusal emits `ChlorineBlocked` and pages a human. Turning a
  pump **off** is never blocked by any of these gates.
- **Alerts**: Handles `email_alarm` events from the email handler. Alerts
  currently act on Well #3 only. A refused ON outside the daily window is
  recorded as `AlertOutsideWindow` (metric only: refusing is usually correct).

### 3. Safety Alert Handler (`email`)
Reacts to Sensaphone alarm emails.

- **Chlorine Safety**: A low-chlorine alarm from the Treatment Plant shuts off
  Well #3. Well #3 chlorine alarms are not currently used and are ignored. A
  reading of `0` or below is treated as a wiring/power artifact and ignored.
- **Power Protection**: Power loss at the Treatment Plant or Well #3 shuts off
  Well #3. Power restoration resumes it, subject to the Well #3 daily window and
  to the supply-side chlorine interlock -- this alert is the immediate stop, the
  interlock is what prevents a restart.
- **Trigger**: The function is invoked by an SES receipt rule, and only by that.
  A non-SES invocation is refused with a 400. The trigger is not created by this
  template; see [External setup](#external-setup).
- **Authentication**: the alert body names the device, so it is only read when
  *both* the envelope MAIL FROM SES recorded and the parsed `From:` are
  `alerts@sensaphone.net` (`ALERT_SENDERS` in `email/app.py`). Otherwise the
  handler returns 403 and emits `RejectedSender`, which pages -- the likely cause
  is Sensaphone changing address, which would otherwise silence the chlorine and
  power shutoffs. Forging the address needs control of sensaphone.net, which is
  SPF- and DKIM-aligned. Verify the receipt rule still enforces that at the
  receiver; the handler cannot.
- **Logging**: the Sensaphone `messageId` is logged on every invocation; see
  [Verifying the email path](#verifying-the-email-path).

## Technical Architecture

- **Language**: Python 3.11
- **Shared Library**: Lambda layer vendored at `layers/pysensaphone/python`,
  synced from the `pysensaphone` repo with `make sync-layer`. The layer is pure
  Python; `make build` strips local `cpython-3.x` extensions so a 3.12 build
  never ships to the 3.11 runtime.
- **Infrastructure**: AWS SAM (Serverless Application Model)
- **Triggers**: EventBridge Schedules (cron) and inbound email via SES.

## Development & Operations

Run these from the repo root:

- `make build`: Lint and build the app with the vendored layer.
- `make sync-layer`: Copy the library from `../pysensaphone` into the vendored
  layer. Review and commit the diff before deploying.
- `make deploy`: Build, lint, test, and deploy. Prompts for changeset
  confirmation, and refuses to run on a dirty working tree so the deployed code
  always matches a commit. `make deploy ALLOW_DIRTY=1` overrides that and records
  the build stamp as `<sha>-dirty`.
- `make deploy DRY_RUN=true`: Deploy with Sensaphone writes disabled.
- `make test`: Unit tests plus integration smoke tests (integration self-skips
  without Docker/SAM).
- `make test-unit`: Fast unit tests only.
- `make verify-ses`: Deliver the fixtures in `events/email_ses_*.eml` through
  the real SES path (S3 upload + SES-shaped invoke), with `SUPPLY_INVOKE=false`
  temporarily set on the email function so no pump is touched.
- `make verify-deploy`: Prove the deployed stack matches this checkout -- the
  `BUILD_STAMP` git revision on every function, the same stamp on the layer's
  description, that the deployed layer's **contents** match
  `layers/pysensaphone/python` file for file (the stamp cannot see inside it, and
  that directory holds the credential blob), and the `DRY_RUN` / `SUPPLY_INVOKE`
  flags. `make deploy` records the stamp (with a
  `-dirty` suffix if the tree was not clean).
- `make logs-supply`: Tail live logs for the supply function.
- `make clean`: Remove build artifacts and `__pycache__` directories.

## Verifying the email path

The SES branch reads the raw message from the email bucket under the SES
message id, so it can be exercised without SES or the receipt rules, and
without a dry-run deploy of the scheduled handlers:

```bash
make verify-ses
```

Each run uploads an `events/email_ses_*.eml` fixture under a throwaway key,
invokes the `email` function synchronously with an SES-shaped event, asserts the
handler took the expected action (`off`, `off`, `on`, `none` for chlorine-low,
power-off, power-restored, real-level-alarm), then deletes the object. The message id appears in
`make logs-email` as `messageId=...`.

No pump is touched: the email function's `SUPPLY_INVOKE` variable is set to
`false` (with `SUPPLY_INVOKE_MAINTENANCE` set to the current epoch timestamp, so this deliberate pause does not
raise `alert-forwarding-paused`) for the duration and restored afterwards; the marker is a timestamp believed for 15 minutes.
**Forwarding is genuinely off
during that window**, so a real Sensaphone alarm arriving in the few seconds of a
run is parsed and logged but not actioned -- run it when alarms are unlikely. Any
`make deploy` resets `SUPPLY_INVOKE` to `true` from the template, so a paused
deployment does not survive the next deploy. Set `SUPPLY_INVOKE` to `false` by
hand to pause alert forwarding during maintenance; the handler logs a warning
and reports the forward as a non-success (`forwarded: false`) while paused.

## Monitoring and alerts

Everything here lives in `template.yaml` so it cannot drift the way the SES
receipt rules did. CloudWatch alarms and async failures publish to the raw SNS
topic `melody-woods-alerts`. The `alert` formatter Lambda adds the alarm
description, recent matching log lines, or the async error and stack trace, then
republishes to `melody-woods-notifications`, which carries the email
subscription. The raw topic has no email subscription, so a formatter bug cannot
silently change what the email looks like.

**Confirm the subscription.** SNS emails a confirmation link on the first deploy;
until it is clicked the notification topic delivers nothing and every alarm is
silent. `make verify-deploy` fails while the notification subscription is
unconfirmed. The formatter's own OnFailure destination republishes the raw event
to the notification topic if formatting fails after its retries, and the
`alert-formatter-errors` alarm publishes straight to that topic so a broken
formatter is not required to report its own breakage.

| alarm | fires when | what it means |
|---|---|---|
| `handler-errors` | `supply`, `tank88k` or `email` raises in 5 min | unhandled exception (the November `KeyError` would have caught). The canary is not in this alarm: its crashes are covered by `canary-failing` |
| `schedule-failures` | EventBridge fails to invoke | the automation is not being triggered at all |
| `supply-not-running` | < 2 runs in an hour | the 15-minute timer stopped |
| `tank88k-not-running` | < 1 run in an hour | the hourly check and 9 PM fill stopped |
| `pump-refused-to-run` | `RefusedActuation` metric | the 88k declined to run the pump: tank or pump-site sentinel offline, or invalid level |
| `pump-target-not-found` | `DiscoveryMiss` metric | a handler could not find a device or zone it looks up by name, so it did nothing (a rename, or a pump the sentinel does not have) |
| `alert-email-unreadable` | `BadEmail` metric | an alarm email arrived and could not be read, so it was dropped |
| `alert-sender-rejected` | `RejectedSender` metric | an alert arrived from a sender that is not `ALERT_SENDERS`: Sensaphone changed address, or spoofing |
| `alert-forwarding-paused` | `ForwardingPaused` metric | forwarding left paused after maintenance or a `verify-ses` run |
| `pump-refused-no-chlorine` | `ChlorineBlocked` metric | a pump was not started: the TP chlorine barrel was empty or unreadable |
| `pump-still-blocked-no-chlorine` | `ChlorineBlocked` for 8 consecutive hours | the barrel is still low and the 88k tank is draining with nothing filling it |
| `ssm-parameter-missing` | `MissingParameter` metric | a timer or threshold fell back to its hardcoded value |
| `sensaphone-auth-failing` | `AuthFailure` metric, 5 min | login is broken: every API call will fail on the next run |
| `canary-failing` | hourly canary published 0, or nothing | the automation can no longer read Sensaphone or no longer parses its alerts |
| `alert-formatter-errors` | the formatter Lambda raises in 5 min | an alert may have been delivered as raw JSON or not at all; check `make logs-alert` |

The code-side signals (`RefusedActuation`, `BadEmail`, `ForwardingPaused`,
`MissingParameter`, `AuthFailure`) are emitted by the code itself using the
Embedded Metric Format (`pysensaphone/metrics.py`). There are no log filter
patterns, so rewording a message cannot silently disable an alarm -- two of those
messages live in the shared library, where a refactor would have broken the
filters unnoticed.

**The canary** (`healthcheck/`) runs hourly and answers one question: can this
stack still read Sensaphone and still understand an alert? It checks that the
expected device names come back, that `88k Level` has a numeric reading, and that
known chlorine-low and power-off bodies still parse -- plus that the SES receipt
rule still invokes the handler and still saves to the expected bucket. Those are
the failures that return HTTP 200: a login that succeeds into an empty response,
or a parser that stops matching so every alert becomes "No action required". It
publishes `CanarySuccess` to `MelodyWoodsHealth`; a failure publishes 0, and a
crash publishes nothing, which the alarm treats as breaching.

Two supporting settings:

- **Async failures**: `supply` has an `OnFailure` destination pointing at the
  alert topic. The alert handler invokes it asynchronously; without this a failed
  invocation is retried twice and then discarded, leaving only a log line. Events
  older than an hour are dropped rather than retried late.
- **Log retention**: 60 days, applied by `make log-retention` (called at the end
  of `make deploy`, `LOG_RETENTION_DAYS` to change). The log groups are created
  implicitly by Lambda, so adopting them into the template needs a CloudFormation
  import; until then this is the reproducible alternative to a console edit, and
  `make verify-deploy` fails if a group's retention drifts from the expected
  value.

Deliberate omissions: nothing alerts on *system behaviour* — power loss,
offline sentinels and level alarms are handled by the logic and already arrive
as Sensaphone email. The canary ignores device online/power state for the same
reason, and does not treat a 0 level reading as a canary failure. Alarms notify
on state transitions only, so a sustained fault (an hour of refused runs) pages
once rather than every run. The formatter sends **OK** only when the alarm's
previous state was `ALARM` and the state reason contains a real datapoint: an
alarm that clears because no invocations or metrics arrived (for example,
nothing ran) produces no email. A recovery email says the next run succeeded and
includes the matching success log line.

## Email history: WorkMail retired

Alerts arrive through SES only. WorkMail was retired because its receipt rule
invoked the handler a second time for every alert, which doubled the reads and
hid which channel was carrying traffic; it was disabled on 2026-12-21 and its
invoke permission removed.

The WorkMail code path is **gone** as well, not kept as a fallback. By then it
could not run -- its receipt rule was disabled and the
`workmailmessageflow:GetRawMessageContent` permission had been removed -- so it
would have failed with `AccessDenied` if anything had invoked it, while
advertising a rollback that no longer existed. Reverting would mean re-adding the
permission, the receipt rule and the branch, which is a change to review and
test, not a console toggle.

One thing still outstanding: the WorkMail organization. The alerts are addressed
to a WorkMail-domain address that is separately verified in SES, so inbound mail
does not need the organization -- but confirm `aws ses list-identities` still
shows it after any deletion before assuming alerts will keep arriving.

## Safety: Dry Run Mode

`DryRun` defaults to `false`, so a normal deploy makes live pump changes. Use
dry-run mode during maintenance to log intended changes without touching the
pumps:

```bash
make deploy DRY_RUN=true
```

## External setup

The template assumes these already exist in the AWS account:

- **KMS key** for `encrypted_controls.pem`. The `KmsKeyId` default is the
  Melody Woods key ID; the ARN is built at deploy time from the target
  account, region, and partition. Override the key ID for another account.
- **SSM parameters** read by the handlers:
  - Timers: `well3_on`, `well3_off`, `well5_on`, `well5_off`, `spring_on`,
    `spring_off` (spring is not currently scheduled)
  - Tank thresholds: `shutoff_level_88k`, `shutoff_noon_level_88k`
  - Chlorine interlock: `chlorine_min_level` (defaults to 0.5 Gal if absent, and
    raises `ssm-parameter-missing` until it is created)
  - `/sensaphone/session` is a SecureString cache created by the functions.
- **Encrypted credential blob** at
  `layers/pysensaphone/python/pysensaphone/encrypted_controls.pem`. It is not
  committed; `make sync-layer` copies it from the library checkout. `make
  build` and `make deploy` fail if it is missing.
- **Email trigger**: the SES receipt rule set must hold one rule with both an
  S3 action (bucket `melody-woods-water-emails-<account-id>`) and a Lambda
  action targeting this function. The handler reads the raw message back from
  that bucket using the SES message ID as the object key, so the S3 action must
  come first and the bucket policy must allow `ses.amazonaws.com` to write.
  WorkMail is no longer used; see [Retiring WorkMail](#retiring-workmail).
- **Login name**: `SENSAPHONE_USERNAME` is set in `template.yaml`; update it
  there if the Sensaphone account address changes.
