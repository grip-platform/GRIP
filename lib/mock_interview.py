"""Parse markdown interview briefs and their language constraints."""

from dataclasses import dataclass
from decimal import Decimal
from collections import Counter
import datetime
import json
from pathlib import Path
from lib import paramount_backups
import re
import random
import string
import argparse
import copy
import hashlib
import sys


SESSIONS_DIR = 'mock-interviews'
EVENT_TYPES = ('start', 'question', 'answer', 'check', 'rating', 'judge',
               'control', 'dismiss', 'note', 'end')


def sessions_root(claude_dir=None) -> Path:
    """Resolve the protected, external rehearsal storage root."""
    return paramount_backups.backups_root(claude_dir) / SESSIONS_DIR


def new_session(slug: str, *, root: Path | None = None,
                today: datetime.date | None = None) -> Path:
    """Create a dated session without overwriting an earlier rehearsal."""
    root = sessions_root() if root is None else Path(root)
    today = datetime.date.today() if today is None else today
    slug = re.sub(r'[^a-z0-9]+', '-', slug.lower()).strip('-')[:60] or 'session'
    name = f'{today:%Y-%m-%d}-{slug}'
    root.mkdir(parents=True, exist_ok=True)
    suffix = 1
    while True:
        session = root / (name if suffix == 1 else f'{name}-{suffix}')
        try:
            session.mkdir()
        except FileExistsError:
            suffix += 1
        else:
            return session


#: The fields each event type must carry, so a hand-written event fails here with
#: its missing names instead of crashing a later reader with a KeyError.
REQUIRED_FIELDS = {
    'question': ('id', 'question'), 'answer': ('id', 'attempt', 'text'),
    'check': ('id', 'attempt', 'result'), 'rating': ('id', 'attempt', 'self'),
    'judge': ('id', 'attempt', 'grade'), 'dismiss': ('id', 'attempt', 'flag'),
    'control': ('id', 'choice'),
}


def log_event(session: Path, event: dict) -> dict:
    """Append a timestamped event, leaving the caller's dictionary untouched."""
    if event.get('type') not in EVENT_TYPES:
        raise ValueError('unknown or missing event type')
    missing = [key for key in REQUIRED_FIELDS.get(event['type'], ()) if key not in event]
    if missing:
        raise ValueError(f"the {event['type']} event needs: {', '.join(missing)}")
    written = dict(event)
    written.setdefault('at', datetime.datetime.now(datetime.timezone.utc)
                       .isoformat(timespec='seconds').replace('+00:00', 'Z'))
    with (session / 'events.jsonl').open('a', encoding='utf-8') as stream:
        stream.write(json.dumps(written, ensure_ascii=False) + '\n')
    return written


def read_events(session: Path) -> list[dict]:
    """Read object records, tolerating blank or damaged journal lines."""
    try:
        stream = (session / 'events.jsonl').open(encoding='utf-8')
    except FileNotFoundError:
        return []
    events = []
    with stream:
        for line in stream:
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(event, dict):
                events.append(event)
    return events


def _utc(stamp) -> datetime.datetime:
    """Parse an ISO 8601 stamp, accepting the "Z" suffix before Python 3.11 too."""
    return datetime.datetime.fromisoformat(str(stamp).replace('Z', '+00:00'))


def _answer_durations(events: list[dict]) -> dict:
    """Seconds from each answer's latest earlier question event, keyed by (id, attempt)."""
    asked, durations = {}, {}
    for event in events:
        if event.get('type') == 'question':
            asked[event.get('id')] = event.get('at')
        elif event.get('type') == 'answer':
            try:
                seconds = (_utc(event.get('at')) - _utc(asked.get(event.get('id')))).total_seconds()
            except (TypeError, ValueError):
                continue
            durations[event.get('id'), event.get('attempt')] = seconds
    return durations


def answer_seconds(events: list[dict]) -> dict[str, list[float]]:
    """Measure each answer from its latest preceding question event."""
    by_question = {}
    for (qid, attempt), seconds in _answer_durations(events).items():
        by_question.setdefault(qid, []).append((attempt, seconds))
    return {qid: [seconds for _, seconds in sorted(pairs, key=lambda pair: pair[0])]
            for qid, pairs in by_question.items()}


