# Makefile for Melody Woods Water Automation

.PHONY: build deploy test test-unit test-integration lint check-git check-layer strip-local-binaries sync-layer dry-run verify-ses verify-deploy log-retention logs-supply logs-tank logs-email logs-alert logs-canary clean

# Default AWS Profile and Stack Name
PROFILE ?= melody
STACK_NAME ?= melody-woods-water

# Prefer a local virtualenv, fall back to tools on PATH.
VENV ?= $(firstword $(wildcard .venv ../.venv))
PYTHON ?= $(if $(VENV),$(VENV)/bin/python3,python3)
SAM ?= $(if $(VENV),$(VENV)/bin/sam,sam)
CFN_LINT ?= $(if $(VENV),$(VENV)/bin/cfn-lint,cfn-lint)

# Sibling checkout of the library used by sync-layer. When absent (CI or a
# standalone clone) the vendored layer is used as-is.
PYSENSAPHONE_DIR ?= ../pysensaphone

# Set SKIP_INTEGRATION=1 to run only fast unit tests.
SKIP_INTEGRATION ?= 0

# Set DRY_RUN=true to deploy with Sensaphone writes disabled.
DRY_RUN ?= false

# Set ALLOW_DIRTY=1 to deploy a tree that is not committed (the stamp is then
# recorded with a -dirty suffix instead of being caught by check-git).
ALLOW_DIRTY ?= 0

# CloudWatch log retention applied after each deploy (see scripts/set_log_retention.py).
LOG_RETENTION_DAYS ?= 60

# Address subscribed to the alert SNS topic. Required on the first deploy after
# monitoring was added; afterwards CloudFormation keeps the existing value, so
# it can be left unset. SNS sends one confirmation email that must be clicked.
ALERT_EMAIL ?=

# Recorded in BUILD_STAMP so 'make verify-deploy' can prove what is running.
# The -dirty suffix means the deployed code is not exactly any commit.
BUILD_STAMP ?= $(shell git rev-parse --short HEAD 2>/dev/null)$(shell \
	test -z "$$(git status --porcelain 2>/dev/null)" || echo -dirty)

# Fail fast on syntax errors before anything reaches AWS.
lint:
	@echo "Byte-compiling Lambda handlers and the vendored layer..."
	$(PYTHON) -m compileall -q supply 88k_tank email healthcheck alert scripts layers/pysensaphone/python/pysensaphone
	@echo "Linting the SAM template..."
	$(CFN_LINT) template.yaml

# The build is taken from the working tree, so uncommitted changes would ship
# without any commit recording what ran. Refuse unless explicitly overridden.
check-git:
	@if [ -n "$$(git status --porcelain)" ]; then \
		if [ "$(ALLOW_DIRTY)" = "1" ]; then \
			echo "WARNING: deploying a dirty tree (ALLOW_DIRTY=1), stamp $(BUILD_STAMP)"; \
		else \
			echo "ERROR: working tree is not clean; commit or stash first, or set ALLOW_DIRTY=1:"; \
			git status --short; \
			exit 1; \
		fi; \
	fi

# The layer needs the encrypted credential blob at runtime. It is not committed,
# so fail loudly instead of deploying a layer that cannot decrypt credentials.
check-layer:
	@test -s layers/pysensaphone/python/pysensaphone/encrypted_controls.pem || \
		(echo "ERROR: missing encrypted_controls.pem. Run 'make sync-layer' with a ../pysensaphone checkout."; exit 1)

# The vendored layer is pure Python. Drop extensions built for the local
# interpreter so a 3.12 build never ships to the 3.11 Lambda runtime.
strip-local-binaries:
	@find layers/pysensaphone/python -name '*.cpython-3*.so' -delete

