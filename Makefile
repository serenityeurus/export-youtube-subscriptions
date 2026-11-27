# `make ci` is what Forgejo CI runs (node:22-bookworm ships python3 3.11).
# Tests are stdlib-only (unittest) and fully offline; no installs needed.
PYTHON ?= python3
PY_SOURCES := export_youtube_subscriptions.py export-youtube-subscriptions tests/test_export.py
DOCKER ?= docker
DOCKER_IMAGE ?= export-youtube-subscriptions:local

.PHONY: ci lint test smoke docker-build docker-smoke
ci: lint test smoke

lint:
	$(PYTHON) -m py_compile $(PY_SOURCES)
	sh -n docker/entrypoint.sh
	@# ruff is optional: used when uv is installed (dev hosts), skipped in CI.
	@if command -v uvx >/dev/null 2>&1; then \
		echo "uvx ruff check ."; uvx ruff check . ; \
	else echo "ruff: skipped (uvx not installed)"; fi

test:
	$(PYTHON) -m unittest discover -s tests -v

smoke:
	$(PYTHON) export-youtube-subscriptions --help >/dev/null

# Docker targets: local only, not part of `make ci` (CI has no Docker).
docker-build:
	$(DOCKER) build -t $(DOCKER_IMAGE) .

# Builds a throwaway image from a copy of the tracked and untracked-but-not-ignored
# files plus planted fake secrets (so .dockerignore is tested, and your real
# client file and token are never copied), then checks: no secrets in the image,
# non-root, --help, `run --dry-run` and a real run from a --from-json fixture into
# a fresh /data volume, exit 3 without a token, bad schedules (including ones
# that would swallow the job or never fire) and an unknown TZ are refused, `docker stop` ends a
# hung run with SIGTERM, and cron
# mode with EYS_RUN_ON_START=1 and a one-minute schedule (about 80 s). Never calls
# Google. Everything is named eys-smoke-<pid>-* and removed on exit.
docker-smoke:
	@set -eu; \
	prefix="eys-smoke-$$$$"; image="$$prefix:test"; work=$$(mktemp -d); \
	cleanup() { \
		$(DOCKER) rm -f -v "$$prefix-cron" "$$prefix-cron-notoken" "$$prefix-hung" "$$prefix-hungstart" "$$prefix-never" >/dev/null 2>&1 || true; \
		$(DOCKER) volume rm -f "$$prefix-data" "$$prefix-config" "$$prefix-empty" >/dev/null 2>&1 || true; \
		$(DOCKER) image rm -f "$$image" >/dev/null 2>&1 || true; \
		rm -rf "$$work"; echo "docker-smoke: removed $$prefix-* containers, volumes and image"; \
	}; \
	trap cleanup EXIT; \
	step() { echo "docker-smoke: $$*"; }; \
	die() { echo "docker-smoke: FAIL: $$*" >&2; exit 1; }; \
	fixture='[{"id":"UCaaaaaaaaaaaaaaaaaaaaaa","title":"A Band","topicCategories":["https://en.wikipedia.org/wiki/Music"]},{"id":"UCbbbbbbbbbbbbbbbbbbbbbb","title":"Some Vlogger"}]'; \
	mkdir -p "$$work/ctx/.git" "$$work/ctx/tests/__pycache__"; \
	git ls-files -z --cached --others --exclude-standard | tar --null -T - -cf - | tar -xf - -C "$$work/ctx"; \
	for planted in client_secret_planted.apps.googleusercontent.com.json token.json export-youtube-subscriptions.env .git/planted tests/__pycache__/planted.pyc; do \
		echo planted > "$$work/ctx/$$planted"; done; \
	step "build $$image"; BUILDX_GIT_INFO=false $(DOCKER) build -q -t "$$image" "$$work/ctx" >/dev/null; \
	step "AC1 no secrets, git or caches in the image"; \
	found=$$($(DOCKER) run --rm --user 0 --entrypoint sh "$$image" -c 'grep -rls "^planted$$" /app /config /data /home 2>/dev/null; find / -xdev \( -name "*client_secret*" -o -name token.json -o -name "*.env" -o -name .git \) -print 2>/dev/null' || true); \
	[ -z "$$found" ] || die "found in the image: $$found"; \
	[ "$$($(DOCKER) run --rm --entrypoint id "$$image" -u)" != 0 ] || die "runs as root"; \
	step "--help (CLI-01)"; $(DOCKER) run --rm "$$image" --help | grep -q '^Usage: docker run' || die "--help"; \
	$(DOCKER) run --rm "$$image" -h >/dev/null || die "-h"; \
	step "run --dry-run from a fixture into an empty /data volume"; \
	out=$$(printf '%s' "$$fixture" | $(DOCKER) run -i --rm -v "$$prefix-data:/data" "$$image" run --dry-run --from-json /dev/stdin); \
	echo "$$out" | grep -q '^fetched 2 subscriptions' || die "dry run: $$out"; \
	echo "$$out" | grep -q '^dry run: no files written' || die "dry run: $$out"; \
	[ -z "$$($(DOCKER) run --rm -v "$$prefix-data:/data" --entrypoint ls "$$image" -A /data)" ] || die "dry run wrote to /data"; \
	step "real run from the fixture writes /data as UID 1000"; \
	printf '%s' "$$fixture" | $(DOCKER) run -i --rm -v "$$prefix-data:/data" "$$image" run --from-json /dev/stdin >/dev/null; \
	owners=$$($(DOCKER) run --rm -v "$$prefix-data:/data" --entrypoint sh "$$image" -c 'stat -c "%n %u:%g" /data/musicians.md /data/youtubers.md'); \
	[ "$$owners" = "$$(printf '/data/musicians.md 1000:1000\n/data/youtubers.md 1000:1000')" ] || die "owners: $$owners"; \
	step "no token: run exits 3 (non-interactive)"; \
	status=0; err=$$($(DOCKER) run --rm -v "$$prefix-empty:/config" "$$image" run 2>&1 >/dev/null) || status=$$?; \
	[ "$$status" -eq 3 ] || die "expected exit 3, got $$status: $$err"; \
	echo "$$err" | grep -q "no cached token at '/config/token.json'" || die "$$err"; \
	step "bad schedule is refused with exit 2"; \
	status=0; $(DOCKER) run --rm -e EYS_CRON_SCHEDULE='0 6 * *' "$$image" >/dev/null 2>&1 || status=$$?; \
	[ "$$status" -eq 2 ] || die "short schedule: exit $$status"; \
	for bad in '99 6 * * *' '* * * * * #x' '* * * * * echo x' '*/20 * * * * * *' '0 6 ? * *' '@reboot' '@every 1h'; do \
		status=0; $(DOCKER) run --rm -e EYS_CRON_SCHEDULE="$$bad" "$$image" >/dev/null 2>&1 || status=$$?; \
		[ "$$status" -eq 2 ] || die "schedule '$$bad': expected exit 2, got $$status"; done; \
	step "never-firing schedules are refused with exit 2 (each boxed in to 20 s, 1 MB of log)"; \
	for never in '0 0 31 2 *' '0 0 30 2 *' '0 0 31 4,6,9,11 *'; do \
		$(DOCKER) run -d --name "$$prefix-never" --log-driver json-file --log-opt max-size=1m --log-opt max-file=1 \
			-e EYS_CRON_SCHEDULE="$$never" "$$image" >/dev/null; \
		waited=0; \
		while [ "$$($(DOCKER) inspect -f '{{.State.Running}}' "$$prefix-never")" = true ]; do \
			[ "$$waited" -lt 40 ] || { $(DOCKER) rm -f -v "$$prefix-never" >/dev/null; die "schedule '$$never' still running after 20 s (supercronic spinning?)"; }; \
			sleep 0.5; waited=$$((waited + 1)); done; \
		status=$$($(DOCKER) inspect -f '{{.State.ExitCode}}' "$$prefix-never"); \
		log=$$($(DOCKER) logs "$$prefix-never" 2>&1 | head -n 20); \
		$(DOCKER) rm -f -v "$$prefix-never" >/dev/null; \
		[ "$$status" -eq 2 ] || die "schedule '$$never': expected exit 2, got $$status: $$log"; \
		echo "$$log" | grep -q 'never fires' || die "schedule '$$never': $$log"; done; \
	step "a valid schedule logs its first run time"; \
	$(DOCKER) run --rm --entrypoint sh -e EYS_CRON_SCHEDULE='0 0 29 2 *' "$$image" -c 'timeout 20 /app/docker/entrypoint.sh 2>&1 | head -n 3' \
		| grep -q '^entrypoint: first scheduled run at 20[0-9][0-9]-02-29 00:00:00' || die "first run time of '0 0 29 2 *' missing"; \
	step "unknown TZ is refused with exit 2"; \
	for tz in Mars/Phobos leapseconds; do \
		status=0; $(DOCKER) run --rm -e TZ="$$tz" "$$image" >/dev/null 2>&1 || status=$$?; \
		[ "$$status" -eq 2 ] || die "TZ=$$tz: exit $$status"; done; \
	step "docker stop ends a hung run at once (SIGTERM reaches the tool)"; \
	$(DOCKER) run -d -i --name "$$prefix-hung" "$$image" run --from-json /dev/stdin >/dev/null; \
	sleep 2; started=$$(date +%s); $(DOCKER) stop -t 20 "$$prefix-hung" >/dev/null; stopped=$$(date +%s); \
	[ $$((stopped - started)) -lt 10 ] || die "docker stop took $$((stopped - started)) s (SIGKILL after the timeout?)"; \
	status=$$($(DOCKER) inspect -f '{{.State.ExitCode}}' "$$prefix-hung"); \
	[ "$$status" -eq 143 ] || die "hung run after docker stop: exit $$status, expected 143 (SIGTERM)"; \
	step "docker stop during a hung EYS_RUN_ON_START run ends the container (no schedule)"; \
	$(DOCKER) run -d -i --name "$$prefix-hungstart" -e EYS_RUN_ON_START=1 "$$image" cron --from-json /dev/stdin >/dev/null; \
	waited=0; until $(DOCKER) logs "$$prefix-hungstart" 2>&1 | grep -q 'running once before the schedule'; do \
		[ "$$waited" -lt 40 ] || die "start run did not begin within 20 s"; sleep 0.5; waited=$$((waited + 1)); done; \
	sleep 2; started=$$(date +%s); $(DOCKER) stop -t 20 "$$prefix-hungstart" >/dev/null; stopped=$$(date +%s); \
	[ $$((stopped - started)) -lt 10 ] || die "docker stop of the start run took $$((stopped - started)) s"; \
	status=$$($(DOCKER) inspect -f '{{.State.ExitCode}}' "$$prefix-hungstart"); \
	[ "$$status" -eq 143 ] || die "hung start run after docker stop: exit $$status, expected 143"; \
	$(DOCKER) logs "$$prefix-hungstart" 2>&1 | grep -q 'stopped during the start run' || die "start run stop not logged"; \
	! $(DOCKER) logs "$$prefix-hungstart" 2>&1 | grep -q 'read crontab' || die "supercronic started after the stopped start run"; \
	step "cron mode, one-minute schedule (waits for the next minute)"; \
	printf '%s' "$$fixture" | $(DOCKER) run -i --rm -v "$$prefix-config:/config" --entrypoint sh "$$image" -c 'cat > /config/subscriptions.json'; \
	$(DOCKER) run -d --name "$$prefix-cron" -e EYS_CRON_SCHEDULE='* * * * *' -e EYS_RUN_ON_START=1 -e TZ=Asia/Kolkata \
		-v "$$prefix-config:/config" -v "$$prefix-data:/data" "$$image" cron --from-json /config/subscriptions.json >/dev/null; \
	$(DOCKER) run -d --name "$$prefix-cron-notoken" -e EYS_CRON_SCHEDULE='* * * * *' \
		-v "$$prefix-empty:/config" -v "$$prefix-data:/data" "$$image" >/dev/null; \
	waited=0; \
	until $(DOCKER) logs "$$prefix-cron" 2>&1 | grep -q 'msg="job succeeded"' \
		&& $(DOCKER) logs "$$prefix-cron-notoken" 2>&1 | grep -q 'exit status 3'; do \
		[ "$$waited" -lt 80 ] || { $(DOCKER) logs "$$prefix-cron" 2>&1 | tail -5; $(DOCKER) logs "$$prefix-cron-notoken" 2>&1 | tail -5; die "no scheduled run within 80 s"; }; \
		sleep 2; waited=$$((waited + 2)); done; \
	$(DOCKER) logs "$$prefix-cron" 2>&1 | grep -q '^entrypoint: start run exited 0' || die "EYS_RUN_ON_START run missing"; \
	$(DOCKER) logs "$$prefix-cron" 2>&1 | grep -q '+05:30' || die "TZ not applied to supercronic"; \
	$(DOCKER) logs "$$prefix-cron" 2>&1 | grep 'job succeeded' | head -1; \
	$(DOCKER) logs "$$prefix-cron-notoken" 2>&1 | grep 'exit status 3' | head -1; \
	echo "docker-smoke: OK"
