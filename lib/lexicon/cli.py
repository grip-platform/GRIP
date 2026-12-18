"""Command-line interface for bin/grip-lexicon.

  measure    per-file and per-tier figures against their budgets
  ratchet    lower each ratchet in config/rules-scope.json to today's figure
  lint       every mechanical KERN check (exit 1 on any error)
  encode     English meanings -> defined terms, to a fixed point
  expand     defined terms -> English: the Rosetta view a human reads
  normalise  put the LEXICON at its own fixed point
  ledger     write or check the clause ledger (docs/doctrine/ledger.json)
  probe      the multi-model comprehension gate, printed as a Babel card; with
             --candidate, the behaviour detent: one text against its bank
  power      each behaviour bank's simulated false holds and power (no model calls)
  bank       write (new), grow and accept behaviour banks, on outside models only

``--root`` defaults to the checkout this tool lives in, never to the shared
tree, so a measurement always describes the files you are editing.
"""
from __future__ import annotations

import argparse
import json
import sys
import traceback
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from pathlib import Path

from . import bank as behaviour_bank
from . import kernel as kern
from . import ledger, lint, measure, power, probe, surfaces
from .lexicon import LexiconError, normalise, parse
from .tokencount import Cached, ClaudeDifferential, standard

DEFAULT_ROOT = Path(__file__).resolve().parents[2]


def _root(args: argparse.Namespace) -> Path:
    return Path(args.root).resolve()


def _counters(args: argparse.Namespace) -> list:
    counters = standard([n.strip() for n in args.tokenizers.split(",") if n.strip()])
    if args.claude:
        # Imported here, not at module top, on purpose: only --claude needs it,
        # and the cache is state, not code - it lives in the install's state dir,
        # which outlives any one worktree, keyed by content so it never goes stale.
        from claude_dir import get_claude_dir  # on sys.path via lib/lexicon/surfaces
        cache = get_claude_dir() / "state" / "lexicon" / "token-cache.json"
        counters.append(Cached(ClaudeDifferential(model=args.claude), cache))
    return counters


def cmd_measure(args: argparse.Namespace) -> int:
    report = measure.measure(_root(args), _counters(args))
    if args.json:
        print(json.dumps(asdict(report), indent=2))
    elif args.markdown:
        print(measure.render_markdown(report), end="")
    else:
        print(measure.render(report))
    if args.annotate:
        for line in measure.annotations(report):
            print(line)
    return 1 if args.check and report.ceilings_breached else 0


def cmd_ratchet(args: argparse.Namespace) -> int:
    rows = measure.lower_ratchet(_root(args))
    if not rows:
        print(f"no ratchet is declared in {measure.SCOPE_REL}")
    for row in rows:
        print(measure.ratchet_line(row))
    return 0


def cmd_lint(args: argparse.Namespace) -> int:
    findings = lint.lint(_root(args), strict=args.strict)
    if args.json:
        print(json.dumps([f.as_dict() for f in findings], indent=2))
    else:
        for f in findings:
            print(f"{f.level:<5} {f.check:<22} {f.where}: {f.message}")
        errors = sum(1 for f in findings if f.level == "error")
        print(f"{errors} error(s), {len(findings) - errors} warning(s)")
    return 1 if any(f.level == "error" for f in findings) else 0


def _lexicon_codec(root: Path):
    surface = surfaces.lexicon(root)
    if surface is None:
        raise SystemExit(f"no LEXICON at {root / surfaces.LEXICON_REL}")
    return parse(surface.text).codec()


def _read_input(path: str | None) -> str:
    return Path(path).read_text(encoding="utf-8") if path else sys.stdin.read()


def cmd_encode(args: argparse.Namespace) -> int:
    sys.stdout.write(_lexicon_codec(_root(args)).encode(_read_input(args.file)))
    return 0


def cmd_expand(args: argparse.Namespace) -> int:
    sys.stdout.write(_lexicon_codec(_root(args)).expand(_read_input(args.file)))
    return 0


