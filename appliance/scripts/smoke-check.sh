#!/bin/bash
# smoke-check.sh LOG VERSION: judge the log of smoke.sh. Prints what is wrong and exits 1, or prints OK.
set -uo pipefail
LOG=$1; VER=$2
OUT=$(sed -n '/===SMOKE-BEGIN/,/===SMOKE-END/p' "$LOG" 2>/dev/null)
bad=0
fail() { echo "SMOKE FAIL: $*" >&2; bad=1; }
has() { grep -qE -- "$1" <<<"$OUT" || fail "$2"; }
has '^===SMOKE-END' "the guest did not finish its checks (no SMOKE-END in $LOG)"
units=$(sed -n '/^-- units/{n;p}' <<<"$OUT")
[ -n "$units" ] || fail "no unit states"
for u in $units; do [ "$u" = active ] || fail "a unit is $u ($units)"; done
failed=$(sed -n '/^-- units/,/^-- journal/p' <<<"$OUT" | sed '1,2d;$d' | grep -v '^[[:space:]]*$')
[ -z "$failed" ] || fail "failed units: $failed"
has '^index 200$' "the web page did not answer 200"
has '^appinfo 200$' "the API did not answer 200"
has "\"version\":\"${VER//./\\.}\"" "the API does not report version $VER"
has '^Enforcing$' "SELinux is not enforcing"
has '^AVC-COUNT 0$' "SELinux denials: $(grep '^AVC-COUNT' <<<"$OUT")"
[ $bad = 0 ] && echo "SMOKE OK ($VER)"
exit $bad