# The deployed layer is a vendored copy; refresh it explicitly from the library
# repo, review the diff, and commit it.
sync-layer:
	@if [ -d "$(PYSENSAPHONE_DIR)/pysensaphone" ]; then \
		echo "Syncing pysensaphone from $(PYSENSAPHONE_DIR)..."; \
		cp $(PYSENSAPHONE_DIR)/pysensaphone/*.py layers/pysensaphone/python/pysensaphone/; \
		if [ -f "$(PYSENSAPHONE_DIR)/pysensaphone/encrypted_controls.pem" ]; then \
			cp $(PYSENSAPHONE_DIR)/pysensaphone/encrypted_controls.pem layers/pysensaphone/python/pysensaphone/; \
		fi; \
		echo "Review and commit the layer diff before deploying."; \
	else \
		echo "No pysensaphone checkout at $(PYSENSAPHONE_DIR); using the vendored layer."; \
	fi

build: lint check-layer strip-local-binaries
	@echo "Building with SAM (using container)..."
	$(SAM) build --use-container

# Build first: 'sam deploy' ships whatever is in .aws-sam/build, so a stale
# build directory would silently deploy old handler code and an old template.
deploy: check-git build test
	@echo "Deploying to AWS using profile: $(PROFILE) (stamp $(BUILD_STAMP))..."
	$(SAM) deploy --profile $(PROFILE) --parameter-overrides \
		DryRun=$(DRY_RUN) BuildStamp=$(BUILD_STAMP) \
		$(if $(ALERT_EMAIL),AlertEmail=$(ALERT_EMAIL),)
	@$(MAKE) --no-print-directory log-retention || \
		echo "WARNING: could not apply log retention; run 'make log-retention'"


test: lint test-unit test-integration

test-unit:
	@echo "Running local unit tests..."
	$(PYTHON) tests/unit/test_supply_logic.py && \
	$(PYTHON) tests/unit/test_tank_logic.py && \
	$(PYTHON) tests/unit/test_email_logic.py && \
	$(PYTHON) tests/unit/test_email_ses_path.py && \
	$(PYTHON) tests/unit/test_canary.py && \
	$(PYTHON) tests/unit/test_auth_logic.py && \
	$(PYTHON) tests/unit/test_alert_format.py

# Needs docker + sam + AWS creds; self-skips when unavailable.
test-integration:
	@if [ "$(SKIP_INTEGRATION)" = "1" ]; then \
		echo "Skipping integration tests (SKIP_INTEGRATION=1)"; \
	else \
		echo "Running SAM integration tests..."; \
		$(PYTHON) tests/unit/test_integration.py || exit 1; \
	fi

dry-run:
	@echo "Invoking Supply Lambda in DRY RUN mode..."
	$(SAM) local invoke supply -e events/supply_well3_test_event.json --parameter-overrides "DryRun=true"

# Delivers synthetic Sensaphone alerts through the real SES code path (S3 upload
# + SES-shaped invoke). Pauses forwarding (SUPPLY_INVOKE=false) on the email
# function for the duration, so no pump is touched and no dry-run deploy of the
# scheduled handlers is needed.
# The last fixture is a verbatim alert from the bucket (2026-12-17), so this
# exercises the real multipart body rather than hand-written text.
verify-ses:
	@echo "Verifying the SES inbound path (pauses alert forwarding)..."
	$(PYTHON) scripts/verify_ses_path.py --fixture events/email_ses_chlorine_low.eml --expect off --profile $(PROFILE) && \
	$(PYTHON) scripts/verify_ses_path.py --fixture events/email_ses_power_off.eml --expect off --profile $(PROFILE) && \
	$(PYTHON) scripts/verify_ses_path.py --fixture events/email_ses_power_restored.eml --expect on --profile $(PROFILE) && \
	$(PYTHON) scripts/verify_ses_path.py --fixture events/email_ses_real_level_alarm.eml --expect none --profile $(PROFILE)

log-retention:
	@echo "Applying $(LOG_RETENTION_DAYS)-day CloudWatch log retention..."
	$(PYTHON) scripts/set_log_retention.py --profile $(PROFILE) --days $(LOG_RETENTION_DAYS)

# Proves the deployed functions match this checkout: BUILD_STAMP, layer version,
# and the DRY_RUN / SUPPLY_INVOKE flags. Catches a stale .aws-sam build, a
# deploy from the wrong branch, or a hand-run 'sam deploy'.
verify-deploy:
	@echo "Checking the deployed stack against this checkout..."
	$(PYTHON) scripts/verify_deploy.py --profile $(PROFILE) --expect-dry-run $(DRY_RUN)

logs-supply:
	$(SAM) logs -n supply --stack-name $(STACK_NAME) --profile $(PROFILE) --tail

logs-tank:
	$(SAM) logs -n tank88k --stack-name $(STACK_NAME) --profile $(PROFILE) --tail

logs-email:
	$(SAM) logs -n email --stack-name $(STACK_NAME) --profile $(PROFILE) --tail

logs-alert:
	$(SAM) logs -n alert --stack-name $(STACK_NAME) --profile $(PROFILE) --tail

logs-canary:
	$(SAM) logs -n healthcheck --stack-name $(STACK_NAME) --profile $(PROFILE) --tail

clean:
	rm -rf .aws-sam
	find . -type d -name "__pycache__" -exec rm -rf {} +
