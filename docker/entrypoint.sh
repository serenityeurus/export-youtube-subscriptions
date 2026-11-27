#!/bin/sh
# Container entry point for export-youtube-subscriptions (see README "Docker").
# POSIX sh: the image is python:3.12-slim, whose /bin/sh is dash.
set -eu

App=/app/export-youtube-subscriptions
EnvFileInConfig=/config/export-youtube-subscriptions.env
DefaultSchedule='0 6 * * *'
DefaultAuthPort=8765

usage() {
	cat <<'EOF'
Usage: docker run [docker options] IMAGE [MODE] [ARGS...]

Runs export-youtube-subscriptions in a container: on a schedule, once, or for
the first interactive Google sign-in.

Modes:
  cron [ARGS...]   (default) write a crontab from EYS_CRON_SCHEDULE, check it,
                   and run supercronic in the foreground. Every scheduled run
                   is `run ARGS...`. Job output and exit status go to stdout
                   (docker logs). A run never starts while the previous one
                   is still going.
  run [ARGS...]    one run now, always non-interactive (EYS_NON_INTERACTIVE=1,
                   --non-interactive): a token that needs a sign-in exits 3.
                   ARGS go to the tool, e.g. `run --dry-run -v`.
                   `run --help` prints the tool's own options.
  auth [ARGS...]   first or repeated sign-in, interactive: runs the tool with
                   --no-browser --auth-port $EYS_AUTH_PORT, prints the Google
                   URL, waits for the redirect on that port, writes the token
                   to /config/token.json, then does a normal run. Needs
                   `-it` and the port published as the same number on both
                   sides: -p 127.0.0.1:8765:8765.
  -h, --help, help print this help and exit 0.

Environment:
  EYS_CRON_SCHEDULE  cron mode schedule: exactly 5 fields (minute hour day
                     month weekday; digits, * , / - and JAN-DEC, SUN-SAT),
                     or one of @yearly @annually @monthly @weekly @daily
                     @midnight @hourly. No seconds or year field, no
                     comments, no @every (supercronic lacks it), and
                     not a date that never comes (0 0 31 2 *).
                     (default: "0 6 * * *", daily at 06:00 in TZ)
  TZ                 timezone for the schedule and the markers' dates,
                     e.g. Europe/Berlin (default: UTC). cron mode refuses a
                     name not in /usr/share/zoneinfo.
  EYS_RUN_ON_START   1/true/yes/on: in cron mode, run once at start before
                     the schedule (default: off). A failed start run is
                     logged and the schedule starts anyway; docker stop
                     during it ends the container.
  EYS_AUTH_PORT      auth mode port for Google's redirect (default: 8765)
  Set by the image, read by the tool:
  EYS_OUTPUT_DIR     /data (the output volume)
  EYS_TOKEN_PATH     /config/token.json
  EYS_CLIENT_SECRETS unset: the tool runs in /config and finds the one
                     *client_secret*.json there. Set it to choose one file.
  EYS_ENV_FILE       unset: /config/export-youtube-subscriptions.env, if it
                     exists. Values set in the environment beat that file.

Exit codes: those of the tool (0 ok, 1 API/network, 2 refused, 3 sign-in
needed); 2 also for a bad mode, schedule or setting here.

Examples:
  docker run --rm IMAGE --help
  docker run -it --rm -p 127.0.0.1:8765:8765 -v "$PWD/config:/config" \
    -v "$PWD/data:/data" IMAGE auth
  docker run --rm -v "$PWD/config:/config" -v "$PWD/data:/data" IMAGE run --dry-run -v
  docker run -d -e EYS_CRON_SCHEDULE='30 7 * * *' -e TZ=Europe/Berlin \
    -v "$PWD/config:/config" -v "$PWD/data:/data" IMAGE
EOF
}

fail() {
	echo "entrypoint: error: $*" >&2
	exit 2
}

# 1/true/yes/on -> 0 (true), 0/false/no/off/empty -> 1, anything else exit 2.
# Same words as the tool's EYS_NON_INTERACTIVE.
is_on() {
	case "$(printf '%s' "$2" | tr '[:upper:]' '[:lower:]' | tr -d '[:space:]')" in
	1 | true | yes | on) return 0 ;;
	0 | false | no | off | '') return 1 ;;
	*) fail "$1 must be one of 1, true, yes, on (on) or 0, false, no, off (off), got '$2'" ;;
	esac
}

