# Test — Schema Validation (Workflow + Stream State)

**Implements**: kernel-api.md §7 — `workflow-state.schema.json` and `stream-state.schema.json` base contracts.

## Goal

Verify that the kernel's base state schemas validate representative fixtures and reject malformed ones. This is a prose procedure; no programmatic harness or fixture files ship.

## Workflow-state schema fixtures

### Positive fixtures (MUST validate)

1. **Minimal v3.0**:
   ```json
   {
     "schema_version": "3.0",
     "project_name": "demo",
     "current_phase": { "number": 0, "name": "init" },
     "current_step": "task1",
     "task_queue": [],
     "completed_tasks": [],
     "verification_status": {}
   }
   ```

2. **Legacy v2.0** (missing `domain` and `domain_extensions` — must validate per REQ-CDV-002):
   Same as (1) but `schema_version: "2.0"` and no `domain` field.

3. **Live v1.0** (the in-flight conductor-state.json shape from the upstream conductor-plugin domain):
   Same as (1) but `schema_version: "1.0"`.

4. **With domain_extensions**:
   Adds `{"domain_extensions": {"investigation_id": "INV-123", "alert_ids": ["alert-1"]}}` — kernel must validate without inspecting the contents.

### Negative fixtures (MUST reject)

1. `schema_version: "4.0"` → fail (not in enum).

The shipped workflow-state schema is deliberately permissive, so these validate (they are NOT negative fixtures): a missing `project_name` (`required` is empty), an unknown `verification_status` value such as `"invalid_verdict"` (free-form string since the 2026-05-19 reconciliation), and a top-level extra property such as `arbitrary_key` (top-level `additionalProperties: true`; RC-13 / F-18 is specified, not implemented).

## Stream-state schema fixtures

### Positive (MUST validate)

1. **Minimal**:
   ```json
   {
     "schema_version": "3.0",
     "domain": "soc",
     "stream_id": "wf-1",
     "subscriptions": [
       {
         "source": "edr.alerts",
         "kind": "webhook",
         "authentication": { "kind": "hmac", "secret_ref": "vault://x", "verification_field": "header.X-Signature" }
       }
     ]
   }
   ```

### Negative (MUST reject)

1. Subscription with `authentication.kind: "none"` and `audit_warning_acknowledged: false` → at validation time the schema accepts both forms; the kernel's `stream.init` rejects with `KER-SI-005` (RC-4 / F-10) — schema layer alone is insufficient, kernel logic enforces.
2. Missing `subscriptions[].authentication` → fail (required).
3. Top-level extra property → fail (`additionalProperties: false`).

## Procedure

Manual validation using `ajv` or Python `jsonschema`:

```bash
python3 -c "
import json
from jsonschema import validate
schema = json.load(open('schemas/workflow-state.schema.json'))
fixture = json.load(open('tests/fixtures/workflow-state-minimal.json'))
validate(fixture, schema)
print('OK')
"
```

Fixture files are NOT shipped: write each fixture above to a file of your own and point the snippet at it.

## Pass criteria

All positive fixtures validate; all negative fixtures fail with the documented error mode.
