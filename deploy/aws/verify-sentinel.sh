#!/usr/bin/env bash
# Run on the box after starting the services. Prints check names and PASS/FAIL, never values. Exit 1 on any failure.
set -uo pipefail

DOMAIN="${SENTINEL_PUBLIC_DOMAIN:-harpist-parachute-ream.ngrok-free.dev}"
fail=0
check() { # name, ok(0/1)
  if [ "$2" -eq 0 ]; then echo "PASS  $1"; else echo "FAIL  $1"; fail=1; fi
}
code() { curl -s -o /dev/null -m 10 -w '%{http_code}' "$@" 2>/dev/null || echo 000; }

for unit in pr-sentinel nginx pr-sentinel-tunnel; do
  systemctl is-active --quiet "$unit"; check "service $unit active" $?
done

body="$(curl -s -m 10 http://127.0.0.1:8000/api/health || true)"
[ "$(code http://127.0.0.1:8000/api/health)" = 200 ]; check "local health 200" $?
echo "$body" | python3 -c '
import json, sys
d = json.load(sys.stdin)
ok = d.get("autopilot", {}).get("analyze") is True
sys.exit(0 if ok else 1)' 2>/dev/null; check "autopilot.analyze is true" $?
echo "$body" | python3 -c '
import json, sys
d = json.load(sys.stdin)
sys.exit(0 if d.get("autopilot", {}).get("approve_fix") is False else 1)' 2>/dev/null; check "autopilot.approve_fix is false" $?
echo "$body" | python3 -c '
import json, sys
d = json.load(sys.stdin)
sys.exit(0 if d.get("discord_ready") is True else 1)' 2>/dev/null; check "discord_ready is true" $?

N=http://127.0.0.1:8080
[ "$(code $N/api/health)" = 200 ]; check "nginx /api/health 200" $?
c="$(code -X POST -H 'Content-Type: application/json' -d '{}' $N/api/webhook/github)"
{ [ "$c" = 401 ] || [ "$c" = 403 ] || [ "$c" = 422 ]; }; check "nginx unsigned webhook POST rejected (not 404)" $?
[ "$(code $N/api/tasks)" = 404 ]; check "nginx /api/tasks is 404" $?
[ "$(code $N/api/stream/x)" = 404 ]; check "nginx /api/stream is 404" $?
[ "$(code $N/api/reviews)" = 404 ]; check "nginx /api/reviews is 404" $?
[ "$(code $N/api/webhook/github)" = 404 ]; check "nginx GET on webhook path is 404" $?

curl -s -m 10 http://127.0.0.1:4040/api/tunnels | grep -q "$DOMAIN"; check "ngrok tunnel up for $DOMAIN" $?
[ "$(code -H 'ngrok-skip-browser-warning: 1' https://$DOMAIN/api/health)" = 200 ]; check "public /api/health 200" $?
c="$(code -H 'ngrok-skip-browser-warning: 1' https://$DOMAIN/api/tasks)"
[ "$c" = 404 ]; check "public /api/tasks is 404" $?

if [ "$fail" -eq 0 ]; then echo "ALL CHECKS PASSED"; else echo "SOME CHECKS FAILED"; fi
exit "$fail"
