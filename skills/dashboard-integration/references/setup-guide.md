# Watching a Conductor Run

A conductor run writes its state to `conductor-state.json` in the project root. The kernel
describes that file in `schemas/workflow-state.schema.json`. There are two ways to watch it.

## Option 1: read the file

You need nothing but the file. It is plain JSON, so any tool can read it. For example:

```bash
jq '{project_name, current_phase, current_step, verification_status}' conductor-state.json
```

Read the file again to see the latest state. Every field is optional, some fields come in
more than one shape, and every value was written by an agent. Escape values before you
display them.

## Option 2: the BPS.ai Dashboard

The BPS.ai Dashboard is part of the Bulletproof suite,
[bulletproofsoftware](https://github.com/BulletproofSoftwareAI/bulletproofsoftware). Its
"Current project" panel shows the run in the suite's workspace. It is not a separate app.

1. **Install the suite.** Follow its
   [install guide](https://github.com/BulletproofSoftwareAI/bulletproofsoftware/blob/main/docs/install.md).
   It ends at the suite's setup page.
2. **Put the project in `/work`.** The dashboard reads runs one folder below the
   workspace's `/work`. The suite's README, section
   ["The terminal"](https://github.com/BulletproofSoftwareAI/bulletproofsoftware#the-terminal),
   gives the command. From the folder that holds the project:

   ```
   tar -c myproject | docker compose --env-file images.lock exec -T -u 7400 workspace tar -x -C /work
   ```

3. **Run the conductor in the suite's Terminal.** The conductor writes
   `conductor-state.json` in the project folder. The panel shows the run once that file
   exists.

The dashboard refreshes its copy every 10 seconds. It does not push updates to an open page,
so reload the page to see new state.

## What the panel tells you

- **"No project yet."** No project folder under `/work` holds a `conductor-state.json`.
- **"Not read"** with a folder and a reason. The exporter skipped that state file. Reasons
  include "larger than 2 MB", "not valid JSON", "not a JSON object", "not UTF-8" and
  "more than one hard link".
- **A list of problems under the run.** A field the panel reads did not match the kernel
  schema, so the panel left it out. Fix the field in `conductor-state.json`.
- **"Stale"** with the time of the last good copy. The dashboard has not refreshed the panel
  for more than 30 seconds. The panel shows a fix line.
