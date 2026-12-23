# Melody Woods Water Project Context

## Project Overview
This project consists of two repositories:
1. **pysensaphone**: A Python library for interacting with the Sensaphone Sentinel REST API.
2. **melodywoods_water**: A collection of AWS Lambda functions (managed via SAM) that use `pysensaphone` to automate water system operations. This repo also owns the `Makefile`, the vendored Lambda layer, and CI.

A `pysensaphone` checkout sitting next to this repo (default `../pysensaphone`) is optional and only used by `make sync-layer` to refresh the vendored layer.

## Roadmap & Identified Changes

### pysensaphone
- [x] **Refactor Auth**: Removed the hardcoded password. The username defaults to the WorkMail address and can be overridden with `SENSAPHONE_USERNAME`.
- [x] **Standardize Logging**: Replaced `print()` calls with the standard `logging` library.
- [x] **Improve Packaging**: Created `pyproject.toml` and removed the legacy `setup.py`/`MANIFEST.in`.
- [x] **Security**: Cleaned up the library.
- [x] **API Error Handling**: Raise `SensaphoneAPIError` / `SensaphoneAuthError` instead of returning `False` or `None` from API helpers.
- [x] **History helper fixed for pandas >= 2**: `sensaphone_history.py` no longer uses `DataFrame.append` or chained assignment; `get_history()` returns merged rows again, raises `SensaphoneAPIError` for unknown devices/zones, returns an empty typed frame when the API has no records, and casts `device_id` to `int` so `json.dumps` accepts it.
- [x] **`parse_tank_level` sign fix**: the old regex stripped the minus sign, so a dropped 4-20mA loop reading `-10.360 Ft` became `+10.360` and looked like a plausible low tank. The sign is preserved now, which is what makes the `level <= 0` guard in `88k_tank` effective. Real occurrences: the 88kTank reported `-10.360` right after the 2026-12-17 modem reconnect, and its companion zone `88k level 1` sits at `-10.300`.

### melodywoods_water
- [x] **Lambda Layers**: Moved the library into a shared Layer to avoid bundling `.tar.gz` in every folder.
- [~] **Configuration**: Timers and tank thresholds come from SSM; device and zone names still live in the handlers. `DRY_RUN` and `SENSAPHONE_USERNAME` are environment variables.
- [x] **Shared Utilities**: Centralized timezone handling and scheduling logic.
- [x] **Inbound email channel**: SES only. The handler logs the Sensaphone `messageId` on every invocation and refuses a non-SES event with a 400. WorkMail code and references are gone (see the history note below).
- [x] **Spring pump**: Timer control remains available (`spring_*`), but it is not scheduled and email/power alerts intentionally do not trigger it. The `Spring Pump` relay lives on the **TreatmentPlant** sentinel, not on a device named `spring`, so an event must carry `sentinel_name: TreatmentPlant` to resolve.
- [x] **Well #5 is monitored, not controlled**: its sentinel has no output zone (meters, level, pump current, temperature only), so `well5-timer` is disabled and enabling it would only log a 404. Recorded so the disabled schedule is not mistaken for something that works.