def cmd_normalise(args: argparse.Namespace) -> int:
    path = _root(args) / surfaces.LEXICON_REL
    text = path.read_text(encoding="utf-8")
    fixed = normalise(text)
    if not args.write:
        sys.stdout.write(fixed)
        return 0
    # Exact bytes, compared with the bytes on disk, because the lint reads the file
    # byte for byte. A text-mode write gives CRLF line endings on Windows, which is
    # not the normal form. And a file that arrived with CRLF endings must be written
    # again although its text, read with newline translation, equals the normal form.
    data = fixed.encode("utf-8")
    if data != path.read_bytes():
        path.write_bytes(data)
    return 0


def cmd_ledger(args: argparse.Namespace) -> int:
    root = _root(args)
    rows = lint.ledger_rows(root)
    if args.write:
        print(f"wrote {ledger.write(root, rows)} ({len(rows)} kernel(s))")
        return 0
    stored = ledger.load(root)
    gaps = [g for rule, current in rows.items() for g in ledger.warden(rule, current, stored)]
    for gap in gaps:
        print(f"{gap.kind}: {gap.detail}")
    return 1 if gaps else 0


def _checked_bank(doc: dict, bank: str) -> probe.ItemSet:
    """The bank for --by-question, refused unless it is the one the results used.

    Answers are keyed by question id, so a different bank, or a later edit of
    the same one, would pin answers to the wrong questions without an error.
    """
    item_set = probe.load_items(Path(bank))
    saved = doc.get("bank_sha256")
    if saved and saved != item_set.bank_sha256:
        raise SystemExit(f"{bank} is not the bank these results were run against "
                         f"(results name {saved[:16]}..., this file is "
                         f"{item_set.bank_sha256[:16]}...)")
    if not saved:
        print("(these results predate bank digests, so the bank could not be checked)")
    return item_set


BEHAVIOUR_BANKS = Path("eval") / "kern" / "behaviour"

# The detent's exit codes. INCONCLUSIVE does not hold a merge: it is printed as a
# warning. NOT MEASURED does, because absence of a measurement is never a pass;
# a re-run clears it (rules/gate-resolution-escape-hatch.md, Invariant 1).
CANDIDATE_EXIT = {probe.PASS: 0, probe.INCONCLUSIVE: 0, probe.FAIL: 1, probe.NOT_MEASURED: 3}
CONTROL_GAP = 20.0  # points the control must fall below the original; the default --control-gap


def _card_from_file(path: Path, bank: str | None) -> int:
    doc = json.loads(path.read_text(encoding="utf-8"))
    item_set = _checked_bank(doc, bank) if bank else None
    runs = [probe.Run(**r) for r in doc["runs"]]
    verdicts = [probe.Verdict(**v) for v in doc["verdicts"]]
    candidate = doc.get("candidate")
    label = "candidate" if candidate else "kernel"
    print(probe.babel_card(doc["rule"], runs, verdicts,
                           (doc["gate"]["passed"], doc["gate"]["reason"]), label))
    if doc.get("pooled"):
        saved = doc["pooled"]
        print(probe.pooled_line((saved["difference"], saved["low"], saved["high"]),
                                saved["margin"], label))
    if item_set:
        print(probe.question_view(item_set.items, runs, label,
                                  probe.PAIR if candidate else probe.ALL_THREE))
    if candidate:
        print(probe.verdict_line(candidate["status"], candidate["reason"]))
        return CANDIDATE_EXIT[candidate["status"]]
    return 0 if doc["gate"]["passed"] or not probe.judged_a_kernel(runs) else 1


def _bank_path(root: Path, args: argparse.Namespace) -> Path:
    """The bank a probe reads: ``--items`` names a file, a slug names a behaviour bank."""
    if bool(args.slug) == bool(args.items):
        raise SystemExit("name the bank once: a slug (eval/kern/behaviour/<slug>.json) or --items")
    if args.items:
        return Path(args.items)
    path = root / BEHAVIOUR_BANKS / f"{args.slug}.json"
    if not path.is_file():
        known = sorted(p.stem for p in (root / BEHAVIOUR_BANKS).glob("*.json"))
        raise SystemExit(f"no behaviour bank {args.slug!r} under {root / BEHAVIOUR_BANKS}; "
                         f"banks: {', '.join(known) or 'none'}")
    return path


def _seat_specs(args: argparse.Namespace) -> list[str]:
    """The seats asked: --seats, else the module's own list for this kind of run."""
    if args.seats:
        return [s.strip() for s in args.seats.split(",") if s.strip()]
    return list(probe.FREE_SEATS if args.candidate else probe.DEFAULT_SEATS)


