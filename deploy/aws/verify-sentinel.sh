#!/usr/bin/env bash
# Run on the box after starting the services. Prints check names and PASS/FAIL, never values. Exit 1 on any failure.
set -uo pipefail

DOMAIN="${SENTINEL_PUBLIC_DOMAIN:-harpist-parachute-ream.ngrok-free.dev}"
fail=0

report() { # name, "ok" or anything else
  if [ "$2" = ok ]; then echo "PASS  $1"; else echo "FAIL  $1"; fail=1; fi
}
status_of() { curl -s -o /dev/null -m 10 -w '%{http_code}' "$@" 2>/dev/null || echo 000; }
expect_status() { # name, wanted, curl args...
  local name="$1" want="$2" got
  shift 2
  got="$(status_of "$@")"
  if [ "$got" = "$want" ]; then report "$name" ok; else report "$name (got $got)" bad; fi
}
json_flag() { # name, python expression over d, body
  if printf '%s' "$3" | python3 -c "import json,sys; d=json.load(sys.stdin); sys.exit(0 if ($2) else 1)" 2>/dev/null; then
    report "$1" ok
  else
    report "$1" bad
  fi
}

for unit in pr-sentinel nginx pr-sentinel-tunnel; do
  if systemctl is-active --quiet "$unit"; then report "service $unit active" ok; else report "service $unit active" bad; fi
done

body="$(curl -s -m 10 http://127.0.0.1:8000/api/health || true)"
expect_status "local health 200" 200 http://127.0.0.1:8000/api/health
json_flag "autopilot.analyze is true" 'd["autopilot"]["analyze"] is True' "$body"
json_flag "autopilot.approve_fix is false" 'd["autopilot"]["approve_fix"] is False' "$body"
json_flag "discord_ready is true" 'd["discord_ready"] is True' "$body"

N=http://127.0.0.1:8080
expect_status "nginx /api/health 200" 200 "$N/api/health"
unsigned="$(status_of -X POST -H 'Content-Type: application/json' -d '{}' "$N/api/webhook/github")"
if [ "$unsigned" = 401 ] || [ "$unsigned" = 403 ] || [ "$unsigned" = 422 ]; then
  report "nginx unsigned webhook POST rejected (not 404)" ok
else
  report "nginx unsigned webhook POST rejected (got $unsigned)" bad
fi
expect_status "nginx /api/tasks is 404" 404 "$N/api/tasks"
expect_status "nginx /api/stream is 404" 404 "$N/api/stream/x"
expect_status "nginx /api/reviews is 404" 404 "$N/api/reviews"
expect_status "nginx GET on webhook path is 404" 404 "$N/api/webhook/github"

if curl -s -m 10 http://127.0.0.1:4040/api/tunnels | grep -q "$DOMAIN"; then
  report "ngrok tunnel up for $DOMAIN" ok
else
  report "ngrok tunnel up for $DOMAIN" bad
fi
expect_status "public /api/health 200" 200 -H 'ngrok-skip-browser-warning: 1' "https://$DOMAIN/api/health"
expect_status "public /api/tasks is 404" 404 -H 'ngrok-skip-browser-warning: 1' "https://$DOMAIN/api/tasks"

if [ "$fail" -eq 0 ]; then echo "ALL CHECKS PASSED"; else echo "SOME CHECKS FAILED"; fi
exit "$fail"
