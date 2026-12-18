---
description: "Convene the existing sovereign or HAL Gateway council"
argument-hint: "Question for the selected council"
---

# /council

Choose the existing council engine that fits the task. This command adds no orchestration engine.

| Surface | Engine | Behaviour |
|---------|--------|-----------|
| Sovereign council | `grip-sovereign-council` | Sealed verdicts; zero Anthropic by default |
| HAL Gateway council | `grip-council` | Rosters `council`, `agora`, `open` and `exogenous` |

## Dry run

```bash
grip-sovereign-council --help
grip-council --help
```

Both help commands print usage without calling a provider. Every valid `grip-council` invocation with a question is live. The sovereign CLI refuses an unknown seat with exit 2 before any paid call.

## Live

```bash
grip-sovereign-council --speakers deepseek,openai,groq --judge gemini-carbon "your question"
grip-council "your question" --roster open --synthesize
grip-council --stdin --roster agora < question.txt
```

For the sovereign path, exit 0 means the judge succeeded and at least two speakers answered; exit 1 means otherwise. For `grip-council`, exit 0 means at least two distinct non-Anthropic families answered, and exit 3 means they did not.

## Vendor-disjoint judging

Always pass the sovereign `--judge` explicitly. Its vendor must differ from every speaker and from the harness that produced the work under review. The producer is never the verifier (`rules/exogenous-anchor-law.md`). The judge must be a registry seat, never a subscription CLI seat.

Inside Claude Code, prefer `grip-council --roster open`: the `council` roster includes one Anthropic voice.

## Verify the sealed record

```bash
grip-sovereign-council --verify <sha|path>
grip-sovereign-council --verify <path> --idr <leaf.jsonl> --pubkeys <keys.json>
grip-sovereign-council --show <sha|path>
grip-sovereign-council --merkle
```

Sealing applies to the sovereign path. Verification exits 0 when clean, 2 when `TAMPERED`, and 1 when unreadable. A clean result proves integrity only. Attribution also needs `--idr` and `--pubkeys`. Neither check proves the answers are correct.

## Privacy limits

The existing provider transports redact prompts before third-party calls. Redaction is a safety floor, not permission to send sensitive material. Sovereign records store the original prompt and answers on disk, so sharing a record shares that content. Never include secrets, credentials, personal data, privileged material or client material. Use `/local` for sensitive content.

These commands start no background job and make no source-code edits.

## Related

- `/round-table` — advisor, panel and exogenous judge.
- `/research-council` — the deep-research workflow.
- `/llm` — model and routing controls.
- `/frontier` — harness-aware frontier routing.
- `/local` — on-device inference.
