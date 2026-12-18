---
description: "Convene the Knighted Roundtable through the existing sovereign council"
argument-hint: "Question for the advisor, panel and judge"
---

# /round-table

Use the Knighted Roundtable mode of `grip-sovereign-council`: an advisor sharpens the question, a panel answers it, and an exogenous judge seals the verdict. This command adds no orchestration engine.

## Dry run

```bash
grip-sovereign-council --help
```

This prints usage, the default panel and the default judge without calling a provider. The CLI has no separate non-network execution flag. An unknown seat is refused with exit 2 before any paid call. Any valid seat line with a prompt is a live, billable run.

## Live

```bash
grip-sovereign-council --advisor astra --speakers deepseek,xai,groq --judge gemini-carbon "your question"
```

Exit 0 means the judge succeeded and at least two speakers answered. Exit 1 means the sitting failed that threshold. `NO QUORUM` is not a verdict.

## Vendor-disjoint judging

Always pass `--judge` explicitly. Its vendor must differ from every speaker, the advisor and the harness that produced the work under review. The producer is never the verifier (`rules/exogenous-anchor-law.md`).

The judge must be a registry seat, never a subscription CLI seat. The advisor never sits on the bench.

## Verify the sealed record

```bash
grip-sovereign-council --verify <sha|path>
grip-sovereign-council --verify <path> --idr <leaf.jsonl> --pubkeys <keys.json>
grip-sovereign-council --show <sha|path>
grip-sovereign-council --merkle
```

Verification exits 0 when clean, 2 when `TAMPERED`, and 1 when unreadable. A clean result proves integrity only. Attribution also needs `--idr` and `--pubkeys`. Neither check proves the answers are correct.

## Privacy limits

The existing provider transport redacts the prompt and advisor brief before third-party calls. Redaction is a safety floor, not permission to send sensitive material. The sealed record stores the original prompt, advisor brief and answers on disk, so sharing a record shares that content. Never include secrets, credentials, personal data, privileged material or client material. Use `/local` for sensitive content.

The command starts no background job and makes no source-code edits.

## Related

- `/council` — the direct sovereign and HAL council surfaces.
- `/frontier` — harness-aware frontier routing.
- `/research-council` — the deep-research workflow.
- `/llm` — model and routing controls.
- `/local` — on-device inference.