# Single-quote one argument for the crontab's /bin/sh -c line.
shell_quote() {
	printf "'%s'" "$(printf '%s' "$1" | sed "s/'/'\\\\''/g")"
}

# The client file search starts in the current directory, so run from /config
# (the executable's own directory, /app, holds no client file).
cd /config

if [ -z "${EYS_ENV_FILE:-}" ] && [ -f "$EnvFileInConfig" ]; then
	EYS_ENV_FILE=$EnvFileInConfig
	export EYS_ENV_FILE
fi

# Set by stop_child: 143 (TERM) or 130 (INT) once a stop signal arrived.
signalled=''
child=''

stop_child() {
	signalled=$1
	if [ -n "$child" ]; then
		kill -TERM "$child" 2>/dev/null || true
	fi
}

run_once() {
	EYS_NON_INTERACTIVE=1
	export EYS_NON_INTERACTIVE
	run_status=0
	# The shell stays (for the exit-3 hint below), so it may be PID 1, which
	# ignores SIGTERM unless it traps it: forward TERM and INT to the tool so
	# `docker stop` ends a run at once instead of after the kill timeout.
	# A background job's stdin is /dev/null in sh, and dash applies that
	# before the job's own redirections, so stdin travels on fd 3
	# (`run --from-json /dev/stdin` reads it). dash also starts background
	# jobs with SIGINT ignored, hence TERM for both.
	# The traps go up before the fork, and a signal that came before $child
	# was known is passed on right after, so none is lost in between.
	trap 'stop_child 143' TERM
	trap 'stop_child 130' INT
	command exec 3<&0 || exec 3</dev/null
	python "$App" --non-interactive "$@" 0<&3 3<&- &
	child=$!
	exec 3<&-
	[ -z "$signalled" ] || kill -TERM "$child" 2>/dev/null || true
	wait "$child" || run_status=$?
	# A trapped signal ends `wait` early (status > 128); wait for the real exit.
	while kill -0 "$child" 2>/dev/null; do
		run_status=0
		wait "$child" || run_status=$?
	done
	trap - TERM INT
	child=''
	if [ "$run_status" -eq 3 ]; then
		# The tool's own "run once by hand" command is for a shell inside this
		# container; from the host, the auth mode does the same thing.
		echo "entrypoint: exit 3: sign in again with the auth mode, e.g." \
			"docker run -it --rm -p 127.0.0.1:${EYS_AUTH_PORT:-$DefaultAuthPort}:${EYS_AUTH_PORT:-$DefaultAuthPort}" \
			"-v <config dir>:/config -v <data dir>:/data <image> auth (README: Docker)" >&2
	fi
	return "$run_status"
}

# Google redirects the browser to http://localhost:PORT/. The tool's sign-in
# server listens on 127.0.0.1 inside the container only, and a published port
# (-p) arrives on the container's network address instead, so nothing would
# answer. This relay listens on the container's non-loopback addresses on the
# same port and copies bytes to 127.0.0.1:PORT. It dies with the container.
start_auth_relay() {
	python - "$1" <<'EOF' &
import socket
import sys
import threading


def pipe(source, target):
    try:
        while True:
            data = source.recv(65536)
            if not data:
                break
            target.sendall(data)
    except OSError:
        pass
    finally:
        try:
            target.shutdown(socket.SHUT_WR)
        except OSError:
            pass


def serve(listener, port):
    while True:
        client, _ = listener.accept()
        try:
            upstream = socket.create_connection(("127.0.0.1", port), timeout=5)
            upstream.settimeout(None)
        except OSError:
            client.close()  # the sign-in server is not listening (yet, or any more)
            continue
        threading.Thread(target=pipe, args=(client, upstream), daemon=True).start()
        threading.Thread(target=pipe, args=(upstream, client), daemon=True).start()


def main():
    port = int(sys.argv[1])
    try:
        addresses = set(socket.gethostbyname_ex(socket.gethostname())[2])
    except OSError:
        addresses = set()
    listening = 0
    for address in sorted(a for a in addresses if not a.startswith("127.")):
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            listener.bind((address, port))
            listener.listen(16)
        except OSError as e:
            print(f"entrypoint: warning: sign-in relay cannot listen on {address}:{port}: {e}", file=sys.stderr)
            continue
        threading.Thread(target=serve, args=(listener, port)).start()
        listening += 1
    if not listening:
        print(
            f"entrypoint: warning: sign-in relay listens on no address (found: {sorted(addresses) or 'none'}),"
            f" so a published port {port} gets no answer; only a browser inside the container can sign in",
            file=sys.stderr,
        )


main()
EOF
}

