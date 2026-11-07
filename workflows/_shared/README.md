# Shared n8n Workflows (`workflows/_shared/`)

Per REQ-XCT-009, this directory holds the **generic shared subset** of n8n workflow templates that move out of the originating private memory server's workflow set and into the kernel.

## Status

One proof-of-concept workflow ships: `audit-emitter-poc.json` (a scheduled skill-discovery job that builds an audit row and POSTs it to a `kernel.audit_emit` HTTP endpoint; no such endpoint ships with the kernel, so you must provide one). The memory-maintenance workflows stay with the memory server. A later phase (n8n workflow library) would add the workflows that domain plugins consume cross-cutting.

## Convention

When workflows ship here, follow the per-file convention:

```
<workflow-name>.json          # n8n workflow export
<workflow-name>.README.md     # purpose, required credentials, audit emissions
```

Workflows MUST use the `n8n-audit-emitter` Code-node template (`templates/n8n-audit-emitter.json`) for any audit emission, per REQ-XCT-002.

## Phase mapping

- Phase 1: empty directory + README.
- Phase 3: stream-mode primitives implementation; `audit-emitter-poc.json` landed here.
- Phase 6: full n8n workflow library populates `workflows/_shared/` and per-domain `workflows/` paths in consuming plugins.
