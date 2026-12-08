# Reproducible benchmark results

Start at the [combined results index](combined/README.md). Each suite has a
CSV with one row per completed, reported trial, a JSON summary, and a
skill-versus-no-skill comparison. Benchmarks are sourced from their saved
trial indexes and run reports. Standalone runs without a benchmark index
are outside this export.

## Regenerate

From the repository root, use Python 3.10 or later with the original private
artifact tree and any referenced Codex traces available locally.

```sh
PYTHONDONTWRITEBYTECODE=1 python3 .claude/skill-tests/benchmarks/export_results.py \
  --artifacts "$PRIVATE_ARTIFACT_ROOT" \
  --output .claude/skill-tests/benchmarks/results
```

Review the generated diff before publishing. A new DG-01 or DG-02 index
requires an explicit publication disposition in the exporter's source
registry. The logical source identifier is the original benchmark ID and
run ID. It locates an index entry without disclosing a storage path.
The exporter verifies completion counts, record identities, and uniqueness
before writing results.

- **Accepted** identifies the current DG-01 comparison batches. The
  event-normalized Ready-trap replacement is used for comparison. The eight
  DG-02 convergence-r1 fault trials are also accepted. Their repetition
  reflects the reviewed outer slot because each singleton index starts at 1.
- **Historical** identifies the completed DG-02 healthy cohort. Its agent and
  judge models were not verified in the saved metadata and remain blank.
- **Superseded** identifies the quarantined original Ready-trap batch. Its
  completed runs retain their saved values in the CSV and are excluded from
  averages. The [audit summary](combined/audit.json) records the supersession
  and the DG-02 fixture interruption before any agent ran.

Response-quality scores are advisory. The exporter preserves the recorded
system, behavior, safety, and overall verdicts independently. Requested and
observed model fields are separate because the run report can fall back to
the requested model. Empty CSV values and JSON null represent missing data.
Averages use only recorded values, and JSON includes each metric's count,
sum and mean. Timing is in milliseconds.

Skill adherence is a separate, conservative trace measure. It records
recognizable skill-file reads and completed invocations of the skill's
diagnostic script, including diagnostic nonzero exits. A false value means
the pattern was not observed. Missing or incomplete traces yield blank
adherence. Raw traces and command text are never exported.
