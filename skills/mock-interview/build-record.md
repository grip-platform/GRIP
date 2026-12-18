# /mock-interview v0.1 build record

The exact rules each /connect build step implemented, written on 4 December 2026 from the operator's picks (ideation runs 627674dd2587 and d1e8b7e69a1c), the Roundtable sealed as c31b62accda9ae3e and the /ultrathink trio. `lib/mock_interview.py` and the playbook are the authority; this record is not updated after v0.1. Every name and example here is an obvious fake.

Note added after the build: the steps were planned by grok-4.20 (non-reasoning), not by the planner each section names, because Fable 5.2's planner calls timed out on the CCH signer. The review of GRIP#10369 then changed four rules here: a blank answer fails, a sigil needs at least three questions, the scorecard recomputes every check from the session deck, and generated questions take the brief's answers as their expected text. The `press` command came after step 7a.

## Step 2: Deck builder

Extend lib/mock_interview.py (it already holds Brief and parse_brief) with a deterministic question-deck builder, and add tests to tests/test_mock_interview.py. Standard library only. Run the tests with python -m pytest.

Interface:

    PERSONAS: dict[str, str]
    MODES = ("rehearse", "swap", "both")
    KIND_BUDGETS: dict[str, int]
    RUBRIC: dict[str, tuple[str, ...]]
    HARD_ORG_QUESTIONS: tuple[str, ...]
    DOORS: dict[str, str]
    def build_deck(brief: Brief, *, persona: str = "sceptic", n: int = 8,
                   seed: int | None = None, mode: str = "rehearse") -> dict: ...
    def follow_up(question: dict, door: str) -> str: ...
    def fog(text: str) -> str: ...

1. PERSONAS: "sceptic": "Polite but doubtful; presses for evidence and numbers." "friendly": "Warm and curious; asks open questions and lets you finish." "rushed": "Short of time; cuts long answers short and wants the point in one sentence."

2. KIND_BUDGETS (words): opener 90, objection 80, talking_point 100, key_number 50, hard_org 90, closer 60, your_question 40, both 80, generated 90.

3. RUBRIC, what a good answer must contain: objection ("answers the objection in the first sentence", "uses the brief's response in your own words", "stays within the word budget", "says nothing on the do-not-say list"); talking_point ("states the point plainly", "gives one piece of evidence from the brief", "stays within the word budget"); key_number ("gives the number exactly as the brief has it", "names where it comes from", "says what it does not show"); hard_org ("answers directly", "gives one concrete fact about your side", "stays within the word budget"); your_question ("one question, not two", "open, not yes or no", "within the word budget"); both ("the other side's line sounds like them", "your reply answers it"); generated (same as talking_point); opener ("says what you want from the meeting in one sentence", "names one reason it helps them"); closer ("asks one of your prepared questions", "one question at a time").

4. HARD_ORG_QUESTIONS: "Why should we work with you rather than someone bigger?", "What do you get out of this?", "Who else on your side is involved, and who decides?", "What happens on your side if this goes badly?"

5. Questions per kind, in brief order. objection: the objection text itself; expected is its response. talking_point, with p the point without trailing punctuation and templates rotating by the point's index: 'You say "{p}". Why should that matter to me?', 'You say "{p}". What evidence do you have?', 'You say "{p}". What would prove you wrong?', 'You say "{p}". Say that again in two sentences.'; expected is p. Every question carries "needs_evidence": True, except the third template ("What would prove you wrong?") and the fourth ("Say that again in two sentences."), which carry False; the fourth template's budget is 60 instead of the kind's. key_number: 'What is the figure for {item}, and where does it come from?' -- never show the value in the question, because the check then looks for it. When value is empty, the item holds the figure: replace each number in it with "___" and ask 'What is the missing figure in "{item}", and where does it come from?'. expected is the value (or the original item). hard_org: each HARD_ORG_QUESTIONS entry, label "generic", expected all talking points joined with one space. Every other question has label "from-brief".

6. Modes. rehearse: interleave the pools round-robin in the order objection, talking_point, key_number, hard_org, skipping empty pools, and take the first n; then put an opener card first (kind opener, question "So, what do you want to get out of this conversation?", expected all talking points joined with one space, needs_evidence False) and, when questions_to_ask is not empty, a closer card last (kind closer, question "What do you want to ask me?", expected all questions_to_ask joined with one space, needs_evidence False). A rehearse deck therefore holds up to n + 2 cards. swap: the brief's questions_to_ask, kind your_question, expected "", needs_evidence False (the operator asks; the persona answers from the brief only). both: the objections, kind both, question 'Write their line, then your reply: {objection}'.

