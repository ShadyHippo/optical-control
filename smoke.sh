#!/bin/sh
# smoke.sh - hit every endpoint and fail if any of them closes the connection.
#
# A closed connection (curl exit 52/56, or code 000) means an unhandled
# exception in a handler. That is the failure this script exists to catch,
# because a missing helper function only shows up on first use.
set -u
BASE=${BASE:-http://127.0.0.1:9000}
DEV=${DEV:-sr0}
fail=0

check() { # method path [body]
    m=$1; p=$2; b=${3:-}
    if [ "$m" = GET ]; then
        code=$(curl -s -o /dev/null -w '%{http_code}' --max-time 60 "$BASE$p")
    else
        code=$(curl -s -o /dev/null -w '%{http_code}' --max-time 60 \
               -XPOST "$BASE$p" -d "${b:-{\}}")
    fi
    if [ "$code" = "000" ] || [ -z "$code" ]; then
        printf 'FAIL %-6s %-34s closed connection\n' "$m" "$p"
        fail=1
    else
        printf 'ok   %-6s %-34s %s\n' "$m" "$p" "$code"
    fi
}

for p in /health /audit /drives; do check GET "$p"; done
for p in "" /disc /identity /health /profiles /speed; do
    check GET "/drive/$DEV$p"
done
for p in open close cycle speed diag usb/reset recover scsi speed/probe; do
    check POST "/drive/$DEV/$p"
done

[ "$fail" = 0 ] && echo "smoke: all endpoints answered" || echo "smoke: FAILURES"
exit "$fail"