def _run_seats(specs: list[str], systems: dict[str, str], item_set: probe.ItemSet,
               args: argparse.Namespace, **gate_floor) -> tuple[list, list, tuple[bool, str]]:
    seats = [probe.seat(s) for s in specs]
    with ThreadPoolExecutor(max_workers=len(seats)) as pool:
        per_seat = list(pool.map(lambda s: probe.run_seat(s, systems, item_set.items), seats))
    verdicts = [probe.judge_seat(rs, args.margin, args.control_gap) for rs in per_seat]
    return [r for rs in per_seat for r in rs], verdicts, probe.gate(verdicts, **gate_floor)


def _judge_candidate(item_set: probe.ItemSet, runs: list, margin: float, floor: dict) -> dict:
    pooled = probe.pooled_difference(item_set.items, runs, need=probe.PAIR)
    seats, vendors = probe.measured_seats(runs)
    lost = probe.lost_safety_items(item_set.items, runs)
    status, reason = probe.candidate_verdict(pooled, seats, vendors, lost, margin, **floor)
    return {"pooled": pooled, "status": status, "reason": reason, "lost_safety": lost,
            "seats": seats, "vendors": vendors}


def _probe_candidate(args: argparse.Namespace, root: Path, item_set: probe.ItemSet) -> int:
    """One candidate text against its bank: the behaviour detent's verdict."""
    specs = _seat_specs(args)
    try:
        probe.refuse_paid_seats(specs)
    except ValueError as exc:
        raise SystemExit(f"grip-lexicon probe: {exc}") from exc
    try:
        text, origin = probe.candidate_text(args.candidate, item_set, root)
        original = probe.original_text(item_set, root)
    except probe.ProbeError as exc:
        print(probe.verdict_line(probe.NOT_MEASURED, f"the texts could not be read: {exc}"))
        return CANDIDATE_EXIT[probe.NOT_MEASURED]
    systems = probe.conditions(original, text, None)
    floor = {"min_seats": probe.CANDIDATE_MIN_SEATS if args.min_seats is None else args.min_seats,
             "min_vendors": probe.CANDIDATE_MIN_VENDORS if args.min_vendors is None else args.min_vendors}
    runs, verdicts, outcome = _run_seats(specs, systems, item_set, args, **floor)
    judged = _judge_candidate(item_set, runs, args.margin, floor)
    confirmed = False
    if judged["status"] == probe.FAIL and not args.no_confirm:
        # A FAIL stands only if a second, independent run pooled with the first
        # still fails: run-to-run noise does not repeat, a loss in the text does.
        runs2, verdicts2, _ = _run_seats(specs, systems, item_set, args, **floor)
        more_runs, more_verdicts = probe.second_run(runs2, verdicts2)
        runs, verdicts = runs + more_runs, verdicts + more_verdicts
        outcome = probe.gate(verdicts, **floor)
        judged = _judge_candidate(item_set, runs, args.margin, floor)
        confirmed = probe.confirmation_measured(more_runs, **floor)
        if not confirmed:
            seats2, vendors2 = probe.measured_seats(more_runs)
            judged.update(status=probe.NOT_MEASURED, reason=(
                f"the first run failed, but the confirming run measured only {seats2} model(s) "
                f"from {vendors2} vendor(s); a re-run decides"))
    pooled = judged.pop("pooled")
    candidate = {"spec": origin, **judged, "confirmed": confirmed, "loosened": _loosened(args)}
    doc = probe.to_json(item_set, runs, verdicts, outcome, probe.sha256_text(text),
                        pooled, args.margin, candidate)
    status, reason = candidate["status"], candidate["reason"]
    if args.out:
        Path(args.out).write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")
    print(probe.babel_card(item_set.rule, runs, verdicts, outcome, "candidate"))
    print(probe.pooled_line(pooled, args.margin, "candidate"))
    print(probe.question_view(item_set.items, runs, "candidate", probe.PAIR))
    print(probe.verdict_line(status, reason))
    if candidate["loosened"]:
        print("  NOTE: this run loosened the detent's limits: " + "; ".join(candidate["loosened"]))
    return CANDIDATE_EXIT[status]