# Refuse a schedule that never fires. "0 0 31 2 *" (or 30 Feb, or the 31st of
# a 30-day month) passes `supercronic -test`, but its next run is the zero
# time 0001-01-01; supercronic then loops without sleeping, at 100% CPU and
# tens of MB of log lines a second, never runs the job, and ignores
# `docker stop`. Only `supercronic -debug` shows the next run, so start it on
# the schedule with a harmless command (`true`, never the export), read its
# first "job will run next at" line, and kill it. The probe is boxed in: a
# 1 MB file size limit (ulimit -f; supercronic is Go, which ignores SIGXFSZ,
# so writes past it just fail) and at most 10 s (100 x 0.1 s), and its log
# goes to a temp file that is removed.
check_next_run() {
	probe_dir=$(mktemp -d /tmp/next-run.XXXXXX)
	printf '%s true\n' "$1" >"$probe_dir/crontab"
	(
		ulimit -f 2048 2>/dev/null || true # 512-byte blocks in dash
		exec supercronic -debug "$probe_dir/crontab" >"$probe_dir/log" 2>&1 </dev/null
	) &
	probe_pid=$!
	next_run=''
	probe_tries=0
	while [ "$probe_tries" -lt 100 ]; do
		next_run=$(sed -n 's/.*msg="job will run next at \([^"]*\)".*/\1/p; T; q' "$probe_dir/log")
		[ -z "$next_run" ] || break
		kill -0 "$probe_pid" 2>/dev/null || break
		sleep 0.1
		probe_tries=$((probe_tries + 1))
	done
	kill -KILL "$probe_pid" 2>/dev/null || true
	wait "$probe_pid" 2>/dev/null || true
	if [ -z "$next_run" ]; then
		head -n 5 "$probe_dir/log" >&2
		rm -rf "$probe_dir"
		fail "EYS_CRON_SCHEDULE '$1': supercronic -debug showed no next run time within 10 s"
	fi
	rm -rf "$probe_dir"
	case "$next_run" in
	0001-01-01*)
		fail "EYS_CRON_SCHEDULE '$1' never fires (a date that never comes, such as 31 February or the 31st of a 30-day month); supercronic would spin at 100% CPU instead of running the export"
		;;
	esac
	echo "entrypoint: first scheduled run at $next_run"
}

mode=${1:-cron}
[ "$#" -gt 0 ] && shift

case "$mode" in
-h | --help | help)
	usage
	exit 0
	;;
run)
	run_once "$@"
	;;
auth)
	auth_port=${EYS_AUTH_PORT:-$DefaultAuthPort}
	case "$auth_port" in
	'' | *[!0-9]*) fail "EYS_AUTH_PORT must be a port number 1-65535, got '$auth_port'" ;;
	esac
	[ "$auth_port" -ge 1 ] && [ "$auth_port" -le 65535 ] ||
		fail "EYS_AUTH_PORT must be a port number 1-65535, got '$auth_port'"
	# A person is present: never refuse the sign-in, whatever the env file says.
	EYS_NON_INTERACTIVE=0
	export EYS_NON_INTERACTIVE
	start_auth_relay "$auth_port"
	exec python "$App" --no-browser --auth-port "$auth_port" "$@"
	;;
cron)
	schedule=${EYS_CRON_SCHEDULE:-$DefaultSchedule}
	case "$schedule" in
	*'
