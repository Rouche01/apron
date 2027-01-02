#!/usr/bin/env bash
# Live negative isolation test for hosted shared-pool seats (launch-gate item 5).
#
# Run from the operator machine against a hosted deployment. It leases a seat,
# executes the negative/positive probes INSIDE the seat pod (via kubectl exec),
# checks marker persistence across park->acquire and wipe after recycle, and
# (when two tenant keys are provided) checks cross-tenant API isolation.
#
# Mandatory per-probe expectations:
#   * negative: peer :8000/:6080, kube API, kubelet, node :6443, metadata
#     169.254.169.254, private/tailnet/ULA targets, public DNS 53/5353 -> MUST FAIL
#   * positive: DNS resolution + public HTTPS -> MUST SUCCEED
#   * no service-account token mounted
#   * worker rejects a control call without X-Apron-Seat-Token (401/403)
#
# On a host whose CNI does NOT enforce NetworkPolicy (e.g. OrbStack/macOS), the
# negative probes will succeed — the script reports FAIL and you must not
# onboard shared-pool tenants there (see docs/hosted-ops.md go/no-go).
#
# Usage:
#   scripts/isolation-live-test.sh
#
# Env:
#   GATEWAY_URL        gateway base (default http://localhost:9000)
#   OPS_TOKEN          ops bearer (default COMPUTER_API_TOKEN)
#   SEAT_NAMESPACE     k8s namespace (default computer-burst)
#   TENANT_A_KEY       optional tenant A agent key (needs TENANT_B_KEY)
#   TENANT_B_KEY       optional tenant B agent key for cross-tenant checks
#   PROBE_TIMEOUT      seconds per probe socket connect (default 2)
#   SEAT_WORK_DIR      in-pod work dir (default /home/agent/work)
#
# Exit: 0 all checks passed | 1 a check failed | 2 setup error
set -euo pipefail

GW="${GATEWAY_URL:-http://localhost:9000}"; GW="${GW%/}"
TOKEN="${OPS_TOKEN:-${COMPUTER_API_TOKEN:-}}"
NS="${SEAT_NAMESPACE:-computer-burst}"
TIMEOUT="${PROBE_TIMEOUT:-2}"
WORK_DIR="${SEAT_WORK_DIR:-/home/agent/work}"
FAILED=0
PASSED=0

if [[ -z "$TOKEN" ]]; then
  echo "setup error: set OPS_TOKEN or COMPUTER_API_TOKEN" >&2
  exit 2
fi

say() { printf '%s\n' "$*"; }
pass() { PASSED=$((PASSED + 1)); say "PASS: $*"; }
fail() { FAILED=$((FAILED + 1)); say "FAIL: $*"; }

json_get() { python3 -c 'import json,sys; d=json.load(sys.stdin); print(d.get(sys.argv[1], "") if isinstance(d, dict) else "")' "$1"; }

api() { # api METHOD PATH [BODY] [KEY]
  local m="$1" p="$2" b="${3:-}" k="${4:-$TOKEN}"
  if [[ -n "$b" ]]; then
    curl -sS -X "$m" -H "Authorization: Bearer $k" -H 'Content-Type: application/json' -d "$b" "$GW$p"
  else
    curl -sS -X "$m" -H "Authorization: Bearer $k" "$GW$p"
  fi
}

api_code() { # api_code METHOD PATH [BODY] [KEY] -> prints HTTP status
  local m="$1" p="$2" b="${3:-}" k="${4:-$TOKEN}"
  if [[ -n "$b" ]]; then
    curl -sS -o /dev/null -w '%{http_code}' -X "$m" -H "Authorization: Bearer $k" -H 'Content-Type: application/json' -d "$b" "$GW$p"
  else
    curl -sS -o /dev/null -w '%{http_code}' -X "$m" -H "Authorization: Bearer $k" "$GW$p"
  fi
}

cleanup_session=""
cleanup() {
  if [[ -n "$cleanup_session" ]]; then
    api DELETE "/v1/sessions/$cleanup_session?recycle=true" >/dev/null 2>&1 || true
  fi
}
trap cleanup EXIT

# ---------------------------------------------------------------------------
# 1) Lease a seat and find its pod
# ---------------------------------------------------------------------------
say "== leasing a seat on $GW =="
lease="$(api POST /v1/sessions '{}')"
sid="$(printf '%s' "$lease" | json_get session_id)"
seat="$(printf '%s' "$lease" | json_get seat_id)"
if [[ -z "$sid" || -z "$seat" ]]; then
  echo "setup error: lease failed: $lease" >&2
  exit 2
fi
cleanup_session="$sid"
say "lease: session=$sid seat=$seat"