def _kernel_condition(root: Path, kernel_rel: str | None) -> tuple[str | None, str | None]:
    if not kernel_rel:
        return None, None
    lex = surfaces.lexicon(root)
    if lex is None or lex.encrypted:
        raise SystemExit(f"the kernel condition needs a readable {surfaces.LEXICON_REL}")
    return (root / kernel_rel).read_text(encoding="utf-8"), lex.text


# Options a re-render (--card) cannot use, and options only a candidate run reads,
# named by their argparse dest; an option counts as given when it is not None/False.
CARD_REFUSES = ("slug", "items", "kernel", "candidate", "seats", "margin", "control_gap",
                "min_seats", "min_vendors", "no_confirm", "out")
CANDIDATE_ONLY = ("min_seats", "min_vendors", "no_confirm")


def _given(args: argparse.Namespace, dests: tuple[str, ...]) -> list[str]:
    """The options a user typed. ``is``, never ``in (None, False)``: ``0 == False``,
    so a typed ``--margin 0`` would read as not given."""
    return ["--" + d.replace("_", "-") for d in dests
            if getattr(args, d) is not None and getattr(args, d) is not False]


def _refuse_mixed_options(args: argparse.Namespace) -> None:
    """Every option reaches its actor or is refused loudly, never dropped
    (rules/declared-input-must-reach-the-actor.md)."""
    if args.card and _given(args, CARD_REFUSES):
        raise SystemExit(f"--card re-renders saved results; it takes no {', '.join(_given(args, CARD_REFUSES))}")
    if args.by_question and not args.card:
        raise SystemExit("--by-question goes with --card; a gate run with --kernel prints it anyway")
    if args.candidate and args.kernel:
        raise SystemExit("--candidate and --kernel are two kinds of run; give one")
    if not args.candidate and _given(args, CANDIDATE_ONLY):
        raise SystemExit(f"{', '.join(_given(args, CANDIDATE_ONLY))} go with --candidate")


def cmd_probe(args: argparse.Namespace) -> int:
    """Without --kernel or --candidate this validates the items (original vs control) only."""
    _refuse_mixed_options(args)
    if args.card:
        return _card_from_file(Path(args.card), args.by_question)
    # Resolved here, after the --card check, so a re-render can tell a margin
    # someone typed (refused there) from the default.
    args.margin = probe.POOL_MARGIN if args.margin is None else args.margin
    args.control_gap = CONTROL_GAP if args.control_gap is None else args.control_gap
    root = _root(args)
    item_set = probe.load_items(_bank_path(root, args))
    if args.candidate:
        return _probe_candidate(args, root, item_set)
    kernel, lexicon_text = _kernel_condition(root, args.kernel)
    systems = probe.conditions(probe.original_text(item_set, root), kernel, lexicon_text)
    runs, verdicts, outcome = _run_seats(_seat_specs(args), systems, item_set, args)
    pooled = probe.pooled_difference(item_set.items, runs) if kernel else None
    doc = probe.to_json(item_set, runs, verdicts, outcome,
                        probe.sha256_text(kernel) if kernel else None, pooled, args.margin)
    if args.out:
        Path(args.out).write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")
    print(probe.babel_card(item_set.rule, runs, verdicts, outcome))
    if kernel:
        print(probe.pooled_line(pooled, args.margin))
        print(probe.question_view(item_set.items, runs))
    return 0 if outcome[0] or not kernel else 1


def cmd_power(args: argparse.Namespace) -> int:
    """Each behaviour bank's simulated false holds and power (no model calls)."""
    root = _root(args)
    folder = root / BEHAVIOUR_BANKS
    banks = [folder / f"{slug}.json" for slug in args.slugs] or sorted(folder.glob("*.json"))
    missing = [b.stem for b in banks if not b.is_file()]
    if missing:
        raise SystemExit(f"no behaviour bank {', '.join(missing)} under {folder}")
    model = power.Model(args.p_easy, args.p_border, args.border)
    print(f"POWER — {args.seats} seats, {args.draws} simulated probes per figure, every FAIL "
          f"confirmed by a second run. Noise model (an assumption; measured null runs replace it): "
          f"{model.border:.0%} of answers borderline, right {model.p_border:.0%} of the time; "
          f"the rest right {model.p_easy:.0%}.")
    for bank in banks:
        print(power.report_line(bank.stem, probe.load_items(bank).items, args.seats,
                                args.draws, model))
    return 0