'*) fail "EYS_CRON_SCHEDULE must be one line, got a newline" ;;
	esac
	# The schedule and the job share one crontab line, and supercronic tries
	# 7, 6 and then 5 fields, so any word it can't parse as a field becomes
	# the start of the command: "* * * * * #daily" turns the job into a shell
	# comment that "succeeds" every minute, "0 6 * *" eats the job's first
	# word. So accept only shapes that can't do that: exactly 5 fields made of
	# cron characters and month/day names, or one @macro.
	# One space between fields, none around them, so the patterns below see
	# "@daily" however it was spaced.
	schedule=$(printf '%s' "$schedule" | tr '\t' ' ' | tr -s ' ' | sed 's/^ //; s/ $//')
	set -f # split on spaces, but don't expand the * fields
	# shellcheck disable=SC2086  # word splitting is the point
	field_count=$(printf '%s\n' $schedule | grep -c .) || true
	set +f
	case "$schedule" in
	@every | @every\ *)
		# cronexpr in supercronic v0.2.51 has no @every (its -test refuses it).
		fail "EYS_CRON_SCHEDULE '$schedule': @every is not supported by supercronic; use 5 fields, e.g. '0 */6 * * *' for every 6 hours"
		;;
	@*)
		case "$schedule" in
		@yearly | @annually | @monthly | @weekly | @daily | @midnight | @hourly) ;;
		*) fail "EYS_CRON_SCHEDULE '$schedule': expected 5 fields or one of @yearly @annually @monthly @weekly @daily @midnight @hourly" ;;
		esac
		;;
	*)
		[ "$field_count" -eq 5 ] ||
			fail "EYS_CRON_SCHEDULE '$schedule' has $field_count fields; expected exactly 5 (minute hour day month weekday; no seconds or year field, no comment)"
		set -f
		for field in $schedule; do
			printf '%s\n' "$field" |
				grep -Eiqx '([0-9*,/-]|JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC|SUN|MON|TUE|WED|THU|FRI|SAT)+' ||
				fail "EYS_CRON_SCHEDULE '$schedule': field '$field' may use only digits, * , / - and JAN-DEC or SUN-SAT"
		done
		set +f
		;;
	esac
	# An unknown TZ would silently run in UTC (supercronic and Python both
	# fall back), so refuse it. ".." and absolute paths aren't zone names.
	if [ -n "${TZ:-}" ]; then
		case "$TZ" in
		/* | *..* | *[!A-Za-z0-9_+/-]*) fail "TZ '$TZ' is not a timezone name such as Europe/Berlin" ;;
		esac
		[ -f "/usr/share/zoneinfo/$TZ" ] ||
			fail "TZ '$TZ' is not a timezone in /usr/share/zoneinfo (e.g. Europe/Berlin, America/New_York, UTC)"
		# Compiled zones start with "TZif"; leapseconds, zone1970.tab and the
		# like are text files in the same directory.
		[ "$(head -c 4 "/usr/share/zoneinfo/$TZ")" = TZif ] ||
			fail "TZ '$TZ' is not a timezone (/usr/share/zoneinfo/$TZ is not a TZif zone file)"
	fi
	job="/app/docker/entrypoint.sh run"
	for arg in "$@"; do
		case "$arg" in
		*'
'*) fail "cron mode arguments must be one line each" ;;
		esac
		job="$job $(shell_quote "$arg")"
	done
	crontab=$(mktemp /tmp/crontab.XXXXXX)
	printf '%s %s\n' "$schedule" "$job" >"$crontab"
	if ! check_output=$(supercronic -test "$crontab" 2>&1); then
		printf '%s\n' "$check_output" >&2
		fail "EYS_CRON_SCHEDULE '$schedule' is not a valid cron schedule"
	fi
	check_next_run "$schedule"
	echo "entrypoint: schedule '$schedule' (TZ=${TZ:-UTC}): $job"
	if is_on EYS_RUN_ON_START "${EYS_RUN_ON_START:-}"; then
		echo "entrypoint: EYS_RUN_ON_START: running once before the schedule"
		start_status=0
		run_once "$@" || start_status=$?
		echo "entrypoint: start run exited $start_status"
		if [ -n "$signalled" ]; then
			# docker stop (or Ctrl-C) came during the start run: stop here
			# instead of starting supercronic, which would only be killed at
			# the stop timeout.
			echo "entrypoint: stopped during the start run; not starting the schedule" >&2
			exit "$signalled"
		fi
	fi
	exec supercronic "$crontab"
	;;
*)
	echo "entrypoint: error: unknown mode '$mode' (cron, run, auth, --help)" >&2
	echo "entrypoint: tool options go after a mode, e.g. 'run $mode'" >&2
	exit 2
	;;
esac
