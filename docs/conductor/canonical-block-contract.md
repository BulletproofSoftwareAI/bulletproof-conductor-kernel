# The Canonical Block Contract

**Status:** contract of record. **Scope:** kernel-only record — `docs/**` is declared under
`a12_never_propagates` in `scripts/copies-manifest.json` and is never copied between roots.

This file states the **whitespace boundary rule** for the canonical dispatcher block, for all
three of its consumers. It exists because the rule is enforced in a script, exercised by a
test, and relied on by a re-sync generator, and a rule held in three places and written down
in none is a rule that drifts.

---

## 1. What the canonical block is

`lib/dispatcher-core.md` in the kernel is the **canonical source** of the orchestration prose.
Its body is duplicated verbatim into every consumer command file, fenced by two markers:

```
<!-- BEGIN_CANONICAL source="…" sync_hash="<64 hex>" -->
…body…
<!-- END_CANONICAL -->
```

The source, its mirror and its consumers are enumerated from
`scripts/copies-manifest.json` — `canonical_source`, `canonical_source.mirrored_to` and
`canonical_consumers` — and **never** hardcoded (NC-18 / NC-22 / NC-23). Together those five
files are referred to in the plan as **the five chain files**.

## 2. THE RULE

> **The extractor strips exactly one leading blank line immediately after the `BEGIN_CANONICAL`
> marker, and exactly one trailing blank line immediately before the `END_CANONICAL` marker.
> It strips nothing else.**

The rule is **positional and bounded to one line at each end**. It is not a blank-line amnesty.
A blank-line difference anywhere else in the body — including the second of two consecutive
blanks at a boundary — is **drift**, and is reported as drift.

Consequences, stated as arithmetic so a re-sync can be checked rather than trusted:

| quantity | value today |
|---|---|
| canonical body (`lib/dispatcher-core.md`) | 378 lines |
| anchored extraction from a conforming consumer (**raw**) | 380 lines |
| after the boundary rule | 378 lines |

A consumer whose raw extraction is **not** body + 2 is either not padded in the conforming
shape or carries real drift. Both are visible: `ci-dispatcher-diff.sh` prints
`extracted: <raw> lines (raw) / <n> lines (after boundary rule)` for every consumer, so the
raw figure is auditable independently of the verdict.

## 3. Why this rule and not the alternatives

Both alternatives were considered in A5 Step 2 and are **rejected**. They are recorded here
because a rejected option with no recorded reason gets re-proposed.

**Rejected — delete the blank lines from the consumer files.** It edits live command files
(one of them SOC's) to accommodate a tool; it must be redone by hand on every regeneration;
and it leaves any regenerator free to reintroduce the blanks silently. The extractor rule is
applied once and cannot regress.

**Rejected — compare with `diff -B` (ignore all blank lines).** It would also hide a genuine
blank-line-only hunk anywhere in the 378-line body. This is not hypothetical: it is exactly
what **case 10** of the suite demonstrates — see §5.

## 4. Where the rule is implemented

`scripts/ci-dispatcher-diff.sh`:

- stated as **rule 4** in the CONTRACT OF RECORD header;
- implemented in `strip_boundary_blanks()`, which is applied to the raw anchored extraction
  before the content comparison;
- the comparison itself is a plain `diff -q` against the canonical body — **no** `-B`, **no**
  `-w`, **no** `-b`. The boundary rule is the *only* whitespace normalisation performed, and
  it is performed in one function rather than smuggled into a diff flag.

The file is declared `identical_everywhere` with `roots: ["kernel","bp_kernel"]` (NC-22:
neither dev root ships `lib/dispatcher-core.md`, so the detector reaches those roots through
`.roots` rather than shipping to them).

## 5. Where the rule is PROVED — and why it takes two cases, not one

`tests/test-dispatcher-diff.sh`, declared `identical_everywhere` with the same two roots:

| case | fixture | expected |
|---|---|---|
| **9** | block differs **only** by one leading and one trailing blank | exit **0** |
| **10** | same two boundary blanks **plus** one blank line **in the middle** | exit **1** |

Case 9 alone proves only that *something* is stripped. Case 10 is what proves the rule is
**bounded**. The two cases pin it from opposite sides, which was verified by mutation on
2026-09-14 rather than argued:

| mutation applied to a scratch copy of the detector | case 9 | case 10 |
|---|---|---|
| none (the shipped implementation) | PASS | PASS |
| boundary rule removed (raw extraction compared as-is) | **FAIL** | PASS |
| comparison replaced with `diff -B` (the rejected amnesty) | PASS | **FAIL** |

Neither mutation is caught by any other case in the suite. **Removing case 10 makes the
`diff -B` substitution invisible.**

## 6. The rule binds the re-sync generator too

Any regeneration of a consumer's block — A5 Step 0's `bp_dev` re-sync, A8 Step 5's re-sync of
all three — must write the block in the shape the rule expects: `BEGIN` marker, **one** blank,
the canonical body verbatim, **one** blank, `END` marker. Marker positions are resolved at run
time with the anchored expressions; the `begin`/`end`/`extracted_lines` fields in
`copies-manifest.json` are **recorded measurements, not offsets**, and must never be used to
seek.

Applied at A5 Step 0, this took `bp_dev/commands/conduct.md` from a 381-line raw extraction to
**380**, the one removed line being the `gate-contract-canonical-eight` anchor comment
inherited from `bp_kernel`. Every line below `END_CANONICAL` was verified byte-for-byte
unchanged; only the marker's own line number moved, 611 → 610.

## 7. Marker matching — a standing precondition of this rule

The boundary rule operates on the region the markers delimit, so it is only as sound as the
marker match. **Markers are matched ONLY at line start, always**, taking the first anchored
`BEGIN` and the first anchored `END` after it. "Last match" is specifically forbidden. Three
traps require this and are documented at length in the suite's header:

1. one consumer command file mentions `BEGIN_CANONICAL` in prose six lines *before* the real marker;
2. `lib/dispatcher-core.md:5` names **both** markers in prose *inside the body*, so every
   consumer carries both tokens inside its own block by construction, forever;
3. the last line of the body mentions `` `sync_hash:` `` in prose, so an unanchored colon-form
   matcher reads a prose sentence as the declared hash.

---

**Change control.** This contract may be changed only by a task that changes
`strip_boundary_blanks()` **and** the case 9 / case 10 expectations **and** this file, in one
commit, across both declared roots. A change to any one of the three alone is drift.