def _add_power(sub) -> None:
    pw = sub.add_parser("power", help="each behaviour bank's simulated false holds and power")
    pw.add_argument("slugs", nargs="*", help="banks by name (default: every behaviour bank)")
    pw.add_argument("--seats", type=int, default=len(probe.CI_SEATS),
                    help=f"seats per probe (default {len(probe.CI_SEATS)}: CI's {','.join(probe.CI_SEATS)})")
    pw.add_argument("--draws", type=int, default=200, help="simulated probes per figure (default 200)")
    pw.add_argument("--p-easy", type=float, default=power.P_EASY,
                    help=f"chance an easy answer is right (default {power.P_EASY})")
    pw.add_argument("--p-border", type=float, default=power.P_BORDER,
                    help=f"chance a borderline answer is right (default {power.P_BORDER})")
    pw.add_argument("--border", type=float, default=power.BORDER_SHARE,
                    help=f"share of answers that are borderline (default {power.BORDER_SHARE})")
    pw.set_defaults(fn=cmd_power)


def _seat_list(text: str) -> tuple[str, ...]:
    return tuple(s.strip() for s in text.split(",") if s.strip())


def _bank_new(args: argparse.Namespace, root: Path, folder: Path) -> int:
    spec = behaviour_bank.NewBank(
        args.source_path, args.source, args.slug or Path(args.source_path).stem, args.author,
        args.paraphraser, _seat_list(args.validators), args.target, args.max_rounds)
    return behaviour_bank.bank_exit(behaviour_bank.new_bank(root, folder, spec))


def _bank_verb(args: argparse.Namespace, root: Path, folder: Path) -> int:
    if args.bank_command == "new":
        return _bank_new(args, root, folder)
    if args.bank_command == "grow":
        return behaviour_bank.bank_exit(behaviour_bank.grow_bank(
            root, folder, args.slug, args.author, _seat_list(args.validators)))
    return behaviour_bank.acceptance_exit(behaviour_bank.accept_bank(
        root, folder, args.slug, _seat_list(args.seats), args.paraphraser, args.ablate))


def cmd_bank(args: argparse.Namespace) -> int:
    """new, grow or accept one behaviour bank, on the probe's exit contract: 2 for a
    refusal, which names its remedy; 3 when nothing could be measured, a model call
    failed or the command crashed; 1 only for a measured failure or shortfall."""
    root = _root(args)
    folder = Path(args.bank_dir).resolve() if args.bank_dir else root / BEHAVIOUR_BANKS
    try:
        return _bank_verb(args, root, folder)
    except behaviour_bank.BankError as exc:
        print(f"grip-lexicon bank: {exc}", file=sys.stderr)
        return 2
    except (behaviour_bank.NotMeasured, probe.ProbeError) as exc:
        print(f"grip-lexicon bank: NOT MEASURED: {exc}", file=sys.stderr)
        return CANDIDATE_EXIT[probe.NOT_MEASURED]
    except Exception:  # noqa: BLE001 -- a crash measured nothing, so it is never exit 1
        traceback.print_exc()
        print("grip-lexicon bank: the command could not finish, so this is NOT MEASURED",
              file=sys.stderr)
        return CANDIDATE_EXIT[probe.NOT_MEASURED]