7. seed: when it is not None, use random.Random(seed): shuffle each pool before interleaving, then shuffle the n chosen questions. The opener stays first and the closer last. The same brief, persona, n, seed and mode always give the same deck.

8. The deck dict: {"version": 1, "rules_version": RULES_VERSION (a module constant, 1), "title", "persona": {"preset", "behaviour"}, "mode", "seed", "rubric" (only the kinds used), "facts": {"numbers": sorted list, "fractions": sorted list of "A/B" strings, "banned": every banned_phrases() result over do_not_say, in order, without repeats, "rules": the do_not_say items that hold no quoted phrase, "do_not_say": every do_not_say item, "key_numbers": the brief's key_numbers as [item, value] lists}, "questions": [{"id": "q1", ..., "kind", "question", "source" (e.g. "objections #2"), "budget", "expected", "needs_evidence", "label"}]}. Number ids q1 upward in final order.

9. DOORS: "decision": 'On "{topic}": what exactly do you want me to decide today?', "trade-off": 'On "{topic}": what would you give up to get this, and why is it worth it?', "aftermath": 'On "{topic}": say it goes wrong in six months. What happened, and what do you do?'. follow_up fills topic with the question text cut to its first 60 characters, trailing space removed. An unknown door raises ValueError.

10. fog replaces every letter and digit with "░" and keeps spaces and punctuation.

11. ValueError for an unknown persona, an unknown mode, or n below 1.

12. Also refine the existing banned_phrases: add " -> " and " \u2192 " (an arrow with a space each side) to its alternative markers, and ignore any marker that sits inside double quotes, so '"a -- b" -- say "c"' gives ("a -- b",). Also refine find_numbers so a number glued to "@" or "#" before it is skipped ("pass@3" and "#4" give no number); an underscore before a number stays allowed, as now.

Tests build briefs from invented, obviously fake text (Jane Example, Acme Labs, example.com). Cover: the opener first and the closer last, and no closer when questions_to_ask is empty; a key-number question that never shows its value, including the list-item form with "___"; "pass@3" giving no 3; needs_evidence and the 60-word budget on the third and fourth talking-point templates; the refined banned_phrases; the same seed gives the same deck and a different seed a different order; swap and both modes; facts.banned keeps the recommended phrase out; follow_up for all three doors and an unknown door; fog; the three ValueErrors.

## Step 3: Answer check

Extend lib/mock_interview.py (it already holds parse_brief, find_numbers, find_fractions and build_deck) with the mechanical answer check, and add tests to tests/test_mock_interview.py. Standard library only. Run the tests with python -m pytest.

The check is the anti-flattery floor of a typed rehearsal: it grades an answer with no model, so the grade never rests on a chat model's praise. Interface:

    STOPWORDS: frozenset[str]
    STAKE_MARKERS: tuple[str, ...]
    def content_words(text: str) -> list[str]: ...
    def check_answer(answer: str, question: dict, deck: dict) -> dict: ...
    def answer_follow_up(answer: str, check: dict, question: dict, level: int = 0) -> str: ...

1. question is one entry of deck["questions"] (keys: id, kind, question, budget, expected, needs_evidence). deck["facts"] holds "numbers" (list of canonical number strings), "fractions" (list of "A/B" strings) and "banned" (list of phrases).

2. content_words: lowercase words of four or more letters (letters and inner apostrophes or hyphens), minus STOPWORDS, in order, without repeats. STOPWORDS is this set: that this with from have what your they them then than there their about would could should which when where does into been were will just also only some more most very much many such because while these those each even over like make made want need know here said says tell really thing things being after before other again once still both every.

3. check_answer returns a dict with these keys, plus the two in rule 5:
   - "words": len(answer.split()), so "18,235,227" is one word;
   - "budget": question["budget"]; "over_budget": words > budget; over budget is a note, and only more than 1.5 times the budget is a flag;
   - "banned": each deck["facts"]["banned"] phrase found in the answer, case-insensitive, as a whole phrase with word boundaries at both ends, any run of spaces in the phrase matching any run of whitespace;
   - "numbers_not_in_brief": find_numbers(answer) values not in facts["numbers"], in order, without repeats. Ignore whole numbers up to 12 and years from 1900 to 2100. A brief number of 1000 or more also matches when rounded to 2 or 3 significant figures, so "18.2M" matches 18235227 and "18.3M" does not;
   - "fractions_not_in_brief": find_fractions(answer) pairs written "A/B" that are not in facts["fractions"];
   - "evidence": True when the answer holds a number that IS in facts["numbers"], or shares at least two content_words with question["expected"];
   - "overlap": the share of content_words(question["question"]) that appear in content_words(answer), rounded to 2 places, and 1.0 when the question has none;
   - "off_topic": overlap == 0 and not evidence and words > 20; it is a note, not a flag;
   - "coverage": planned = the first eight content_words(question["expected"]); when at least three are planned and fewer than a third appear in the answer, add the note "missing from the brief: {up to three missing words, comma-separated}";
   - "notes": plain-English advice strings that never fail the answer, in this order: "over budget: {words} words, budget {budget}" (when over but within 1.5 times), "may not answer the question" (when off_topic), then the coverage note;
   - "flags": plain-English strings that fail the answer, in this order and wording: "far over budget: {words} words, budget {budget}" (over 1.5 times); 'do-not-say: "{phrase}"' per phrase; "number not in the brief: {n}" per number; "fraction not in the brief: {f}" per fraction; "no evidence from the brief" when evidence is False; "more than one question" when kind is "your_question" and the answer holds two or more "?";
   - "passed": True when flags is empty.

4. Evidence is required only when question.get("needs_evidence", True) is True; otherwise never add the "no evidence from the brief" flag.

5. STAKE_MARKERS = ("so you", "for you", "you get", "you can", "risk", "cost", "decide", "decision", "approve", "deadline", "trade-off", "worth"). The two further keys: "stake": True when the answer holds any marker, case-insensitive, as a whole phrase; "credit": passed and (stake or kind not in ("objection", "talking_point", "hard_org")). Credit, not passed, is what the cheat card and the earned reward use, because an answer can echo brief words and a brief number, pass every check, and still say nothing the counterpart cares about. stake never adds a flag.

6. answer_follow_up returns the first that applies: a number in numbers_not_in_brief -> "You said {n}. Where is that written down?"; a fraction A/B in the answer with A below B -> "What happened in the other {B - A}?"; a brief number in the answer -> "Who measured {n}, and how?"; one of the words always, never, all, only, best, guarantee -> 'You said "{word}". Give me the exception.'; over budget -> "Say that again in one sentence."; kind objection with no evidence -> "That is a claim. What can you show me?"; otherwise by level 0, 1, 2 (2 and above): 'What do you mean by "{term}"?' with term the first content word of the answer not in the question (or "that"), "Suppose I don't believe that. What changes my mind?", "If you're wrong, what does it cost me?". It never adds a fact of its own.

Tests build a deck with build_deck from an invented, obviously fake brief (Jane Example, Acme Labs, example.com) whose do-not-say list holds a quoted phrase and an alternative ('"moat" -- say "head start"') and whose key numbers include "18 / 20". Cover: the banned phrase caught in capitals, and the recommended phrase not flagged; an answer just over budget getting a note and one over 1.5 times getting a flag; "18.2M" matching a brief 18,235,227; the number 7 and the year 2026 never flagged; a coverage note; the off-topic note only past 20 words; each answer_follow_up trigger and the three levels; a wrong number ("16 of 20") flagged as a number and a fraction; a right number passing and counting as evidence; evidence by word overlap with expected; an answer with no evidence flagged; an off-topic answer; a your_question answer with two questions; a question with needs_evidence False never flagged for evidence; "18,235,227" counting as one word; an echo-only answer that passes with credit False, and the same answer with "so you" added getting credit True; a clean answer with passed True.

## Step 4: Sessions and scorecard

Extend lib/mock_interview.py with rehearsal sessions and a scorecard, and add their tests to tests/test_mock_interview.py. Standard library only, plus GRIP's own lib/paramount_backups.py. Run the tests with python -m pytest.

Rehearsal transcripts name real people, so a session never lives inside a git repository. Interface:

    SESSIONS_DIR = "mock-interviews"
    EVENT_TYPES = ("start", "question", "answer", "check", "rating", "judge",
                   "control", "dismiss", "note", "end")
    def sessions_root(claude_dir=None) -> Path: ...
    def new_session(slug: str, *, root: Path | None = None,
                    today: datetime.date | None = None) -> Path: ...
    def log_event(session: Path, event: dict) -> dict: ...
    def read_events(session: Path) -> list[dict]: ...
    def scorecard(session: Path) -> str: ...

1. sessions_root returns paramount_backups.backups_root(claude_dir) / SESSIONS_DIR. backups_root already raises ParamountBackupError for a root inside a git repository; let it propagate unchanged.

2. new_session: root defaults to sessions_root(). The folder is root / f"{today:%Y-%m-%d}-{s}", where s is the slug lowercased, each run of characters other than a-z and 0-9 replaced by one "-", stripped of "-" at both ends, cut to 60 characters, and "session" when nothing is left. If the folder exists, append "-2", "-3" and so on. Create it (parents too) and return it.

3. log_event raises ValueError when event["type"] is missing or not in EVENT_TYPES. It copies the dict, adds "at" (UTC, ISO 8601 to the second, ending in "Z") when absent, appends it as one JSON line (ensure_ascii=False) to session / "events.jsonl", and returns the written dict.

4. read_events returns every JSON object line of events.jsonl in order, skipping blank and unparseable lines, and [] when the file is missing.

5. scorecard builds markdown from the events, writes it to session / "scorecard.md" and returns it. Event fields: start {title, persona, mode, seed, n}; question {id, question, kind, budget}; answer {id, attempt, text}; check {id, attempt, result} where result has words, budget, flags (list of str), notes (list of str), passed (bool), credit (bool) and evidence (bool); rating {id, attempt, self} with self from 1 to 5; judge {id, attempt, grade, summary}; dismiss {id, attempt, flag}; control {id, choice}. The markdown holds:
   - "# Scorecard: <title>" and one line naming persona, mode, seed and question count;
   - one "## <id>: <question>" section per question, in first-asked order, with one line per attempt: words against budget, the flags or "no flags", the notes, the self-rating and the judge's grade when one exists. Mark the first attempt "first" and the last "final", because the real meeting gives one attempt and retries show learning;
   - for two or more attempts, a "Retry progress:" line comparing first and final: words ("words 140 -> 85"), flag count, and evidence gained or lost;
   - "## Disagreements": each attempt whose self-rating is 4 or 5 while its check did not pass, or 1 or 2 while it passed, or "None.";
   - "## Dismissed findings": each dismiss event as "<id> attempt <n>: <flag>", then a count per flag kind (the text before the first ":"), or "None." The dismissal rate per check is the floor's measured precision;
   - "## Summary": questions asked, answers given, first attempts that passed, and final attempts that passed and that earned credit.

Tests write sessions only under pytest's tmp_path, never the real backup root. Cover: the slug rules and the "-2" suffix; log_event refusing an unknown type and adding "at"; read_events skipping a broken line; sessions_root refusing a backup root inside a git repository (set GRIP_PARAMOUNT_BACKUPS to a tmp_path folder holding a .git folder, and expect ParamountBackupError); and a scorecard from a hand-written event list showing first and final marks, a retry-progress line, one disagreement, one dismissed finding with its count, and the summary counts. Use invented, obviously fake text only (Jane Example, Acme Labs, example.com).

## Step 5a: End-of-rehearsal helpers

Extend lib/mock_interview.py with end-of-rehearsal helpers, register one new sigil kind in lib/sigil.py, and add tests to tests/test_mock_interview.py. Standard library only. Run the tests with python -m pytest.

The module already holds build_deck, check_answer, log_event, read_events and scorecard. Session events are dicts with "type" and "at" (UTC ISO 8601 ending in "Z"): question {id, question}, answer {id, attempt, text}, check {id, attempt, result} and rating {id, attempt, self}. Interface:

    def answer_seconds(events: list[dict]) -> dict[str, list[float]]: ...
    def vine(seconds: float) -> str: ...
    def final_attempts(events: list[dict], deck: dict) -> dict[str, dict]: ...
    def best_answer(events: list[dict], deck: dict) -> dict | None: ...
    def weakest_question(events: list[dict], deck: dict) -> str | None: ...
    def cheat_card(events: list[dict], deck: dict) -> str: ...
    def sigil_ready(events: list[dict], deck: dict) -> bool: ...

1. answer_seconds: for each answer event, the seconds since the latest earlier question event with the same id, in attempt order, keyed by id. Skip an answer whose timestamps are missing or unparseable.

2. vine(seconds): "~" repeated min(12, int(seconds // 5)) times, followed by "*" when seconds >= 60. vine(23) == "~~~~"; vine(75) == "~" * 12 + "*".

3. final_attempts: for each id with an answer, its LAST answer: {"text", "attempt", "check": check_answer(text, question, deck)}, where question is the deck["questions"] entry with that id. Recompute the check from the deck; never trust a logged check event, because a logged result is a claim, not evidence. Ids not in the deck are skipped.

4. best_answer: among final attempts whose check has credit True, the one with the highest overlap, then the fewest words, then the lowest question number; return {"id", "question", "text"} or None.

5. weakest_question: among final attempts, the id with the most flags, then the lowest overlap, then the lowest question number; None when nothing was answered.

6. cheat_card returns markdown: "# Cheat card: {deck title}"; "## Your strongest answers" listing up to three final attempts with credit True, in best_answer order, each as a numbered item 'Q: {question}' followed by an indented line with the answer in double quotes, or the line "No answer has earned credit yet." when none has; "## Key numbers" with one "- {item}: {value}" line per deck["facts"]["key_numbers"] pair (just "- {item}" when value is empty); "## Do not say" with one "- {rule}" line per deck["facts"]["do_not_say"] item.

7. sigil_ready: True only when at least one question event exists and every question id asked has a final attempt whose recomputed check has credit True.

8. In lib/sigil.py add the kind "rehearsal" with the label "rehearsal all-pass" to KINDS, and the tag "REH" to _TAG. Change nothing else there.

Tests use events and decks built from invented, obviously fake text (Jane Example, Acme Labs, example.com), with build_deck on a small fake brief. Cover: answer_seconds over two attempts; vine at 0, 23 and 75 seconds; final_attempts ignoring a logged check that says passed when the recomputed one fails; best_answer and weakest_question ordering and None; cheat_card with and without a passing answer; sigil_ready True, and False when one asked question failed or was never answered; and sigil.mint("rehearsal", "session-x", 1) succeeding with its tag.

## Step 5b: Practice tickets and the seed shelf

Extend lib/mock_interview.py with practice tickets and a seed shelf, and add tests to tests/test_mock_interview.py. Standard library only. Run the tests with python -m pytest.

The module already holds build_deck, follow_up, KIND_BUDGETS, sessions_root, read_events and final_attempts(events, deck). Interface:

    def punch_ticket(session: Path, deck: dict, *, root: Path | None = None) -> str: ...
    def shelve(events: list[dict], deck: dict, *, root: Path | None = None) -> int: ...
    def shelf_questions(*, root: Path | None = None, k: int = 2, seed: int | None = None) -> list[dict]: ...

1. root defaults to sessions_root() in all three functions.

2. punch_ticket reads read_events(session) and final_attempts(events, deck). Let asked be the distinct question ids asked, passed the number of asked ids whose final attempt passed, and retries the number of answer events beyond the first per id. The ticket is exactly five lines, each 44 characters wide (pad with spaces inside the borders):
   "+------------------------------------------+"
   "| MOCK INTERVIEW  {session folder name}" padded, cut to fit
   "| {'o' * passed}{'.' * (asked - passed)}" padded, cut to fit
   "| asked {asked}  passed {passed}  retries {retries}" padded
   "+------------------------------------------+"
   It appends the ticket and a blank line to root / "tickets.txt" (creating root) and returns the ticket text without the blank line. The same events always give the same ticket.

3. shelve appends one JSON line per question id asked in events (in first-asked order) to root / "seed-shelf.jsonl": {"title": deck title, "id", "kind", "question"}, taken from the deck. It skips a question whose text is already on the shelf, and returns how many lines it added.

4. shelf_questions reads the shelf (missing file: []). When fewer than three distinct titles are on it, it returns [] -- the shelf recombines only after a few rehearsals. Otherwise it picks k shelved questions: the first k in shelf order when seed is None, else random.Random(seed).sample of k (or all when fewer). Each pick i becomes {"id": f"s{i + 1}", "kind": "seed", "question": follow_up(pick, door), "source": "seed shelf", "budget": KIND_BUDGETS["generated"], "expected": "", "label": "recombined"}, with door rotating through "decision", "trade-off", "aftermath".

Tests use pytest tmp_path folders as root and session, and invented, obviously fake text only (Jane Example, Acme Labs, example.com), with build_deck on a small fake brief and events written with log_event. Cover: the ticket's five lines, each 44 wide, its counts and punch marks, and that a second call appends a second ticket; shelve skipping a duplicate; shelf_questions returning [] with two titles and k recombined questions with three, labelled "recombined", rotating doors, and the same seed giving the same picks.

## Step 6a: Command line, part a

Give lib/mock_interview.py a command line, add the launcher bin/grip-mock-interview, and add CLI tests to tests/test_mock_interview.py. Standard library only, plus GRIP's lib/redaction_shield.py. Run the tests with python -m pytest.

The module already holds parse_brief, build_deck, follow_up, fog, check_answer, sessions_root, new_session, log_event, read_events and scorecard. Interface:

    def judge_prompt(question: dict, answer: str, rubric: tuple[str, ...], redact=None) -> str: ...
    def merge_generated(deck: dict, generated: list[str]) -> dict: ...
    def main(argv: list[str] | None = None) -> int: ...

1. judge_prompt builds the text an outside judge grades, blind: it names no person, product or organisation of its own. It holds the question, the answer, the rubric as a numbered list, and this instruction: "Grade the answer from 1 (poor) to 5 (excellent) against the rubric. Reply with one JSON object: {\"grade\": <1-5>, \"worked\": \"...\", \"cut\": \"...\", \"stronger\": \"...\"}." It then passes the whole text through redact (a callable str -> str) and returns the result. When redact is None it uses `Shield(load_denylist(), profile="llm_egress").redact(text).text` from redaction_shield, imported inside the function.

2. merge_generated returns a new deck with each generated question appended as {"id": next free "qN", "kind": "generated", "question": text, "source": "generated", "budget": KIND_BUDGETS["generated"], "expected": "", "label": "simulated"}, skipping blank strings and exact duplicates of existing questions, and adding RUBRIC["generated"] to deck["rubric"] when absent. It never changes the input deck.

3. main parses argv with argparse subcommands, dispatched through a dict (no if-chain), and returns an exit code:
   - `deck BRIEF [--persona P] [--n N] [--seed S] [--mode M]` prints the deck as JSON (indent 2, ensure_ascii False);
   - `start BRIEF --slug SLUG [the same deck options]` makes new_session(slug), adds "brief_sha256" (the SHA-256 hex digest of the brief file's bytes) to the deck so a later replay can tell which brief it was built from, writes deck.json into it, logs a start event {type, title, persona, mode, seed, n}, and prints the session folder;
   - `check DECK QID (--answer TEXT | --answer-file PATH)` prints check_answer as JSON;
   - `log SESSION EVENT_JSON` appends with log_event and prints the written event;
   - `scorecard SESSION` prints scorecard(SESSION);
   - `follow-up DECK QID DOOR` prints follow_up;
   - `fog TEXT` prints fog(TEXT);
   - `judge-prompt DECK QID (--answer TEXT | --answer-file PATH)` prints judge_prompt with the question's rubric from deck["rubric"][kind], always redacted (no flag turns redaction off);
   - `merge DECK --generated PATH` reads one question per non-blank line and prints the merged deck;
   - `where` prints sessions_root().
   An unknown QID prints "no question QID in the deck" to stderr and returns 2. A ParamountBackupError or ValueError prints its message to stderr and returns 2. The module ends with `if __name__ == "__main__": sys.exit(main())`.

4. bin/grip-mock-interview is a bash script, mode 755, written exactly like bin/grip-connect: `set -euo pipefail`, here="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)", export PYTHONPATH="$here${PYTHONPATH:+:$PYTHONPATH}", then `exec "$here/bin/grip-py" -P -m lib.mock_interview "$@"`, with a header comment naming the subcommands.

Tests call main() directly with capsys, with GRIP_PARAMOUNT_BACKUPS set to a pytest tmp_path folder, and invented, obviously fake text only (Jane Example, Acme Labs, example.com). Cover: deck printing valid JSON; start creating deck.json with brief_sha256 and a start event; check on an answer; an unknown QID returning 2; judge_prompt with a fake redact that replaces "Jane Example" with "[PERSON-1]", asserting the name is absent and the rubric present; merge_generated numbering, skipping a duplicate and labelling "simulated"; follow-up and fog; where under the tmp_path root. Also assert the bin file exists, is executable, and contains "-m lib.mock_interview".

## Step 6b: Command line, part b

Add end-of-rehearsal subcommands to the command line in lib/mock_interview.py, and add their tests to tests/test_mock_interview.py. Standard library only, plus GRIP's lib/sigil.py. Run the tests with python -m pytest.

main(argv) already dispatches argparse subcommands through a dict. The module already holds read_events, best_answer, weakest_question, cheat_card, sigil_ready, punch_ticket, shelve and shelf_questions; each SESSION folder holds deck.json and events.jsonl. 

1. A helper `_session_inputs(session: Path) -> tuple[list[dict], dict]` returns (read_events(session), the parsed session / "deck.json"). A missing deck.json raises ValueError("no deck.json in {session}"), which main already turns into exit code 2.

2. New subcommands, added to the existing dispatch dict:
   - `best SESSION` prints best_answer as JSON, or "null";
   - `weakest SESSION` prints the weakest question id, or nothing and exit code 1 when nothing was answered;
   - `cheatcard SESSION` prints cheat_card and also writes it to SESSION / "cheatcard.md";
   - `ticket SESSION` prints punch_ticket(SESSION, deck);
   - `shelve SESSION` prints the number shelve added;
   - `shelf [--k K] [--seed S]` prints shelf_questions as JSON (indent 2);
   - `sigil SESSION` mints only when earned: if sigil_ready(events, deck) is False, print "not earned: every asked question needs a final answer that passes the checks" to stderr and return 1. Otherwise call `sigil.mint_for_milestone("rehearsal", SESSION.name, verify=lambda kind, ref: sigil_ready(events, deck))` (import sigil inside the function, from the lib folder beside this module), print the returned sigil's render() (mint_for_milestone returns a (sigil, recorded) pair), and return 0.

3. The root for ticket, shelve and shelf stays the default, sessions_root(), so tests set GRIP_PARAMOUNT_BACKUPS to a pytest tmp_path folder.

Tests call main() directly with capsys and monkeypatch, with invented, obviously fake text only (Jane Example, Acme Labs, example.com). Build a session with main(["start", ...]) on a small fake brief, log question and answer events with main(["log", ...]), and cover: best and weakest; cheatcard writing cheatcard.md; ticket printing five lines; shelve then shelf (returning [] below three titles); sigil refusing with exit 1 when an answer fails; sigil succeeding when every answer passes, with lib.sigil.record monkeypatched to a stub so the real passport is never written; and a session folder with no deck.json returning 2.

## Step 7a: Playbook: SKILL.md

Create skills/mock-interview/SKILL.md, the playbook for a live typed rehearsal, and tests/test_mock_interview_skill.py. Run the tests with python -m pytest. The engine already exists: lib/mock_interview.py, run as bin/grip-mock-interview with the subcommands deck, start, check, log, scorecard, follow-up, fog, judge-prompt, merge and where.

 Write the playbook in plain British English: full sentences, at most 25 words each, no semicolons in prose, about 120 to 160 lines in all.

Frontmatter, in this order: name: mock-interview; description (one line in double quotes, third person, under 1,024 characters, containing "Use when"): "Rehearses an interview or meeting live and typed, one question at a time. A counterpart persona asks questions built from a /preparing-meetings brief, the operator answers in chat, and bin/grip-mock-interview checks every answer with no model before any feedback, so the grade never rests on praise. Use when the operator types /mock-interview, asks to rehearse, practise or run a mock interview or call, or wants to drill the questions a meeting brief predicts."; status: Active; effort: medium; version: 0.1.0; created: 2026-12-04; user_invocable: true; command: mock-interview; triggers: /mock-interview, mock interview, rehearse the call, practise the meeting; see_also: preparing-meetings, hitl, asking-users, creating-wizards, knife-fight, proving-ground.

Sections, each a "## " heading with exactly this text:
1. "## What it does" -- the loop in five plain sentences, and that rehearsals name real people, so sessions live under the backup root (`bin/grip-mock-interview where`) and never in a repository.
2. "## Step 0: set up" -- at most three questions, asked once: the brief path, the persona preset (sceptic, friendly, rushed) and the mode (rehearse, swap, both). Then `bin/grip-mock-interview start <brief> --slug <slug> --persona <p> --mode <m> --n 8 --seed <number>` and read deck.json from the printed folder.
3. "## The rubric comes first" -- show deck["rubric"] before the first question, so grading is never improvised later.
4. "## The live loop" -- for each question: log a question event; show it fogged with `fog` until the operator types ready, then plainly with its word budget; take the answer as the operator's next chat message; log an answer event; run `check`; log a check event; ask for a self-rating from 1 to 5 and log a rating event; give feedback; ask the control question.
5. "## Feedback" -- lead with the check's flags verbatim. Then three parts: what worked (passed checks only, each with its evidence), what to cut, and one stronger version labelled "Suggestion". Run `check` on the stronger version first, and show it only when it passes with no flags. Show "words used of budget" as the countdown. Name every disagreement between the self-rating and the check. Never contradict a flag, and never praise an answer the check failed. When the check passed but credit is False, say the answer echoed the brief without a stake for the counterpart.
6. "## The control" -- one AskUserQuestion with this payload, in a ```json block, exactly:
   {"questions": [{"question": "What next for this question?", "header": "Next step", "multiSelect": false, "options": [{"label": "Retry", "description": "Answer the same question again; the retry is compared with this attempt."}, {"label": "Next", "description": "Move to the next question in the deck."}, {"label": "Harder follow-up", "description": "Open a door: decision, trade-off or aftermath."}, {"label": "Stop and score", "description": "End the rehearsal and build the scorecard."}]}]}
7. "## Harder follow-ups" -- `bin/grip-mock-interview follow-up <deck> <qid> <door>` with the doors decision, trade-off and aftermath, logged as a note event.
8. "## Outside judge, on request" -- only when the operator asks: `judge-prompt` (always redacted by the engine), then `bin/grip-sovereign-council "<prompt>"`, logged as a judge event with grade and seal. Say it costs a few cents and about a minute.
9. "## Ending" -- run `scorecard`, show it, and point to reference.md for the closing touches.
10. "## Honest limits" -- the checks find quoted phrases, numbers absent from the brief, missing evidence and off-topic answers. They cannot judge tone, truth or persuasion. The persona is simulated and must never invent facts about the real counterpart: it uses only the brief.
11. "## Falsification" -- wrong if, over five real meetings, fewer than 3 of 8 rehearsed questions come up in substance, or the operator's self-ratings agree with the checks less than half the time.
12. "## Provenance" -- built 2026-12-04 through /connect: planned by Fable 5.2, coded by GPT-6 Astra, reviewed by a third vendor, for V>>.

The test file reads the SKILL.md and asserts: lib.skill_lint.check_text(path, text) returns no violations; the frontmatter name is "mock-interview" and the description contains "Use when"; each of the twelve "## " headings is present; the first ```json block parses, and lib.hitl_quality_gates.collect_violations(payload["questions"]) is empty; every subcommand the playbook names after "bin/grip-mock-interview " is one of deck, start, check, log, scorecard, follow-up, fog, judge-prompt, merge, where; and the file has at most 500 lines.

## Step 7b: Reference: reference.md

Create skills/mock-interview/reference.md, the detail behind the /mock-interview playbook, and add tests to tests/test_mock_interview_skill.py. Run the tests with python -m pytest. skills/mock-interview/SKILL.md already exists, and its "## Ending" section points to reference.md.

 Write plain British English: full sentences of at most 25 words, no semicolons in prose, about 100 to 140 lines. Each part below is a "## " heading with exactly this text, followed by short prose saying what the session model does and which bin/grip-mock-interview subcommand backs it, if any:

1. "## Persona presets" -- sceptic, friendly and rushed come from deck["persona"]. The persona stays in character and adapts its next question to the last answer, using only facts in the brief. Every factual claim it makes must appear in the brief or carry the tag [simulated], and it never invents facts about the real counterpart.
2. "## Stage directions and backchannel" -- the persona may add one short stage direction in italics, such as a glance at the clock, and a backchannel aside about the answer, never about the person. Both stay off in quiet mode.
3. "## Feedback styles" -- after the check, show two or three ways the counterpart might react. Silent-movie style shows the same feedback as title cards between two rules of dashes. Neither replaces the check's flags, which always come first.
4. "## Modes" -- rehearse answers the deck. swap: the operator asks the brief's questions-to-ask and the persona answers from the brief only, labelled simulated. both: the operator types the other side's line and then the reply.
5. "## Generated questions" -- on request, outside models get a redacted brief and propose questions, which `merge` adds with the label simulated. Never send an unredacted brief.
6. "## Breaks" -- typing tea parks the rehearsal on a quiet pause screen. A hidden text-adventure break offers three short rooms, then returns to the same question. Log a note event for each break.
7. "## Quiet mode" -- a typed rehearsal makes no sound, so quiet mode turns off every decorative layer: stage directions, asides, title cards and fog. The checks never turn off.
8. "## Closing touches" -- in this order: last word (`weakest`, then that question once more); the scorecard card (`scorecard`, one row per question with words against budget, flags, self-rating and a time-to-answer vine); highlight reel (`best`, the best answer quoted word for word); cheat card (`cheatcard`, to read just before the call); practice ticket (`ticket`); earned sigil (`sigil`, which refuses unless every asked question's final answer has credit); seed shelf (`shelve`, and after three rehearsals `shelf` recombines old questions through the follow-up doors).
9. "## The prediction" -- before the real meeting, register through lib.hypothesis_engine.register, with CLAUDE_DIR unset so it lands on the live ledger: claim "at least 3 of the N rehearsed questions come up in substance in the real meeting", metric "rehearsed questions that came up", prediction ">= 3", deadline the day after the meeting. Freeze exactly eight deck question ids as the prediction set and show them first. Afterwards the operator marks each one hit, miss or operator-introduced. A hit means the same demand came up, even in other words. Duplicates count once, and operator-introduced topics never count. Report the result as prediction coverage, self-reported, never as interview performance. The operator's own account outranks any record.
10. "## Privacy" -- sessions, tickets and the shelf live under the backup root, never in a repository. Outside prompts pass the redaction shield. Nothing from a rehearsal is committed.

Add tests to tests/test_mock_interview_skill.py asserting: reference.md exists; each of the ten "## " headings is present; every word that follows "bin/grip-mock-interview " is one of deck, start, check, log, scorecard, follow-up, fog, judge-prompt, merge, where, best, weakest, cheatcard, ticket, shelve, shelf, sigil; the prediction section contains ">= 3"; and SKILL.md contains the text "reference.md".