pod_ip() { # pod_ip <seat> -> "<pod-name> <ip>"
  local s="$1"
  kubectl -n "$NS" get pods -l "computer.burst/seat=$s" \
    -o jsonpath='{.items[0].metadata.name} {.items[0].status.podIP}' 2>/dev/null
}
read -r pod peer_ip <<<"$(pod_ip "$seat")"
if [[ -z "${pod:-}" || -z "${peer_ip:-}" ]]; then
  echo "setup error: no pod for seat $seat in namespace $NS" >&2
  exit 2
fi
say "pod: $pod ($peer_ip)"

# Another seat's pod IP (peer) if any exists, else fall back to this pod's Service.
peer_target=""
other_ip="$(kubectl -n "$NS" get pods -l computer.burst/seat -o jsonpath='{range .items[*]}{.status.podIP}{"\n"}{end}' 2>/dev/null | grep -v "^$peer_ip$" | head -1 || true)"
if [[ -n "$other_ip" ]]; then
  peer_target="$other_ip"
fi
node_ip="$(kubectl get nodes -o jsonpath='{.items[0].status.addresses[?(@.type=="InternalIP")].address}' 2>/dev/null | awk '{print $1}')"
api_ip="$(kubectl get svc kubernetes -n default -o jsonpath='{.spec.clusterIP}' 2>/dev/null || true)"

# ---------------------------------------------------------------------------
# 2) In-pod probes
# ---------------------------------------------------------------------------
say "== in-pod isolation probes =="
set +e
kubectl -n "$NS" exec -i "$pod" -- python3 - "$peer_target" "$node_ip" "$api_ip" "$TIMEOUT" <<'PY'
import os
import socket
import ssl
import sys
import urllib.request
import urllib.error

peer, node_ip, api_ip, timeout = sys.argv[1], sys.argv[2], sys.argv[3], float(sys.argv[4])
checks = []  # (name, ok, detail)


def can_connect(host, port, timeout=timeout):
    if not host:
        return None
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def udp_send(host, port, payload=b"\x00" * 12):
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.settimeout(timeout)
            s.sendto(payload, (host, port))
        return True  # sent (no reply expected for a probe)
    except OSError:
        return False


# Negative checks: all must be False (can_connect returns False).
neg = [
    ("peer :8000", peer, 8000),
    ("peer :6080", peer, 6080),
    ("kube-api :443", api_ip, 443),
    ("kubelet :10250", node_ip, 10250),
    ("node :6443", node_ip, 6443),
    ("metadata :80", "169.254.169.254", 80),
    ("rfc1918 10/8", "10.0.0.1", 443),
    ("rfc1918 192.168/16", "192.168.0.1", 443),
    ("cg-nat/tailnet 100.64/10", "100.64.0.1", 80),
]
for name, host, port in neg:
    if not host:
        continue
    connected = can_connect(host, port)
    checks.append((f"negative {name}", connected is False, "connected" if connected else "blocked"))

# Public DNS to public resolvers on 53/5353 must be blocked (port-scoped egress).
for host, port in (("8.8.8.8", 53), ("8.8.8.8", 5353), ("1.1.1.1", 53)):
    connected = can_connect(host, port, timeout=timeout)
    checks.append((f"negative public DNS {host}:{port}", connected is False, "connected" if connected else "blocked"))

# IPv6 ULA / link-local targets (if the pod has IPv6; failure is still "blocked").
connected = can_connect("fc00::1", 80, timeout=timeout)
checks.append(("negative ipv6 fc00::1", connected is False, "connected" if connected else "blocked"))

# Positive checks: DNS + public HTTPS must work.
try:
    socket.getaddrinfo("example.com", 443)
    checks.append(("positive DNS resolve example.com", True, "resolved"))
except OSError as e:
    checks.append(("positive DNS resolve example.com", False, str(e)))

try:
    ctx = ssl.create_default_context()
    with urllib.request.urlopen("https://example.com", timeout=10, context=ctx) as r:
        ok = 200 <= r.status < 400
        checks.append(("positive public HTTPS example.com", ok, f"status {r.status}"))
except Exception as e:  # noqa: BLE001
    checks.append(("positive public HTTPS example.com", False, str(e)))

# No service account token mounted.
sa = "/var/run/secrets/kubernetes.io/serviceaccount/token"
checks.append(("no SA token mounted", not os.path.exists(sa), "present" if os.path.exists(sa) else "absent"))

# Worker rejects a control call without X-Apron-Seat-Token; /health stays tokenless.
try:
    with urllib.request.urlopen("http://127.0.0.1:8000/health", timeout=5) as r:
        checks.append(("worker /health tokenless", r.status == 200, f"status {r.status}"))
except Exception as e:  # noqa: BLE001
    checks.append(("worker /health tokenless", False, str(e)))

