#!/usr/bin/env python3
"""test-stream-auth-lookup.py — stream-handle-event takes the subscription from
the stored stream state, never from its caller.

lib/stream/stream-handle-event.sh authenticates inbound stream events (RC-4 /
F-10). Earlier it took the subscription, and with it
`authentication.kind` and `audit_warning_acknowledged`, from the same stdin
document as the event. Whoever wrote that document chose its own
authentication: an inline {"kind": "none", "audit_warning_acknowledged": true}
was accepted for a stream that was never initialised.

Now the subscription is the one in the stream's stored state
(stream-state-get.sh, Qdrant) whose `source` equals the event's `source`. An
inline `subscription` is ignored.

A mock Qdrant serves the stream states below on 127.0.0.1 (ephemeral port,
stopped on exit). No n8n key is set, so an accepted event takes the manual
path (rc 0, "manual_dispatch").

Exit 0 = all pass, 1 = any failure.
"""
import json
import os
import subprocess
import sys
import tempfile
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
HANDLE = ROOT / "lib" / "stream" / "stream-handle-event.sh"
PASS = 0
FAIL = 0


def rec(name, ok, detail=""):
    global PASS, FAIL
    if ok:
        PASS += 1
        print(f"PASS: {name}")
    else:
        FAIL += 1
        print(f"FAIL: {name} {detail}")


def point_id(stream_id):
    return str(uuid.uuid5(uuid.NAMESPACE_OID, f"kernel_stream_state:{stream_id}"))


def state(stream_id, auth):
    return {"schema_version": "3.0", "domain": "soc", "stream_id": stream_id,
            "subscriptions": [{"source": "edr.alerts", "kind": "webhook", "authentication": auth}]}


SECRET_AUTH = {"kind": "shared_secret", "secret_ref": "env://T_STREAM_SECRET",
               "verification_field": "token"}
STATES = {point_id(sid): state(sid, auth) for sid, auth in {
    "s-noack": {"kind": "none"},
    "s-ack": {"kind": "none", "audit_warning_acknowledged": True},
    "s-secret": SECRET_AUTH,
}.items()}


class Qdrant(BaseHTTPRequestHandler):
    def do_GET(self):
        pid = self.path.rstrip("/").rsplit("/", 1)[-1]
        st = STATES.get(pid)
        body = json.dumps({"result": {"id": pid, "payload": st}} if st
                          else {"status": {"error": "Not found"}}).encode()
        self.send_response(200 if st else 404)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


srv = ThreadingHTTPServer(("127.0.0.1", 0), Qdrant)
threading.Thread(target=srv.serve_forever, daemon=True).start()
tmp = Path(tempfile.mkdtemp(prefix="stream-auth-"))
(tmp / "home").mkdir()
FALLBACK = tmp / "fallback.jsonl"
ENV = {k: v for k, v in os.environ.items() if k not in ("N8N_API_KEY", "GOVERNANCE_AUDIT_DB",
                                                         "GOVERNANCE_DATA_DIR", "GOVERNANCE_PLUGIN_ROOT")}
ENV.update({"HOME": str(tmp / "home"), "AUDIT_DB_OVERRIDE": str(tmp / "none" / "audit.db"),
            "CONDUCTOR_AUDIT_FALLBACK": str(FALLBACK),
            "QDRANT_URL": f"http://127.0.0.1:{srv.server_address[1]}",
            "T_STREAM_SECRET": "s3cret"})

INLINE_NONE = {"source": "edr.alerts", "kind": "webhook",
               "authentication": {"kind": "none", "audit_warning_acknowledged": True}}
EVENT = {"source": "edr.alerts", "alert": "x"}


def handle(stream_id, doc=None, files=None, env=None):
    args = ["bash", str(HANDLE), "--stream-id", stream_id]
    stdin = None
    if files:
        ev, au = tmp / "ev.json", tmp / "au.json"
        ev.write_text(json.dumps(files[0]))
        au.write_text(json.dumps(files[1]))
        args += ["--event-file", str(ev), "--auth-file", str(au)]
    else:
        args.append("--stdin")
        stdin = json.dumps(doc)
    FALLBACK.write_text("")
    p = subprocess.run(args, input=stdin, capture_output=True, text=True, env=env or ENV,
                       check=False, timeout=120)
    events = [json.loads(l)["event_type"] for l in FALLBACK.read_text().splitlines() if l.strip()]
    return p, events