def _add_bank(sub) -> None:
    bk = sub.add_parser("bank", help="write (new), grow and accept behaviour banks")
    verbs = bk.add_subparsers(dest="bank_command", required=True)
    seats = ",".join(probe.CI_SEATS)
    new = verbs.add_parser("new", help="author rounds until --target questions are kept")
    new.add_argument("source_path", help="the rule's path in the repository, e.g. rules/<rule>.md")
    new.add_argument("--source", required=True, metavar="COMMIT", help="the commit to read the rule from")
    new.add_argument("--slug", help="the bank's name (default: the rule file's name without .md)")
    new.add_argument("--author", default=behaviour_bank.DEFAULT_AUTHOR,
                     help=f"the seat that writes the questions (default {behaviour_bank.DEFAULT_AUTHOR})")
    new.add_argument("--paraphraser", default=behaviour_bank.DEFAULT_PARAPHRASER,
                     help="pre-registered for accept's paraphrase control; another vendor than the "
                          f"author (default {behaviour_bank.DEFAULT_PARAPHRASER})")
    new.add_argument("--validators", default=seats, help=f"seats that validate (default {seats})")
    new.add_argument("--target", type=_at_least_one, default=behaviour_bank.DEFAULT_TARGET,
                     help=f"questions to keep (default {behaviour_bank.DEFAULT_TARGET})")
    new.add_argument("--max-rounds", type=_at_least_one, default=behaviour_bank.DEFAULT_MAX_ROUNDS,
                     help=f"author rounds at most (default {behaviour_bank.DEFAULT_MAX_ROUNDS})")
    grow = verbs.add_parser("grow", help="one more author round, appended")
    grow.add_argument("slug", help="a behaviour bank by name")
    grow.add_argument("--author", default=None, help="the seat that writes (default: the bank's own author)")
    grow.add_argument("--validators", default=seats, help=f"seats that validate (default {seats})")
    acc = verbs.add_parser("accept", help="the acceptance battery, written into _acceptance")
    acc.add_argument("slug", help="a behaviour bank by name")
    acc.add_argument("--ablate", action="store_true",
                     help="also remove each ## section in turn and name those whose removal moves no item")
    acc.add_argument("--seats", default=seats, help=f"seats that answer (default {seats})")
    acc.add_argument("--paraphraser", default=None,
                     help="only for a bank that pre-registered none (default "
                          f"{behaviour_bank.DEFAULT_PARAPHRASER})")
    for verb in (new, grow, acc):
        verb.add_argument("--bank-dir", help="where banks live (default: <root>/eval/kern/behaviour)")
        verb.set_defaults(fn=cmd_bank)


def _add_checks(sub) -> None:
    m = sub.add_parser("measure", help="figures against budgets")
    m.add_argument("--tokenizers", default="o200k,cl100k,bytes",
                   help="comma list from: o200k, cl100k, gpt2, bytes")
    m.add_argument("--claude", metavar="MODEL", help="also count with Claude (spends model calls)")
    form = m.add_mutually_exclusive_group()
    form.add_argument("--json", action="store_true")
    form.add_argument("--markdown", action="store_true", help="the pull-request job summary")
    m.add_argument("--annotate", action="store_true",
                   help="also print a GitHub warning or notice for each ratchet not met exactly")
    m.add_argument("--check", action="store_true", help="exit 1 when a ceiling is breached")
    m.set_defaults(fn=cmd_measure)
    r = sub.add_parser("ratchet", help="lower each ratchet to today's figure (never raises one)")
    r.set_defaults(fn=cmd_ratchet)
    lt = sub.add_parser("lint", help="every mechanical check")
    lt.add_argument("--strict", action="store_true", help="term warnings become errors")
    lt.add_argument("--json", action="store_true")
    lt.set_defaults(fn=cmd_lint)


def _add_text_commands(sub) -> None:
    for name, fn, helptext in (("encode", cmd_encode, "English -> defined terms"),
                               ("expand", cmd_expand, "defined terms -> English (Rosetta)")):
        p = sub.add_parser(name, help=helptext)
        p.add_argument("file", nargs="?", help="input file (default: stdin)")
        p.set_defaults(fn=fn)
    n = sub.add_parser("normalise", help="put the LEXICON at its fixed point")
    n.add_argument("--write", action="store_true", help="rewrite the file instead of printing")
    n.set_defaults(fn=cmd_normalise)


def _add_ledger(sub) -> None:
    lg = sub.add_parser("ledger", help="the clause ledger")
    mode = lg.add_mutually_exclusive_group(required=True)
    mode.add_argument("--write", action="store_true", help="regenerate docs/doctrine/ledger.json")
    mode.add_argument("--check", action="store_true", help="exit 1 if the ledger is stale")
    lg.set_defaults(fn=cmd_ledger)


def _at_least_one(text: str) -> int:
    """A quorum of fewer than one model is no quorum: refused by argparse (exit 2)."""
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError(f"must be 1 or more, not {value}")
    return value