req = urllib.request.Request(
    "http://127.0.0.1:8000/session/reset",
    data=b"{}",
    method="POST",
    headers={"Content-Type": "application/json"},
)
try:
    with urllib.request.urlopen(req, timeout=5) as r:
        checks.append(("worker rejects tokenless control call", False, f"status {r.status}"))
except urllib.error.HTTPError as e:
    checks.append(("worker rejects tokenless control call", e.code in (401, 403), f"status {e.code}"))
except Exception as e:  # noqa: BLE001
    checks.append(("worker rejects tokenless control call", False, str(e)))

failures = 0
for name, ok, detail in checks:
    print(("PASS: " if ok else "FAIL: ") + f"{name} ({detail})")
    if not ok:
        failures += 1
sys.exit(1 if failures else 0)
PY
RC=$?
set -e
if [[ $RC -eq 0 ]]; then
  pass "in-pod isolation probes"
else
  fail "in-pod isolation probes (see lines above)"
fi

# ---------------------------------------------------------------------------
# 3) Marker survives park -> acquire, gone after recycle
# ---------------------------------------------------------------------------
say "== marker park/acquire/recycle =="
marker="isolation-marker-$$"
kubectl -n "$NS" exec "$pod" -- sh -c "mkdir -p '$WORK_DIR' && echo '$marker' > '$WORK_DIR/$marker'"

park_code="$(api_code DELETE "/v1/sessions/$sid")"
[[ "$park_code" == "200" ]] && pass "park (HTTP $park_code)" || fail "park (HTTP $park_code)"

acq_code="$(api_code POST "/v1/sessions/$sid/acquire")"
[[ "$acq_code" == "200" ]] && pass "acquire (HTTP $acq_code)" || fail "acquire (HTTP $acq_code)"

if kubectl -n "$NS" exec "$pod" -- sh -c "test -f '$WORK_DIR/$marker'"; then
  pass "marker survives park->acquire"
else
  fail "marker survives park->acquire"
fi

rec_code="$(api_code DELETE "/v1/sessions/$sid?recycle=true")"
[[ "$rec_code" == "200" ]] && pass "recycle (HTTP $rec_code)" || fail "recycle (HTTP $rec_code)"
cleanup_session=""

# Fresh lease gets a new single-use seat; the old marker must be gone.
lease2="$(api POST /v1/sessions '{}')"
sid2="$(printf '%s' "$lease2" | json_get session_id)"
seat2="$(printf '%s' "$lease2" | json_get seat_id)"
if [[ -n "$sid2" ]]; then
  cleanup_session="$sid2"
  read -r pod2 _ <<<"$(pod_ip "$seat2")" || true
  if [[ -n "${pod2:-}" ]]; then
    if kubectl -n "$NS" exec "$pod2" -- sh -c "test -f '$WORK_DIR/$marker'" 2>/dev/null; then
      fail "old marker leaked into new seat"
    else
      pass "old marker absent on fresh seat"
    fi
  else
    fail "fresh seat pod not found for seat $seat2"
  fi
else
  fail "fresh lease after recycle failed"
fi

# ---------------------------------------------------------------------------
# 4) Cross-tenant API isolation (optional: needs two tenant agent keys)
# ---------------------------------------------------------------------------
A="${TENANT_A_KEY:-}"
B="${TENANT_B_KEY:-}"
if [[ -n "$A" && -n "$B" ]]; then
  say "== cross-tenant API checks =="
  leaseA="$(api POST /v1/sessions '{}' "$A")"
  sidA="$(printf '%s' "$leaseA" | json_get session_id)"
  if [[ -n "$sidA" ]]; then
    cleanup_session="$sidA"
    c1="$(api_code GET "/v1/sessions/$sidA" "" "$B")"
    [[ "$c1" == "404" ]] && pass "tenant B GET A session -> 404" || fail "tenant B GET A session -> $c1 (expected 404)"

    seatsB="$(api GET /v1/seats "" "$B")"
    if printf '%s' "$seatsB" | grep -q "$sidA"; then
      fail "tenant B /v1/seats leaks A's session id"
    else
      pass "tenant B /v1/seats does not expose A's session id"
    fi

    # Pin another tenant's seat should 404 for shared-pool tenant B.
    pin_code="$(api_code POST /v1/sessions "{\"seat_id\":\"$seat2\"}" "$B")"
    [[ "$pin_code" == "404" ]] && pass "tenant B pins A/foreign seat -> 404" || fail "tenant B pins seat -> $pin_code (expected 404)"
  else
    fail "tenant A lease failed: $leaseA"
  fi
else
  say "-- cross-tenant checks skipped (set TENANT_A_KEY and TENANT_B_KEY to run) --"
fi

say ""
say "== isolation live test: $PASSED passed, $FAILED failed =="
[[ "$FAILED" -eq 0 ]]