### Infrastructure Migration
- [x] **Amazon WorkMail Deprecation**: Amazon WorkMail is being discontinued on March 31, 2027.
    - [x] Implement the SES inbound path alongside WorkMail.
    - [x] Grant the email role `workmailmessageflow:GetRawMessageContent` for the legacy path.
    - [x] Log the inbound channel and message id (`channel=ses|workmail`), so duplicate deliveries are visible.
    - [x] Add `scripts/verify_ses_path.py` + `make verify-ses` to push synthetic alerts through the SES path. It pauses `SUPPLY_INVOKE` on the email function for the run and restores it afterwards, so no pump is touched and no `DRY_RUN` deploy is needed.
    - [x] Retire WorkMail: the invoke permission and the `workmailmessageflow` policy are gone from `template.yaml`.
    - [x] Disable the `WorkmailAction` receipt rule (out-of-band, 2026-12-21, before deploying the template change). Re-enable with `aws ses update-receipt-rule` if a revert is ever needed.
    - [ ] Delete the WorkMail organization once nothing writes to the mailbox.
    - The handler's WorkMail branch was **deleted** (2026-12-22), not kept: by then it could not run (rule disabled, `workmailmessageflow` permission removed), so it was dead code that advertised a rollback that no longer existed. Reverting now means restoring the permission, the receipt rule and the branch.
    - **Alerts are authenticated**: the alert body names the device, so the handler acts only when both the SES envelope `mail.source` and the parsed `From:` are `alerts@sensaphone.net` (`ALERT_SENDERS`). Verified against the six real alerts in the email bucket, 2026-12-17: `Return-Path: <alerts@sensaphone.net>`, `Received-SPF: pass`, `DKIM d=sensaphone.net`. A refusal emits `RejectedSender` and pages. Residual risk: the receipt rule does not reject on SPF/DMARC, so this is as strong as the address being unspoofable at the receiver — check that out of band.
    - **The invoke permission existed in two places.** `PermissionToCallLambdaAbove` came from `template.yaml` (removed by PR #5). A second, hand-added resource-policy statement `AllowWorkMail` (`Principal: workmail.<region>.amazonaws.com`, `Condition: ArnLike AWS:SourceArn ...organization/*`) was created by the WorkMail console integration and was not managed by the template; `sam deploy` left it in place. It was removed manually on 2026-12-21 with `aws lambda remove-permission --statement-id AllowWorkMail`. After that the email function's only resource policy is SES — check with `aws lambda get-policy --function-name <email>`. Restore it, if ever needed, with `aws lambda add-permission --statement-id AllowWorkMail --principal workmail.<region>.amazonaws.com --action lambda:InvokeFunction --source-arn 'arn:aws:workmail:<region>:<account>:organization/*'`.

### Inbound Email Findings (verified 2026-12-16)
The SES receipt rule set `INBOUND_MAIL` is active and held **two enabled rules that both fired on the same mail**:
1. `DirectToLambdaRule` (`controls@melodywoodscontrols.awsapps.com`) → S3 save **and** a direct Lambda invoke.
2. `m-e013d6e5...` (whole domain) → `WorkmailAction`, and WorkMail then invoked the Lambda.

Consequences, before the retirement:
- Every Sensaphone alert was processed **twice**, one second apart. A real alarm would invoke `supply` twice; the second call is a no-op because the requested value already matches.
- The pre-2026-11-24 handler could not parse SES events (`KeyError: 'bucketName'`), which masked the duplication: only WorkMail worked.
- The receipt rules are **not in `template.yaml`**, so the cutover is an out-of-band rule-set edit, not a deploy.

SES-only handling was verified on 2026-12-17: six real alerts, each with an S3 object written by the rule at the same timestamp, no `WorkmailAction` call, ~1.4 s slower for the extra STS+S3 round trip, and zero errors.

The `WorkmailAction` rule was **disabled on 2026-12-21**, leaving `DirectToLambdaRule` as the only matching rule. Note that `DirectToLambdaRule` is recipient-specific (`controls@...`), so mail to any other address in the domain is now accepted and dropped.

### Monitoring & Alerting
- [x] Alert on failures of the automation itself, not on system behaviour (that is already handled by the logic and arrives as Sensaphone email).
- [x] SNS topic `melody-woods-alerts` with an email subscription, defined in `template.yaml`. An unconfirmed subscription delivers nothing; `make verify-deploy` fails while it is pending.
- [x] Alarms: handler errors, EventBridge `FailedInvocations`, heartbeat on `supply`/`tank88k` invocations, refused actuation, unreadable alert email, forwarding paused, missing SSM parameter, Sensaphone auth failure.
- [x] Hourly canary (`healthcheck/`): reads `system_status`, asserts the expected device names and a numeric `88k Level`, parses known chlorine-low and power-off bodies, asserts the SES receipt rule still invokes the handler and still saves to the expected bucket, and publishes `CanarySuccess`. Catches parser drift, a silently failing login and receipt-rule drift -- all of which return 200 "No action required" or nothing at all. Deliberately ignores device online/power state and a 0 level reading: those are Sensaphone's alarms and the handlers' problem.
- [x] **Creating an alarm that has `OKActions` sends one OK notification per alarm, at creation.** CloudWatch transitions a new alarm INSUFFICIENT_DATA -> OK, and `TreatMissingData: notBreaching` makes that a real transition, so the OK action fires. Three new alarms in one deploy means three "OK:" emails minutes after the deploy, with nothing wrong. Expected; do not chase it.
- [x] Code-side signals use the Embedded Metric Format (`pysensaphone/metrics.py`): `RefusedActuation`, `BadEmail`, `ForwardingPaused`, `MissingParameter`, `AuthFailure`. No `AWS::Logs::MetricFilter` resources remain, so a reworded message cannot disable an alarm.
- [x] Async `email -> supply` invocations have an `OnFailure` destination on the alert topic (max 2 retries, events older than an hour dropped).
- [x] Log retention is 60 days, applied by `make log-retention` after each deploy.

#### Decisions (do not re-litigate without new information)
- **Log retention stays scripted, not declarative.** The groups are created implicitly by Lambda, so putting them in the template needs a one-time CloudFormation IMPORT on a live stack; pointing the functions at new group names would work but breaks `sam logs` and therefore `make logs-*`. Drift is already covered: `make verify-deploy` fails if any group's retention differs from the expected value. Revisit only if retention settings start changing often.
- **Won't do: detecting that no alert email arrived at all.** Real alarms are months apart, so any "no email in N days" threshold is either uselessly loose or permanently noisy, and nothing on our side can know an email *should* have arrived. The canary covers the failure we can see - the receipt rule no longer invoking, or the parser no longer matching. If this is ever needed, the only honest version is Sensaphone sending a periodic check-in that we then expect.

### Dry Run Semantics
`DRY_RUN=true` means **no Sensaphone writes at all**, including safety paths.
`88k_tank`'s power-out shutoff used to write unconditionally; it now logs
`DRY RUN: Would have shut off ...` and returns 503 with `[DRY RUN]` in the
message. `tests/unit/test_tank_logic.py` covers both the live and dry-run
branches. Reads (login, `system_status`) and the SSM session cache write still
happen in dry run.

### Alert Behavior Decisions
- **No `intermittent_pumping` trigger**: the reason type was documented as live but nothing ever emitted it; the branch and its fixture were deleted (2026-12-22) so it is not mistaken for a working path.
- **Well #3 chlorine**: not used. The handler intentionally ignores Well #3 chlorine alarms; `tests/unit/test_email_logic.py` asserts that no supply call is made.
- **Zero/negative chlorine**: ignored on purpose. A Treatment Plant reading of `0` or below is treated as a wiring fault or power-loss artifact, not a low-chlorine alarm.
- **Chlorine interlock in `supply`** (added after review): a pump is never *started* while `TP Chlorine Barrel Level` is at or below `chlorine_min_level` (SSM, default 0.5 Gal = Sensaphone's own alarm point), and never while that level is unreadable or the zone is missing. The refusal emits `ChlorineBlocked` and pages. This is a start gate on the live reading, not a latch: no state, nothing to clear, and it catches the restart paths the alert cannot (the daily timer, and the power-restored email). `0`/negative blocks here even though the email path ignores it, because on a start "unknown" is not "fine". The off direction is never gated. Well #3 has no chlorine sensor; chlorine is dosed only at the Treatment Plant.
- **No low-level override**: do not add "turn the 5hp pump on whenever the level looks low". It was removed once already (`a25009f`, 2021) and must not come back. A falling level is not evidence that water is needed: during a burst pipe or a planned isolation between the TP and the 88k, the level drops while the pump must stay off. Pumping is therefore only ever driven by the scheduled night window (21:00-07:59) plus the operator, never by a low-level trigger.
- **Faults are handed to a human**: offline sentinel, invalid level, no AC, or no power all stop the pump and leave the site for manual operation. There is no latch -- the guards are re-evaluated per run -- so the schedule resumes on its own once readings look sane again.

### Offline Sentinel Guards (added 2026-12-18 after a real incident)
An offline Sensaphone sentinel keeps returning its **last known** values: `is_online` flips to `false`, but `power_value` stays `"On"`, and the tank level and `A/C Pwr` voltage freeze.

**Incident**: 2026-12-14 21:05 UTC the `88kTank` went offline at 22.886 Ft with `power_value="On"` (its DSL/fiber modem needed a reboot; the site had power the whole time). The 9 PM job fired three nights running (`12-15`, `12-16`, `12-17` 05:00 UTC), each turning the 5 hp pump ON against frozen data. `88k Meter` advanced 391,824 → 394,861 Gal (3,037 Gal) and the tank came back online at 23.709 Ft — above the 23.3 Ft high limit. The "power off → shut off" rule never fired because `power_value` never said `"Off"`.

**Backfilled history** (the sentinel logs locally and uploads on reconnect) shows the cloud's cached level was not just stale but *wrong by 1.1 Ft*: while the API reported 22.886 Ft flat, the real level rose to **24.03 Ft** — at or above the top of the sensor range — and stayed there for two days. `A/C Pwr` in the history stayed 117–122 V throughout, confirming the site itself was fine. Conclusion: from the cloud payload alone a comms-only outage is **indistinguishable** from a dead site, so the only safe policy is "offline → do not run the pump".

**Rules now enforced**:
- `88k_tank`: TP offline → refuse to actuate (503). 88kTank offline → never command ON, and stop the pump if it is running (503). A level reading `<= 0` is treated the same way and is, by decision, a **sensor fault rather than an empty tank**: the automation stops and a person inspects and runs the site manually.
- `88k_tank`: only the **pump site's** power gates the pump. The 88k's own `power_value` / `A/C Pwr` are logged (warning) but do not block: the tank runs on battery/UPS, so an online sentinel reporting a plausible level is still trustworthy. An earlier version stopped the pump below 90 V A/C; that was dropped because it fails closed on a signal the pump does not depend on.
- `88k_tank`: the 9 PM ON branch requires `0 < level < shutoff_level`; it used to fire unconditionally. A tank already at the high limit is skipped with `9PM ON skipped`.
- `88k_tank`: the night fill window is 21:00-07:59 and is evaluated on hourly runs too, so a blocked 9 PM attempt recovers the same night. It stays gated below `shutoff_noon_level` (22.8), which prevents an hourly on/off cycle after a high-limit shutoff.
- `supply`: an offline device is never turned ON; turning it OFF is still allowed, and so is turning it off while its `power_value` reads Off (the power gate only guards ON -- a relay left at On re-energizes when AC returns).
- `88k_tank`: `power_value` is normalised and **anything other than `On` is power-out** -- shut the pump off and return 503. It used to branch on the exact string `"Off"`, so `"Unknown"`, `null` or `"on"` fell through and silently discarded an already-decided high-limit shutoff.
- **Discovery is alarmed**: `find_device`/`find_zone` failures in `supply` and `88k_tank` return a 404, which is a normal-looking result and used to page nobody. They now emit `DiscoveryMiss` (`pump-target-not-found`), so a renamed relay, a renamed sentinel, or a pump the sentinel does not have (Well#5) becomes visible instead of the handler quietly doing nothing. The canary asserts the same zone names at rest.

Note the guards key off `is_online`, not `power_value`, because the API cannot be trusted to clear `power_value` when a sentinel drops off the network.

### Session handling
- Every API call goes through `sensaphone_auth.with_session`, which retries once after a re-login if the server rejects the cached session. The cache holds one session for four functions with no lock, so a revocation or a conflicting login would otherwise fail a relay change and keep failing on every retry until the cached expiry passed. A test in each handler asserts both the read and the write use it.
- Expiries are written with an explicit UTC offset; legacy naive entries are still read as local time.
- The error contract is "raise": `SensaphoneAPIError` / `SensaphoneAuthError`. The old `data['result']['success']` branches were deleted — an API failure propagates and pages through `handler-errors`.

### Deployment Details
- **Makefile**: repo root (`make build`, `make deploy`, `make test`)
- **Vendored layer**: `layers/pysensaphone/python`; update with `make sync-layer`
- **Dry run**: `make deploy DRY_RUN=true`
- **Provenance**: `make deploy` passes `BUILD_STAMP` (git short SHA, `-dirty`
  when the tree is not clean) into the template, which sets it as an environment
  variable on every function **and** on the layer description. `make verify-deploy`
  compares both stamps plus `DRY_RUN` / `SUPPLY_INVOKE`, so a stale
  `.aws-sam/build` or a deploy from the wrong branch is caught — the layer version
  number alone could not tell a rebuilt layer from a reused one. The running
  library also reports `library_version` in every handler result body.
- **SSM read scope**: each function is granted `ssm:GetParameter` on the
  parameters it reads only (supply: the six timers + `chlorine_min_level`; tank88k:
  the two thresholds; healthcheck: the session cache). The previous
  `ParameterName: "*"` let all three read every parameter in the account. A name a
  function cannot read falls back to its hardcoded default and emits
  `MissingParameter`, which pages — so add new parameters to the template list.
- **SAM Stack**: `melody-woods-water`
- **Region**: `us-east-1`
- **Profile**: `melody`
- **S3 Bucket**: `aws-sam-cli-managed-default-samclisourcebucket-1tvhxb0ku4qj7`
- **External**: KMS key, SSM parameters, the SES receipt rule set, and the encrypted credential blob. WorkMail is retired. See the README.

## CI
- `melodywoods_water`: GitHub Actions runs `make lint test-unit`.
- `pysensaphone`: GitHub Actions installs the package and runs its unit tests.

### Alarm hygiene and layer provenance (2026-12-23)
- **A deliberate pause marks itself.** `scripts/verify_ses_path.py` sets `SUPPLY_INVOKE_MAINTENANCE` to the current epoch timestamp alongside `SUPPLY_INVOKE=false`, and the handler then does not emit `ForwardingPaused`. The value is the epoch it paused, and it is believed for 15 minutes, so a run killed between pausing and restoring pages instead of silencing the alarm. Before this, every `make verify-ses` run — the tool the README tells you to run — tripped `alert-forwarding-paused`, which trains people to ignore it. A pause set any other way, including one somebody forgot, still pages within the hour.
- **Two alarms on `ChlorineBlocked`, on purpose.** `pump-refused-no-chlorine` fires once when the barrel first runs low; `pump-still-blocked-no-chlorine` fires when the same metric has data in eight consecutive hourly periods, i.e. the barrel was never refilled and the tank is draining. Do not collapse them: one is "inspect now", the other is "this has been going on all night".
- **`verify-deploy` downloads the deployed layer and compares its contents** with `layers/pysensaphone/python` — same file list, same bytes. The stamp proves which commit built the layer; this proves what is inside it, which matters because the credential blob ships in that directory and is in no commit. `--skip-layer-digest` exists for when the download cannot happen, and says so in the output rather than passing silently.
