# Panel lenses and neutral brief

## Orthogonal lens catalog

Assign framed reviewers distinct primary lenses before assigning additional cross-model twins. A twin investigates the same question independently and receives neither the primary review nor its conclusions.

| Lens | Primary question | Evidence to seek |
|---|---|---|
| `theory` | Is the reasoning valid under its stated assumptions? | Derivations, dimensions, limiting cases, counterexamples, error scales |
| `implementation` | Does the proposed mechanism work through normal entry points? | Code paths, invariants, boundary cases, reproducibility, regressions |
| `evidence` | Does the raw evidence justify the claim? | Provenance, independent controls, denominators, uncertainty, missing observations |
| `risk` | Under what conditions does this approach fail? | Confounders, resource assumptions, operational constraints, failure modes and mitigations |
| `alternatives` | Which competing option is strongest and when should the decision change? | Comparable baselines, trade-offs, pivot triggers, smallest discriminating experiment |
| `unframed` | What questions arise independently from the user goal and raw file list? | Self-selected evidence and falsification tests; no brief or prescribed lens |

## Model-affinity routing

The runner chooses one primary seat per available family first, fills the remaining primary lenses in roster order, then pairs extra seats with a different model whenever possible. A single-model panel can only replicate within that model. One seat in a panel of at least six is reserved for the unframed review, preferring Neon or Carbon.

| Model | Ordered lens preferences | Default effort |
|---|---|---|
| `gpt-6.3-astra` | theory, risk, evidence, alternatives, implementation | high (panel latency override) |
| `gpt-6.2-sol` | implementation, evidence, risk, theory, alternatives | xhigh |
| `Gemini Neon` | evidence, alternatives, risk, theory, implementation | high |
| `Gemini Carbon` | risk, alternatives, evidence, implementation, theory | high (maximum) |
| `Gemini Helium` | evidence, implementation, risk, alternatives, theory | high |

### Model calibration clauses

- **Astra:** Make all assumptions explicit. Test derivations using counterexamples, limiting cases, unit checks, and raw magnitudes. Scale each concern against the stated error tolerance and practical acceptance criteria.
- **Sol:** Trace concrete code/data paths through normal entry points. Separate reproducible defects from hypothetical edge cases. State the smallest executable check and the exact observation that would falsify the claim.
- **Gemini (Neon, Carbon, Helium):** Cross-check broad interpretations against exact raw evidence. Treat attractive narratives and consensus as hypotheses. Identify missing controls and compare plausible opposing explanations using common criteria.
- **All models:** Seek falsification first. For each finding include severity, confidence, `file:line` and a supporting quote or explicit missing evidence, and a falsification condition. Include the strongest realistic alternative, its pivot trigger, and minimal pass/fail/stop verification. A lack of evidence stays `UNVERIFIED`.

## `inputs/BRIEF.md` template

Fill the following five sections before fan-out. The raw file list may contain project source or pre-fetched snapshots. Supply the real user goal and raw file list to the runner using `--topic` and `--files` so its unframed seat can work independently. Use `--out-dir` pointing to a dedicated run if snapshots have already been staged under `inputs/snapshots/`. The runner rewrites absolute snapshot references relative to the project in Codex stdin to avoid embedding the run's absolute directory path.

```markdown
# Neutral Review Brief

## User Goal & Hard Constraints
- [Quote or faithfully restate the requested outcome and explicit constraints.]

## Verified Facts & Raw File Paths
- [Fact, provenance, and exact local path with line/range if known.]
- [Relevant raw data, project source, or input snapshot paths.]

## Unverified Assumptions
- [Assumption, provenance, and potential observation that would invalidate it.]

## Open Questions
- [State each uncertainty neutrally without proposing the preferred answer.]

## Acceptance Criteria
- [Measurable pass and fail thresholds, constraints, and stopping conditions.]
```

Keep the brief free of Commander preferences, previous audits, rankings, and proposed verdicts. Treat remote snapshots as frozen evidence and make their provenance and collection time explicit. After fan-out, preserve the exact brief bytes for any retries. A changed goal or evidence set requires a fresh panel.