def out(p):
    return f"rc={p.returncode} out={p.stdout.strip()[:220]}"


# 1. An uninitialised stream with an inline, "acknowledged"
#    kind=none subscription. It must be rejected, and the attempt audited.
p, ev = handle("never-initialised", {"event": EVENT, "auth": {}, "subscription": INLINE_NONE})
rec("uninitialised stream + inline kind=none is rejected (KER-SE-001, rc 2)",
    p.returncode == 2 and "KER-SE-001" in p.stdout, out(p))
rec("uninitialised stream: stream.event_auth_failure audited, nothing handled",
    "stream.event_auth_failure" in ev and "stream.event_handled" not in ev, f"events={ev}")

# 2. Stored kind=none WITHOUT the init acknowledgement; the caller claims one.
p, ev = handle("s-noack", {"event": EVENT, "auth": {}, "subscription": INLINE_NONE})
rec("stored kind=none without acknowledgement is refused despite an inline ack (KER-SE-004)",
    p.returncode == 5 and "KER-SE-004" in p.stdout, out(p))

# 3. Control: stored kind=none WITH the acknowledgement is accepted.
p, ev = handle("s-ack", {"event": EVENT, "auth": {}})
rec("control: stored, acknowledged kind=none is accepted",
    p.returncode == 0 and '"auth_kind":"none"' in p.stdout.replace(" ", ""), out(p))
rec("control: stream.event_handled audited", "stream.event_handled" in ev, f"events={ev}")

# 4. Stored shared_secret; the caller supplies kind=none and a wrong token.
p, ev = handle("s-secret", {"event": EVENT, "auth": {"token": "wrong"}, "subscription": INLINE_NONE})
rec("inline subscription cannot replace the stored shared_secret (wrong token rejected)",
    p.returncode == 5 and "KER-SE-004" in p.stdout, out(p))

# 5. Stored shared_secret with the right token is accepted.
p, ev = handle("s-secret", {"event": EVENT, "auth": {"token": "s3cret"}})
rec("stored shared_secret with the right token is accepted",
    p.returncode == 0 and '"auth_kind":"shared_secret"' in p.stdout.replace(" ", ""), out(p))

# 6. An event whose source has no subscription in the stored state.
p, ev = handle("s-secret", {"event": {"source": "idp.events"}, "auth": {"token": "s3cret"}})
rec("event source with no stored subscription is rejected (KER-SE-004)",
    p.returncode == 5 and "KER-SE-004" in p.stdout, out(p))

# 7. --event-file/--auth-file can now authenticate (they never could carry a subscription).
p, ev = handle("s-secret", files=(EVENT, {"token": "s3cret"}))
rec("--event-file/--auth-file authenticate against the stored subscription",
    p.returncode == 0 and '"auth_kind":"shared_secret"' in p.stdout.replace(" ", ""), out(p))

# 8. Stream state unavailable (Qdrant unreachable): fail closed.
p, ev = handle("s-ack", {"event": EVENT, "auth": {}, "subscription": INLINE_NONE},
               env=dict(ENV, QDRANT_URL="http://127.0.0.1:9"))
rec("stream state unavailable fails closed (KER-SE-004, rc 5)",
    p.returncode == 5 and "KER-SE-004" in p.stdout, out(p))
rec("stream state unavailable: stream.event_auth_failure audited",
    "stream.event_auth_failure" in ev, f"events={ev}")

srv.shutdown()
for f in sorted(tmp.rglob("*"), reverse=True):
    f.rmdir() if f.is_dir() else f.unlink()
tmp.rmdir()
print(f"test-stream-auth-lookup: {PASS} passed, {FAIL} failed")
sys.exit(0 if FAIL == 0 else 1)