def vine(seconds: float) -> str:
    """Draw five-second segments and mark answers reaching a minute."""
    return '~' * min(12, int(seconds // 5)) + ('*' if seconds >= 60 else '')


def final_attempts(events: list[dict], deck: dict) -> dict[str, dict]:
    """Recheck the last recorded answer to each known question."""
    questions = {q['id']: q for q in deck['questions']}
    latest = {e['id']: e for e in events
              if e.get('type') == 'answer' and e['id'] in questions}
    return {qid: {'text': e['text'], 'attempt': e['attempt'],
                  'check': check_answer(e['text'], questions[qid], deck)}
            for qid, e in latest.items()}


def punch_ticket(session: Path, deck: dict, *, root: Path | None = None) -> str:
    """Append a fixed-width ticket based on recomputed final attempts."""
    root = sessions_root() if root is None else root
    events = read_events(session)
    final = final_attempts(events, deck)
    asked_ids = {e['id'] for e in events if e.get('type') == 'question'}
    asked = len(asked_ids)
    passed = sum(final[qid]['check']['passed'] for qid in asked_ids if qid in final)
    answers = Counter(e['id'] for e in events if e.get('type') == 'answer')
    retries = sum(count - 1 for count in answers.values())
    border = '+' + '-' * 42 + '+'
    body = [f' MOCK INTERVIEW  {session.name}',
            ' ' + 'o' * passed + '.' * (asked - passed),
            f' asked {asked}  passed {passed}  retries {retries}']
    ticket = '\n'.join([border] + ['|' + line[:42].ljust(42) + '|' for line in body]
                       + [border])
    root.mkdir(parents=True, exist_ok=True)
    with (root / 'tickets.txt').open('a', encoding='utf-8') as stream:
        stream.write(ticket + '\n\n')
    return ticket


def _read_shelf(path: Path) -> list[dict]:
    """The shelf's rows, skipping blank, damaged or incomplete lines, as read_events does."""
    try:
        stream = path.open(encoding='utf-8')
    except FileNotFoundError:
        return []
    rows = []
    with stream:
        for line in stream:
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(row, dict) and isinstance(row.get('question'), str) and 'title' in row:
                rows.append(row)
    return rows


def shelve(events: list[dict], deck: dict, *, root: Path | None = None) -> int:
    """Save distinct question texts in first-asked order."""
    root = sessions_root() if root is None else root
    root.mkdir(parents=True, exist_ok=True)
    path = root / 'seed-shelf.jsonl'
    seen = {row['question'] for row in _read_shelf(path)}
    questions = {q['id']: q for q in deck['questions']}
    asked = dict.fromkeys(e['id'] for e in events if e.get('type') == 'question')
    added = 0
    with path.open('a', encoding='utf-8') as stream:
        for qid in asked:
            if qid not in questions:
                continue
            question = questions[qid]
            if question['question'] in seen:
                continue
            row = {'title': deck['title'], **{key: question[key]
                                           for key in ('id', 'kind', 'question')}}
            stream.write(json.dumps(row, ensure_ascii=False) + '\n')
            seen.add(question['question'])
            added += 1
    return added


def shelf_questions(*, root: Path | None = None, k: int = 2,
                    seed: int | None = None) -> list[dict]:
    """Recombine shelved questions once three distinct titles are present."""
    root = sessions_root() if root is None else root
    shelf = _read_shelf(root / 'seed-shelf.jsonl')
    if len({row['title'] for row in shelf}) < 3:
        return []
    picks = (shelf[:k] if seed is None else
             random.Random(seed).sample(shelf, min(k, len(shelf))))
    doors = ('decision', 'trade-off', 'aftermath')
    return [{'id': f's{i + 1}', 'kind': 'seed',
             'question': follow_up(pick, doors[i % len(doors)]),
             'source': 'seed shelf', 'budget': KIND_BUDGETS['generated'],
             'expected': '', 'needs_evidence': False, 'label': 'recombined'}
            for i, pick in enumerate(picks)]


def _qid_order(qid: str) -> tuple:
    """Order qN ids by number, and any other id after them by its text, without raising."""
    match = re.fullmatch(r'q(\d+)', str(qid))
    return (0, int(match[1]), '') if match else (1, 0, str(qid))


def _credited_answers(final: dict) -> list[str]:
    return sorted((qid for qid, a in final.items() if a['check']['credit']),
                  key=lambda qid: (-final[qid]['check']['overlap'],
                                   final[qid]['check']['words'], _qid_order(qid)))


def best_answer(events: list[dict], deck: dict) -> dict | None:
    """Return the strongest credited final answer, with deterministic ties."""
    final = final_attempts(events, deck)
    ranked = _credited_answers(final)
    if not ranked:
        return None
    qid = ranked[0]
    question = next(q for q in deck['questions'] if q['id'] == qid)
    return {'id': qid, 'question': question['question'], 'text': final[qid]['text']}


def weakest_question(events: list[dict], deck: dict) -> str | None:
    """Rank final answers by flags, overlap, and numeric question id."""
    final = final_attempts(events, deck)
    return min(final, key=lambda qid: (-len(final[qid]['check']['flags']),
                                      final[qid]['check']['overlap'], _qid_order(qid)),
               default=None)


def cheat_card(events: list[dict], deck: dict) -> str:
    """Collect credited answers and the brief's factual reminders."""
    final = final_attempts(events, deck)
    questions = {q['id']: q['question'] for q in deck['questions']}
    lines = [f"# Cheat card: {deck['title']}", '', '## Your strongest answers']
    ranked = _credited_answers(final)[:3]
    for number, qid in enumerate(ranked, 1):
        lines.extend([f'{number}. Q: {questions[qid]}', f'   "{final[qid]["text"]}"'])
    if not ranked:
        lines.append('No answer has earned credit yet.')
    lines.extend(['', '## Key numbers'])
    lines.extend(f'- {item}: {value}' if value else f'- {item}'
                 for item, value in deck['facts']['key_numbers'])
    lines.extend(['', '## Do not say'])
    lines.extend(f'- {rule}' for rule in deck['facts']['do_not_say'])
    return '\n'.join(lines) + '\n'


#: The fewest questions a rehearsal must ask before it can earn the sigil.
SIGIL_MIN_QUESTIONS = 3


def sigil_ready(events: list[dict], deck: dict) -> bool:
    """Require a real rehearsal: SIGIL_MIN_QUESTIONS asked, one of a kind that needs a stake
    for credit, and recomputed credit on every final answer, so one easy answer earns nothing."""
    asked = {e['id'] for e in events if e.get('type') == 'question'}
    kinds = {q['id']: q['kind'] for q in deck['questions']}
    final = final_attempts(events, deck)
    return (len(asked) >= SIGIL_MIN_QUESTIONS
            and any(kinds.get(qid) in CREDIT_KINDS for qid in asked)
            and all(qid in final and final[qid]['check']['credit'] for qid in asked))


def _index_events(events: list) -> tuple:
    """(questions, attempts, indexed, answers) from a session's events."""
    questions, attempts = {}, {}
    indexed = {kind: {} for kind in ('check', 'rating', 'judge')}
    answers = 0
    for event in events:
        kind = event.get('type')
        if kind == 'question':
            questions.setdefault(event['id'], event)
        elif kind == 'answer':
            answers += 1
            attempts.setdefault(event['id'], {})[event['attempt']] = event
        elif kind in indexed:
            indexed[kind][event['id'], event['attempt']] = event
    return questions, attempts, indexed, answers


def _attempt_mark(i: int, total: int) -> str:
    marks = (['first'] if i == 0 else []) + (['final'] if i == total - 1 else [])
    return f" ({', '.join(marks)})" if marks else ''


def _attempt_line(attempt, mark: str, result: dict, rating, question: dict, judge,
                  seconds=None) -> str:
    line = (f"- attempt {attempt}{mark}: words {result.get('words', '?')} / "
            f"{result.get('budget', question.get('budget', '?'))}; "
            f"{'; '.join(result.get('flags', [])) or 'no flags'}; "
            f"notes: {'; '.join(result.get('notes', [])) or 'none'}; "
            f"self-rating: {rating if rating is not None else 'not rated'}")
    if judge is not None:
        line += f"; judge grade: {judge['grade']}"
    if seconds is not None:
        line += f"; time to answer: {int(seconds)}s {vine(seconds)}".rstrip()
    return line


def _attempt_result(qid: str, attempt, attempts: dict, indexed: dict, card, deck) -> dict:
    """One attempt's check, recomputed from the session deck when it can be, else as logged.

    A logged result is a claim the session wrote; the deck and the answer are evidence."""
    answer = attempts.get(qid, {}).get(attempt, {})
    if card is not None and 'text' in answer:
        return check_answer(answer['text'], card, deck)
    return indexed['check'].get((qid, attempt), {}).get('result', {})


def _session_deck(session: Path):
    """The session's deck.json, or None when the session has none."""
    try:
        return json.loads((session / 'deck.json').read_text(encoding='utf-8'))
    except (FileNotFoundError, ValueError):
        return None


def _disagreement(qid: str, attempt, result: dict, rating):
    """A line when the self-rating contradicts the check, else None."""
    passed = result.get('passed')
    if result and ((rating in (4, 5) and not passed) or (rating in (1, 2) and passed)):
        return f"- {qid} attempt {attempt}: self-rating {rating}, check {'passed' if passed else 'failed'}"
    return None


def _retry_line(first: dict, final: dict) -> str:
    evidence = ('unchanged' if bool(first.get('evidence')) == bool(final.get('evidence'))
                else 'gained' if final.get('evidence') else 'lost')
    return (f"Retry progress: words {first.get('words', '?')} -> {final.get('words', '?')}; "
            f"flags {len(first.get('flags', []))} -> {len(final.get('flags', []))}; evidence {evidence}")


def _question_section(qid: str, question: dict, attempts: dict, indexed: dict,
                      deck=None, durations=None) -> tuple:
    """(lines, results, disagreements) for one question, attempts in order."""
    lines = [f"## {qid}: {question['question']}"]
    numbers = sorted(attempts.get(qid, {}))
    card = next((q for q in deck['questions'] if q['id'] == qid), None) if deck else None
    results, disagreements = [], []
    for i, attempt in enumerate(numbers):
        key = qid, attempt
        result = _attempt_result(qid, attempt, attempts, indexed, card, deck)
        rating = indexed['rating'].get(key, {}).get('self')
        results.append(result)
        lines.append(_attempt_line(attempt, _attempt_mark(i, len(numbers)), result, rating,
                                   question, indexed['judge'].get(key),
                                   (durations or {}).get(key)))
        disagreement = _disagreement(qid, attempt, result, rating)
        if disagreement:
            disagreements.append(disagreement)
    if len(results) > 1:
        lines.append(_retry_line(results[0], results[-1]))
    return lines, results, disagreements


def _dismissal_lines(events: list) -> list:
    dismissals = [e for e in events if e.get('type') == 'dismiss']
    counts = Counter(e['flag'].split(':', 1)[0] for e in dismissals)
    lines = [f"- {e['id']} attempt {e['attempt']}: {e['flag']}" for e in dismissals]
    lines += [f'- {kind}: {count}' for kind, count in counts.items()]
    if not dismissals:
        lines.append('None.')
    checks = sum(e.get('type') == 'check' for e in events)
    lines.append(f'Dismissals per check: {len(dismissals)}/{checks}' if checks
                 else 'Dismissals per check: N/A (no checks)')
    return lines


def scorecard(session: Path) -> str:
    """Render the recorded checks, retries and disagreements as markdown."""
    events = read_events(session)
    start = next((e for e in events if e.get('type') == 'start'), {})
    questions, attempts, indexed, answers = _index_events(events)
    deck, durations = _session_deck(session), _answer_durations(events)
    lines = [f"# Scorecard: {start.get('title', 'Untitled')}",
             f"persona: {start.get('persona', '')}; mode: {start.get('mode', '')}; "
             f"seed: {start.get('seed')}; question count: {start.get('n', len(questions))}", '']
    disagreements = []
    first_passed = final_passed = final_credit = 0
    for qid, question in questions.items():
        section, results, found = _question_section(qid, question, attempts, indexed,
                                                    deck, durations)
        lines.extend(section)
        disagreements.extend(found)
        if results:
            first, final = results[0], results[-1]
            first_passed += bool(first.get('passed'))
            final_passed += bool(final.get('passed'))
            final_credit += bool(final.get('passed') and final.get('credit'))
        lines.append('')
    lines.extend(['## Disagreements', *(disagreements or ['None.']), '', '## Dismissed findings'])
    lines.extend(_dismissal_lines(events))
    lines.extend(['', '## Summary', f'Questions asked: {len(questions)}',
                  f'Answers given: {answers}', f'First attempts passed: {first_passed}',
                  f'Final attempts passed: {final_passed}',
                  f'Final attempts earned credit: {final_credit}'])
    markdown = '\n'.join(lines) + '\n'
    (session / 'scorecard.md').write_text(markdown, encoding='utf-8')
    return markdown


@dataclass(frozen=True)
class Brief:
    title: str
    talking_points: tuple[str, ...]
    questions_to_ask: tuple[str, ...]
    objections: tuple[tuple[str, str], ...]
    do_not_say: tuple[str, ...]
    key_numbers: tuple[tuple[str, str], ...]
    numbers: frozenset[str]
    fractions: frozenset[tuple[str, str]]


def find_numbers(text: str) -> list[str]:
    """Extract digit-written values, expanding supported scale suffixes exactly."""
    # A minus sign (or U+2212) counts only after the start, a space or "(", so the
    # hyphen in a range such as 10-20 never makes the second number negative.
    pattern = (r'(?:(?<![^\s(])([-\u2212]))?'
               r'(?<![@#])(?<![^\W_])(?<!\d\.)(\d+(?:,\d{3})*(?:\.\d+)?)'
               r'(?: ?(thousand|million|billion|bn|[kKMB])(?![^\W_]))?')
    scales = {'k': 3, 'K': 3, 'thousand': 3, 'M': 6, 'million': 6,
              'B': 9, 'bn': 9, 'billion': 9}
    values = []
    for match in re.finditer(pattern, text):
        whole, _, fraction = match[2].replace(',', '').partition('.')
        digits = str(int(whole + fraction))
        places = len(fraction) - scales.get(match[3], 0)
        if places > 0:
            digits = digits.zfill(places + 1)
            value = (digits[:-places] + '.' + digits[-places:]).rstrip('0').rstrip('.')
        else:
            value = str(int(digits) * 10 ** (-places))
        values.append('-' + value if match[1] and value != '0' else value)
    return values


def find_fractions(text: str) -> list[tuple[str, str]]:
    """Extract slash and 'of' fractions in their original order."""
    return re.findall(r'(?<![^\W_])(\d+)(?:\s*/\s*|\s+of\s+)(\d+)(?![^\W_])', text)


def banned_phrases(rule: str) -> tuple[str, ...]:
    """Return quoted prohibitions before any recommended alternative."""
    tokens = r'"([^"]*)"|“([^”]*)”| -- | — | -> | → |; say| say (?=["“])| instead| use (?=["“])'
    phrases = []
    for match in re.finditer(tokens, rule):
        phrase = match[1] if match[1] is not None else match[2]
        if phrase is None:
            break
        phrases.append(phrase)
    return tuple(phrases)


def _clean(value: str) -> str:
    """Remove paired emphasis markers while preserving literal characters."""
    for pattern in (
        r'\*\*(?=\S)(.+?)(?<!\s)\*\*',
        r'(?<!\w)__(?=\S)(.+?)(?<!\s)__(?!\w)',
        r'(?<!\*)\*(?!\*)(?=\S)(.+?)(?<!\s)\*(?!\*)',
        r'(?<!\w)_(?!_)(?=\S)(.+?)(?<!\s)_(?!\w)',
    ):
        value = re.sub(pattern, r'\1', value)
    return value.strip()


def _clean_cell(value: str) -> str:
    value = _clean(value)
    if re.fullmatch(r'"[^"“”]*"|“[^"“”]*”', value):
        return value[1:-1]
    return value


def parse_brief(text: str) -> Brief:
    """Collect recognized sections, ending each at the next markdown heading."""
    fields = {name: [] for name in (
        'talking_points', 'questions_to_ask', 'objections', 'do_not_say', 'key_numbers',
    )}
    aliases = (
        ('talking points', 'talking_points'), ('questions to ask', 'questions_to_ask'),
        ('objections', 'objections'), ('do not say', 'do_not_say'),
        ("don't say", 'do_not_say'), ('never say', 'do_not_say'),
        ('key numbers', 'key_numbers'), ('key figures', 'key_numbers'),
    )
    title = ''
    title_seen = False
    section = None
    in_table = False
    for line in text.splitlines():
        heading = re.match(r'^(#{1,6})\s+(.*)$', line)
        if heading:
            if heading[1] == '#' and not title_seen:
                title = heading[2].strip()
                title_seen = True
            name = heading[2].lower().replace('’', "'")
            section = next((field for keyword, field in aliases if keyword in name), None)
            in_table = False
            continue
        if line.startswith('|'):
            cells = [_clean_cell(cell) for cell in
                     line.strip().removeprefix('|').removesuffix('|').split('|')]
            if not in_table:
                in_table = True
                continue
            if all(re.fullmatch(r':?-+:?', cell) for cell in cells):
                continue
            if section in ('objections', 'key_numbers') and len(cells) >= 2:
                fields[section].append((cells[0], cells[1]))
            continue
        in_table = False
        item = re.match(r'^(?:- |\* |\d+\. )(.*)$', line)
        if item and section and section != 'objections':
            value = re.sub(r'[;.]$', '', _clean(item[1])).strip()
            fields[section].append((value, '') if section == 'key_numbers' else value)
    return Brief(title=title, **{key: tuple(value) for key, value in fields.items()},
                 numbers=frozenset(find_numbers(text)), fractions=frozenset(find_fractions(text)))


RULES_VERSION = 1
PERSONAS: dict[str, str] = {
    'sceptic': 'Polite but doubtful; presses for evidence and numbers.',
    'friendly': 'Warm and curious; asks open questions and lets you finish.',
    'rushed': 'Short of time; cuts long answers short and wants the point in one sentence.',
}
MODES = ('rehearse', 'swap', 'both')
KIND_BUDGETS: dict[str, int] = {
    'opener': 90, 'objection': 80, 'talking_point': 100, 'key_number': 50,
    'hard_org': 90, 'closer': 60, 'your_question': 40, 'both': 80, 'generated': 90,
}
RUBRIC: dict[str, tuple[str, ...]] = {
    'objection': ('answers the objection in the first sentence',
                  "uses the brief's response in your own words",
                  'stays within the word budget', 'says nothing on the do-not-say list'),
    'talking_point': ('states the point plainly', 'gives one piece of evidence from the brief',
                      'stays within the word budget'),
    'key_number': ('gives the number exactly as the brief has it',
                   'names where it comes from', 'says what it does not show'),
    'hard_org': ('answers directly', 'gives one concrete fact about your side',
                 'stays within the word budget'),
    'your_question': ('one question, not two', 'open, not yes or no', 'within the word budget'),
    'both': ("the other side's line sounds like them", 'your reply answers it'),
    'opener': ('says what you want from the meeting in one sentence',
               'names one reason it helps them'),
    'closer': ('asks one of your prepared questions', 'one question at a time'),
}
RUBRIC['generated'] = RUBRIC['talking_point']
RUBRIC['seed'] = ('answers the pressure directly', 'stays within the word budget')
HARD_ORG_QUESTIONS: tuple[str, ...] = (
    'Why should we work with you rather than someone bigger?',
    'What do you get out of this?',
    'Who else on your side is involved, and who decides?',
    'What happens on your side if this goes badly?',
)
DOORS: dict[str, str] = {
    'decision': 'On "{topic}": what exactly do you want me to decide today?',
    'trade-off': 'On "{topic}": what would you give up to get this, and why is it worth it?',
    'aftermath': 'On "{topic}": say it goes wrong in six months. What happened, and what do you do?',
}


def _card(kind: str, question: str, expected: str, source: str, *,
          needs_evidence: bool = True, budget: int | None = None) -> dict:
    return {'kind': kind, 'question': question, 'expected': expected, 'source': source,
            'budget': KIND_BUDGETS[kind] if budget is None else budget,
            'needs_evidence': needs_evidence,
            'label': 'generic' if kind == 'hard_org' else 'from-brief'}


@dataclass(frozen=True)
class DeckBuilder:
    """Build a fresh deterministic deck without mutating the brief or global RNG."""

    brief: Brief
    persona: str = 'sceptic'
    n: int = 8
    seed: int | None = None
    mode: str = 'rehearse'

    def build(self) -> dict:
        self._validate()
        expected = ' '.join(self.brief.talking_points)
        pools = {'swap': self._swap_pools, 'both': self._both_pools}.get(
            self.mode, self._rehearse_pools)(expected)
        questions = self._frame(self._select(pools), expected)
        for i, question in enumerate(questions, 1):
            question['id'] = f'q{i}'
        return {
            'version': 1, 'rules_version': RULES_VERSION, 'title': self.brief.title,
            'persona': {'preset': self.persona, 'behaviour': PERSONAS[self.persona]},
            'mode': self.mode, 'seed': self.seed,
            'rubric': {q['kind']: RUBRIC[q['kind']] for q in questions},
            'facts': self._facts(),
            'questions': questions,
        }

    def _validate(self) -> None:
        if self.persona not in PERSONAS:
            raise ValueError(f'Unknown persona: {self.persona}')
        if self.mode not in MODES:
            raise ValueError(f'Unknown mode: {self.mode}')
        if self.n < 1:
            raise ValueError('n must be at least 1')

    def _swap_pools(self, expected: str) -> list:
        return [[_card('your_question', q, '', f'questions_to_ask #{i}', needs_evidence=False)
                 for i, q in enumerate(self.brief.questions_to_ask, 1)]]

    def _both_pools(self, expected: str) -> list:
        return [[_card('both', f'Write their line, then your reply: {q}', r, f'objections #{i}')
                 for i, (q, r) in enumerate(self.brief.objections, 1)]]

    def _rehearse_pools(self, expected: str) -> list:
        objections = [_card('objection', q, r, f'objections #{i}')
                      for i, (q, r) in enumerate(self.brief.objections, 1)]
        hard = [_card('hard_org', q, expected, f'hard_org #{i}')
                for i, q in enumerate(HARD_ORG_QUESTIONS, 1)]
        return [objections, self._point_cards(), self._number_cards(), hard]

    def _point_cards(self) -> list:
        templates = ('Why should that matter to me?', 'What evidence do you have?',
                     'What would prove you wrong?', 'Say that again in two sentences.')
        points = []
        for i, point in enumerate(self.brief.talking_points):
            p = point.rstrip().rstrip(string.punctuation + '…“”‘’').rstrip()
            template = i % len(templates)
            points.append(_card('talking_point', f'You say "{p}". {templates[template]}',
                                p, f'talking_points #{i + 1}',
                                needs_evidence=template < 2,
                                budget=60 if template == 3 else 100))
        return points

    def _number_cards(self) -> list:
        numbers = []
        for i, (item, value) in enumerate(self.brief.key_numbers, 1):
            if value:
                question = f'What is the figure for {item}, and where does it come from?'
            else:
                hidden = re.sub(r'\d+(?:,\d{3})*(?:\.\d+)?', '___', item)
                question = f'What is the missing figure in "{hidden}", and where does it come from?'
            numbers.append(_card('key_number', question, value or item, f'key_numbers #{i}'))
        return numbers

    def _select(self, pools: list) -> list:
        rng = random.Random(self.seed)
        if self.seed is not None:
            for pool in pools:
                rng.shuffle(pool)
        questions = [pool[i] for i in range(max(map(len, pools), default=0))
                     for pool in pools if i < len(pool)][:self.n]
        if self.seed is not None:
            rng.shuffle(questions)
        return questions

    def _frame(self, questions: list, expected: str) -> list:
        if self.mode != 'rehearse':
            return questions
        framed = [_card('opener', 'So, what do you want to get out of this conversation?',
                        expected, 'talking_points', needs_evidence=False), *questions]
        if self.brief.questions_to_ask:
            framed.append(_card('closer', 'What do you want to ask me?',
                                ' '.join(self.brief.questions_to_ask), 'questions_to_ask',
                                needs_evidence=False))
        return framed

    def _facts(self) -> dict:
        brief = self.brief
        return {
            'numbers': sorted(brief.numbers),
            'fractions': sorted(f'{a}/{b}' for a, b in brief.fractions),
            'banned': list(dict.fromkeys(p for rule in brief.do_not_say
                                         for p in banned_phrases(rule))),
            'rules': [rule for rule in brief.do_not_say
                      if not re.search(r'"[^"]*"|“[^”]*”', rule)],
            'do_not_say': list(brief.do_not_say),
            'key_numbers': [list(pair) for pair in brief.key_numbers],
        }


def build_deck(brief: Brief, *, persona: str = 'sceptic', n: int = 8,
               seed: int | None = None, mode: str = 'rehearse') -> dict:
    """Return the Step 2 question deck and its mechanical grading metadata."""
    return DeckBuilder(brief, persona=persona, n=n, seed=seed, mode=mode).build()


def follow_up(question: dict, door: str) -> str:
    """Open a specified follow-up door using only the question's topic."""
    if door not in DOORS:
        raise ValueError(f'Unknown door: {door}')
    return DOORS[door].format(topic=question['question'][:60].rstrip())


def fog(text: str) -> str:
    """Hide letters and digits while preserving whitespace and punctuation."""
    return ''.join('░' if c.isalpha() or c.isdigit() else c for c in text)


STOPWORDS: frozenset[str] = frozenset('''that this with from have what your they them
then than there their about would could should which when where does into been were
will just also only some more most very much many such because while these those
each even over like make made want need know here said says tell really thing things
being after before other again once still both every'''.split())
STAKE_MARKERS: tuple[str, ...] = (
    'so you', 'for you', 'you get', 'you can', 'risk', 'cost', 'decide',
    'decision', 'approve', 'deadline', 'trade-off', 'worth',
)


def content_words(text: str) -> list[str]:
    """Return distinct meaningful words in their original order."""
    words = re.findall(r"[^\W\d_]+(?:['-][^\W\d_]+)*", text.lower())
    return list(dict.fromkeys(w for w in words
                             if sum(c.isalpha() for c in w) >= 4 and w not in STOPWORDS))


def _has_phrase(text: str, phrase: str) -> bool:
    # (?<!\w) and (?!\w) rather than \b, so a phrase that starts or ends with
    # punctuation ("C++", ".NET", "100%") still matches when it stands alone.
    pattern = r'(?<!\w)' + r'\s+'.join(re.escape(p) for p in phrase.split()) + r'(?!\w)'
    return bool(phrase and re.search(pattern, text, re.IGNORECASE))


def _incidental_number(value: str) -> bool:
    number = Decimal(value)
    return number == number.to_integral_value() and (0 <= number <= 12 or 1900 <= number <= 2100)


CREDIT_KINDS = ('objection', 'talking_point', 'hard_org')


def _allowed_numbers(facts: dict) -> set:
    """The brief's numbers, plus each one of 1000 or more rounded to 2 and 3 significant figures."""
    allowed = {Decimal(n) for n in facts['numbers']}
    for number in tuple(allowed):
        if abs(number) >= 1000:
            allowed.update(Decimal(format(number, f'.{digits}g')) for digits in (2, 3))
    return allowed


def _coverage_notes(actual: set, expected: list) -> list:
    """A note naming planned brief words the answer left out, when it used under a third."""
    planned = expected[:8]
    if len(planned) >= 3 and len(actual.intersection(planned)) < len(planned) / 3:
        missing = [w for w in planned if w not in actual][:3]
        return ['missing from the brief: ' + ', '.join(missing)]
    return []


def _budget_findings(words: int, budget: int) -> tuple:
    """(notes, flags): over budget is a note, and over 1.5 times the budget is a flag."""
    if words > 1.5 * budget:
        return [], [f'far over budget: {words} words, budget {budget}']
    if words > budget:
        return [f'over budget: {words} words, budget {budget}'], []
    return [], []


def _failure_flags(answer: str, question: dict, banned: list, unknown: list,
                   fractions: list, evidence: bool) -> list:
    """The findings that fail an answer, in the order the build record fixes."""
    flags = ['no answer'] if not answer.strip() else []
    flags += [f'do-not-say: "{p}"' for p in banned]
    flags += [f'number not in the brief: {n}' for n in unknown]
    flags += [f'fraction not in the brief: {f}' for f in fractions]
    if question.get('needs_evidence', True) and not evidence:
        flags.append('no evidence from the brief')
    if question['kind'] == 'your_question' and answer.count('?') >= 2:
        flags.append('more than one question')
    return flags


def check_answer(answer: str, question: dict, deck: dict) -> dict:
    """Apply the deterministic Step 3 floor, keeping advice separate from failures."""
    facts = deck['facts']
    allowed = _allowed_numbers(facts)
    numbers = list(dict.fromkeys(find_numbers(answer)))
    unknown = [n for n in numbers if Decimal(n) not in allowed and not _incidental_number(n)]
    fractions = [f'{a}/{b}' for a, b in find_fractions(answer)
                 if f'{a}/{b}' not in facts['fractions']]
    banned = [p for p in facts['banned'] if _has_phrase(answer, p)]
    words, budget = len(answer.split()), question['budget']
    actual = set(content_words(answer))
    expected = content_words(question['expected'])
    topics = content_words(question['question'])
    evidence = any(Decimal(n) in allowed for n in numbers) or len(actual.intersection(expected)) >= 2
    overlap = round(len(actual.intersection(topics)) / len(topics), 2) if topics else 1.0
    off_topic = overlap == 0 and not evidence and words > 20
    coverage = _coverage_notes(actual, expected)
    notes, flags = _budget_findings(words, budget)
    notes += ['may not answer the question'] if off_topic else []
    notes += coverage
    flags += _failure_flags(answer, question, banned, unknown, fractions, evidence)
    stake = any(_has_phrase(answer, marker) for marker in STAKE_MARKERS)
    return {
        'words': words, 'budget': budget, 'over_budget': words > budget,
        'banned': banned, 'numbers_not_in_brief': unknown,
        'fractions_not_in_brief': fractions, 'evidence': evidence,
        'overlap': overlap, 'off_topic': off_topic, 'coverage': coverage,
        'notes': notes, 'flags': flags, 'passed': not flags, 'stake': stake,
        'credit': not flags and (stake or question['kind'] not in CREDIT_KINDS),
    }


def answer_follow_up(answer: str, check: dict, question: dict, level: int = 0) -> str:
    """Choose the first applicable challenge without inventing supporting facts."""
    if check['numbers_not_in_brief']:
        return f"You said {check['numbers_not_in_brief'][0]}. Where is that written down?"
    for a, b in find_fractions(answer):
        if int(a) < int(b):
            return f'What happened in the other {int(b) - int(a)}?'
    for number in find_numbers(answer):
        if check['evidence'] or not _incidental_number(number):
            return f'Who measured {number}, and how?'
    for word in ('always', 'never', 'all', 'only', 'best', 'guarantee'):
        if _has_phrase(answer, word):
            return f'You said "{word}". Give me the exception.'
    if check['over_budget']:
        return 'Say that again in one sentence.'
    if question['kind'] == 'objection' and not check['evidence']:
        return 'That is a claim. What can you show me?'
    if level >= 2:
        return "If you're wrong, what does it cost me?"
    if level == 1:
        return "Suppose I don't believe that. What changes my mind?"
    topics = set(content_words(question['question']))
    term = next((w for w in content_words(answer) if w not in topics), 'that')
    return f'What do you mean by "{term}"?'


def judge_prompt(question: dict, answer: str, rubric: tuple[str, ...], redact=None) -> str:
    """Build a blind grading request and redact the entire request."""
    text = (f'Question: {question["question"]}\nAnswer: {answer}\nRubric:\n'
            + '\n'.join(f'{i}. {item}' for i, item in enumerate(rubric, 1))
            + '\nGrade the answer from 1 (poor) to 5 (excellent) against the rubric. '
            'Reply with one JSON object: {"grade": <1-5>, "worked": "...", '
            '"cut": "...", "stronger": "..."}.')
    if redact is None:
        from lib.redaction_shield import Shield, load_denylist
        return Shield(load_denylist(), profile='llm_egress').redact(text).text
    return redact(text)


def merge_generated(deck: dict, generated: list[str], kind: str = 'generated') -> dict:
    """Append distinct questions without changing the original deck.

    kind "generated" (outside models, labelled simulated) takes the brief's answers as
    its expected text; kind "seed" (the shelf's recombined pressure questions) needs no
    evidence, as shelf_questions emits them."""
    if kind not in ('generated', 'seed'):
        raise ValueError(f'unknown merge kind: {kind}')
    result = copy.deepcopy(deck)
    seen = {q['question'] for q in result['questions']}
    used = {q['id'] for q in result['questions']}
    number = max((int(qid[1:]) for qid in used if re.fullmatch(r'q\d+', qid)), default=0) + 1
    # The brief's own answers, so a generated question can be met with evidence even
    # when the brief holds no number.
    brief_text = ' '.join(q['expected'] for q in result['questions'] if q.get('expected'))
    for text in generated:
        if not text.strip() or text in seen:
            continue
        card = dict(id=f'q{number}', kind=kind, question=text, source=kind,
                    budget=KIND_BUDGETS['generated'], expected=brief_text, label='simulated')
        if kind == 'seed':
            card.update(source='seed shelf', expected='', needs_evidence=False, label='recombined')
        result['questions'].append(card)
        seen.add(text)
        number += 1
    result['rubric'].setdefault(kind, RUBRIC[kind])
    return result


def _session_inputs(session: Path) -> tuple[list[dict], dict]:
    """Load the journal and required deck for a rehearsal session."""
    try:
        deck = json.loads((session / 'deck.json').read_text(encoding='utf-8'))
    except FileNotFoundError:
        raise ValueError(f'no deck.json in {session}') from None
    return read_events(session), deck


def main(argv: list[str] | None = None) -> int:
    """Dispatch the rehearsal command line."""
    parser = argparse.ArgumentParser(description='Mock interview rehearsal tools')
    subs = parser.add_subparsers(dest='command', required=True)
    for name in ('deck', 'start'):
        command = subs.add_parser(name)
        command.add_argument('brief', type=Path)
        command.add_argument('--persona', default='sceptic')
        command.add_argument('--n', type=int, default=8)
        command.add_argument('--seed', type=int)
        command.add_argument('--mode', default='rehearse')
        if name == 'start':
            command.add_argument('--slug', required=True)
    for name in ('check', 'judge-prompt', 'follow-up', 'press', 'merge'):
        command = subs.add_parser(name)
        command.add_argument('deck', type=Path)
        if name in ('check', 'judge-prompt', 'follow-up', 'press'):
            command.add_argument('qid')
        if name in ('check', 'judge-prompt', 'press'):
            answers = command.add_mutually_exclusive_group(required=True)
            answers.add_argument('--answer')
            answers.add_argument('--answer-file', type=Path)
        if name == 'follow-up':
            command.add_argument('door')
        if name == 'press':
            command.add_argument('--level', type=int, default=0)
        if name == 'merge':
            command.add_argument('--generated', type=Path, required=True)
            command.add_argument('--kind', choices=('generated', 'seed'), default='generated')
    command = subs.add_parser('log')
    command.add_argument('session', type=Path)
    command.add_argument('event_json')
    subs.add_parser('scorecard').add_argument('session', type=Path)
    subs.add_parser('fog').add_argument('text')
    subs.add_parser('where')
    for name in ('best', 'weakest', 'cheatcard', 'ticket', 'shelve', 'sigil'):
        subs.add_parser(name).add_argument('session', type=Path)
    command = subs.add_parser('shelf')
    command.add_argument('--k', type=int, default=2)
    command.add_argument('--seed', type=int)
    args = parser.parse_args(argv)
    exit_code = 0

    def as_json(value):
        return json.dumps(value, indent=2, ensure_ascii=False)

    def make_deck():
        raw = args.brief.read_bytes()
        deck = build_deck(parse_brief(raw.decode('utf-8')), persona=args.persona,
                          n=args.n, seed=args.seed, mode=args.mode)
        return deck, raw

    def start():
        deck, raw = make_deck()
        session = new_session(args.slug)
        deck['brief_sha256'] = hashlib.sha256(raw).hexdigest()
        (session / 'deck.json').write_text(as_json(deck) + '\n', encoding='utf-8')
        log_event(session, dict(type='start', title=deck['title'], persona=deck['persona'],
                                mode=deck['mode'], seed=deck['seed'], n=len(deck['questions'])))
        return session

    def load_deck():
        return json.loads(args.deck.read_text(encoding='utf-8'))

    def question():
        deck = load_deck()
        card = next((q for q in deck['questions'] if q['id'] == args.qid), None)
        if card is None:
            raise ValueError(f'no question {args.qid} in the deck')
        return deck, card

    def answer():
        return (args.answer_file.read_text(encoding='utf-8')
                if args.answer_file is not None else args.answer)

    def check():
        deck, card = question()
        return as_json(check_answer(answer(), card, deck))

    def press():
        deck, card = question()
        text = answer()
        return answer_follow_up(text, check_answer(text, card, deck), card, args.level)

    def judge():
        deck, card = question()
        return judge_prompt(card, answer(), tuple(deck['rubric'][card['kind']]))

    def weakest():
        nonlocal exit_code
        result = weakest_question(*_session_inputs(args.session))
        if result is None:
            exit_code = 1
        return result

    def cheatcard():
        result = cheat_card(*_session_inputs(args.session))
        (args.session / 'cheatcard.md').write_text(result, encoding='utf-8')
        return result

    def sigil():
        from lib import sigil
        nonlocal exit_code
        events, deck = _session_inputs(args.session)
        if not sigil_ready(events, deck):
            print(f'not earned: a rehearsal needs at least {SIGIL_MIN_QUESTIONS} questions, '
                  'one of them an objection, talking point or pointed question, and credit on '
                  'every final answer', file=sys.stderr)
            exit_code = 1
            return None
        # The passport lives outside the backup root, so the reference is a digest of the
        # session folder's name: a slug may name a real person or company.
        ref = 'rehearsal-' + hashlib.sha256(args.session.name.encode('utf-8')).hexdigest()[:12]
        minted, recorded = sigil.mint_for_milestone(
            'rehearsal', ref, verify=lambda kind, ref: sigil_ready(events, deck))
        return minted.render()

    handlers = {
        'deck': lambda: as_json(make_deck()[0]),
        'start': start,
        'check': check,
        'log': lambda: as_json(log_event(args.session, json.loads(args.event_json))),
        'scorecard': lambda: scorecard(args.session),
        'follow-up': lambda: follow_up(question()[1], args.door),
        'press': press,
        'fog': lambda: fog(args.text),
        'judge-prompt': judge,
        'merge': lambda: as_json(merge_generated(load_deck(), args.generated.read_text(encoding='utf-8').splitlines(), args.kind)),
        'where': sessions_root,
        'best': lambda: as_json(best_answer(*_session_inputs(args.session))),
        'weakest': weakest,
        'cheatcard': cheatcard,
        'ticket': lambda: punch_ticket(args.session, _session_inputs(args.session)[1]),
        'shelve': lambda: shelve(*_session_inputs(args.session)),
        'shelf': lambda: as_json(shelf_questions(k=args.k, seed=args.seed)),
        'sigil': sigil,
    }
    try:
        result = handlers[args.command]()
        if result is not None:
            print(result)
    except (paramount_backups.ParamountBackupError, ValueError, OSError) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    return exit_code


if __name__ == '__main__':
    sys.exit(main())