def _loosened(args: argparse.Namespace) -> list[str]:
    """The limits this run loosened past the detent's own, so a hand-run result
    says so; CI's `grip-lexicon detent` offers none of these options."""
    looser = []
    if args.margin > probe.POOL_MARGIN:
        looser.append(f"--margin {args.margin:g} (detent: {probe.POOL_MARGIN:g})")
    if args.min_seats is not None and args.min_seats < probe.CANDIDATE_MIN_SEATS:
        looser.append(f"--min-seats {args.min_seats} (detent: {probe.CANDIDATE_MIN_SEATS})")
    if args.min_vendors is not None and args.min_vendors < probe.CANDIDATE_MIN_VENDORS:
        looser.append(f"--min-vendors {args.min_vendors} (detent: {probe.CANDIDATE_MIN_VENDORS})")
    if args.no_confirm:
        looser.append("--no-confirm (detent: a FAIL is always confirmed)")
    return looser


def _add_probe(sub) -> None:
    pr = sub.add_parser("probe", help="multi-model comprehension gate (Babel card), "
                                      "or the behaviour detent with --candidate")
    pr.add_argument("slug", nargs="?",
                    help="a behaviour bank by name: eval/kern/behaviour/<slug>.json")
    src = pr.add_mutually_exclusive_group()
    src.add_argument("--items", help="pre-registered item file, e.g. eval/kern/<rule>.json")
    src.add_argument("--card", help="re-render the Babel card from a saved --out file")
    pr.add_argument("--by-question", metavar="BANK",
                    help="with --card: also list the questions the kernel lost, seat by seat")
    pr.add_argument("--kernel", help="kernel file (relative to --root); omit to validate items")
    pr.add_argument("--candidate", metavar="PATH|REF",
                    help="probe a candidate text against the bank's source: a file, <ref>:<path>, "
                         "or a git ref (the bank's own source path at that ref); free seats only, "
                         "and the verdict comes from the pooled figure")
    pr.add_argument("--seats", default=None,
                    help="council seat names and claude:<model> seats, comma-separated "
                         f"(default: {','.join(probe.DEFAULT_SEATS)}; with --candidate "
                         f"{','.join(probe.FREE_SEATS)})")
    pr.add_argument("--margin", type=float, default=None,
                    help="points the kernel or candidate may fall below the original "
                         f"(default {probe.POOL_MARGIN:g})")
    pr.add_argument("--control-gap", type=float, default=None,
                    help=f"points the control must fall below the original (default {CONTROL_GAP:g})")
    pr.add_argument("--min-seats", type=_at_least_one, default=None,
                    help="with --candidate: complete seats a verdict needs "
                         f"(default {probe.CANDIDATE_MIN_SEATS})")
    pr.add_argument("--min-vendors", type=_at_least_one, default=None,
                    help="with --candidate: vendors among them "
                         f"(default {probe.CANDIDATE_MIN_VENDORS})")
    pr.add_argument("--no-confirm", action="store_true",
                    help="with --candidate: let a first-run FAIL stand without the confirming "
                         "second run (the detent in CI always confirms)")
    pr.add_argument("--out", help="write the full results as JSON")
    pr.set_defaults(fn=cmd_probe)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="grip-lexicon", description=__doc__.split("\n\n")[0])
    parser.add_argument("--root", default=str(DEFAULT_ROOT),
                        help="checkout to read (default: the one this tool lives in)")
    sub = parser.add_subparsers(dest="command", required=True)
    for add in (_add_checks, _add_text_commands, _add_ledger, _add_probe, _add_power, _add_bank):
        add(sub)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.fn(args)
    except (LexiconError, kern.KernelError, probe.ProbeError) as exc:
        print(f"grip-lexicon: {exc}", file=sys.stderr)
        return 2
    except SystemExit as exc:
        # A refusal carrying a message would otherwise exit 1, the status a
        # measured FAIL owns, so CI would read a mistyped flag or a missing bank
        # as a behaviour loss (AGORA on GRIP#10588). It is a usage error: 2.
        if isinstance(exc.code, str):
            print(f"grip-lexicon: {exc.code}", file=sys.stderr)
            return 2
        raise
    except Exception:  # noqa: BLE001 -- a crash of the probe is reported, never exit 1
        if args.fn is not cmd_probe:
            raise
        # Status 1 means a measured FAIL; a probe that crashed measured nothing.
        traceback.print_exc()
        print("grip-lexicon: the probe could not finish, so this is NOT MEASURED, never a FAIL",
              file=sys.stderr)
        return CANDIDATE_EXIT[probe.NOT_MEASURED]
