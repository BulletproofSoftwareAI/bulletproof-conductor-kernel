---
name: conductor-dashboard-integration
description: |
  How a conductor run is watched from outside Claude Code. The contract is one file, conductor-state.json in the project root, described by the kernel's schemas/workflow-state.schema.json. Any tool can read it. The BPS.ai Dashboard in the Bulletproof suite shows it in its "Current project" panel. Use when someone asks how to watch a conductor run, how the dashboard gets its data, or how to read conductor-state.json from another tool.
---

# Dashboard Integration

## The contract

The conductor integrates with viewers through one file. It writes its state to
`conductor-state.json` in the project root. The kernel describes that file in
`schemas/workflow-state.schema.json`.

After each Write or Edit of `conductor-state.json`, the kernel's
`hooks/scripts/post-state-write.sh` hook checks the file against that schema when Python's
`jsonschema` module is installed. It warns on a mismatch.

The kernel ships no server, no event stream and no user interface. Nothing pushes updates.
A viewer reads the file.

## Watch a run without the suite

`conductor-state.json` is a documented JSON file, so any tool can read it. Read it again to
see the latest state. For example, with `jq`:

```bash
jq '{project_name, current_phase, current_step, verification_status}' conductor-state.json
```

Write a reader with these rules in mind:

- **Every field is optional.** The schema has no required fields.
- **Expect more than one shape.** Real state files write some fields in shapes the schema
  does not list. `open_decisions` holds objects as well as strings, and `phases_planned` can
  be a list.
- **Treat every value as untrusted text.** An agent wrote it. Escape it before you display
  it, and never turn it into a link, a command or a request.

## The BPS.ai Dashboard

The Bulletproof suite,
[bulletproofsoftware](https://github.com/BulletproofSoftwareAI/bulletproofsoftware), shows the
current run on its BPS.ai Dashboard. The Overview page has a "Current project" panel. The
Project page shows the same panel and adds the run's open decisions.

The panel shows:

- the project name
- the milestone track (`phases_planned`, placed by `current_phase`)
- the current step
- counts of completed, blocked and failed tasks
- the gates (`verification_status`)
- the time of the last update (the state file's modification time)
- how many other runs the workspace holds
- each state file it could not read, with the reason

How it gets the data:

- Projects live in the suite's workspace, under `/work`. A read-only exporter,
  `bp-project-state`, finds each `conductor-state.json` one folder below `/work`.
- It checks each field it reads against the kernel schema. A field in the wrong form is
  left out and listed as a problem.
- It serves a small summary behind a token. Only the dashboard can reach it.
- The run whose state file changed last is the current one. Other runs are counted.
- Limits: it skips files over 2 MB, cuts every string to 300 characters, and returns at most
  20 runs and 200 tasks per list.
- The dashboard asks the exporter every 10 seconds and renders the page from its latest copy.
  It does not push updates to an open page. Reload the page to see new state. A copy older
  than 30 seconds shows as "Stale", never as live.

The dashboard sees only runs under the suite's `/work`. A run elsewhere does not appear
there. Read its file directly instead.

For setup steps, see `references/setup-guide.md`.
