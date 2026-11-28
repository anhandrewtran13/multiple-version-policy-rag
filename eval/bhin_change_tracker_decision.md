# Decision: Change Tracker for BHINs (v1)

**Recommendation: `skip_for_v1` — ask-only on latest.**

Evidence from `uv run python eval/bhin_change_tracker_probe.py` (latest JSON under `eval/results/`, gitignored).

## Findings

1. **Stock `document-rag diff` does not apply.** Index has 3 same-family pairs; all are same `V.x` reissue/duplicate PDFs, not edition bumps. Real BHIN “editions” are supersession hops across notice ids (`25-017 → 26-004`, etc.).
2. **BHIN-aware compare works structurally.** PURPOSE / BACKGROUND / POLICY (and similar) headings align on probe pairs; long chains (network adequacy, DMC-ODS) also sectionize.
3. **LLM change notes can be useful** when we do force a supersession compare (avg useful_ratio ≈ 0.83 on fee-increase and member-handbook hops — e.g. fee % 20→15, effective dates, CY 2026→2027). That is a later feature, not a v1 blocker.
4. **v1 quality already targets ask-on-current** (`eval/bhin_quality_questions.json`, 10/10 on last pass). No change-vs-prior questions in that set.

## What this means

| Path | v1 |
| --- | --- |
| Ask / search current notices (`is_latest`) | Ship |
| Supersession metadata (prefer current, forbid predecessors) | Keep |
| Change Tracker / indexed section change notes for BHINs | Skip |
| Later: supersession pairer + BHIN sectionizer + `diff` | Only if users ask “what changed vs prior notice?” |

## Re-run

```sh
uv run python eval/bhin_change_tracker_probe.py
uv run python eval/bhin_change_tracker_probe.py --no-llm   # structural only
```
