"""F025: find and fix repetition and filler in a script before it is rendered.

Retention analysis (retention.py) showed viewers leaving at about 5 seconds, on
line 2, which often repeats the title as a long "Could X ... by 2045?" question.
This module looks at the narrated lines of a script and flags:

  * title_repeat   - a line that says the title again (word overlap plus a
                     simple semantic check: same question shape, close wording);
  * prev_repeat    - a line that repeats the line before it;
  * near_duplicate - a line or sentence that repeats an earlier one;
  * filler         - stock padding ("In this video", "Let's dive in",
                     "you won't believe", video_qa.TEMPLATE_PHRASES ...);
  * long_line2     - line 2 too long for the moment most viewers decide to stay.

Fixes are deterministic where possible (drop a filler sentence, drop a duplicate
line) and otherwise one small AI rewrite of the flagged lines. A line is only
ever dropped when every number and name in it, and nearly all its content
words, are said elsewhere in the script; an AI rewrite is only kept when it
keeps every number and name and adds none.

Public:
  detect(lines, title, long_form=False) -> list[dict]
  fix(lines, title, long_form=False, use_ai=True) -> (lines, report)
  summary(db_path=None, limit=10) -> list[dict]   (rows of script_checks)
"""
from __future__ import annotations

import difflib
import re

# ------------------------------------------------------------------ words --

_STOP = frozenset("""
a an the of to in on for with by from and or but nor so yet is are was were be been being am
it its it's they them their theirs we our ours us you your yours he him his she her hers i me my
at as into onto than then such just ever even still also about over under before after again
really actually finally eventually now today one more most very all every any some not no yes
there here which who whom whose when where while what why how could would will can might may
shall should must do does did done have has had having if out up down through this that these
those itself themselves only own same too much many each other another like
""".split())

_SPOKEN_STARTERS = frozenset({
    "today", "yet", "but", "and", "so", "now", "then", "instead", "beyond", "by", "in", "on",
    "after", "before", "imagine", "what", "how", "why", "could", "will", "can", "this", "these",
    "scientists", "researchers", "experts", "engineers", "biologists", "physicists", "doctors",
    "some", "most", "every", "each", "one", "its", "their", "our", "your", "if", "when", "while",
})

FILLER_PATTERNS = (
    r"\bin (?:this|today'?s|the next|our) (?:video|short|episode|clip)\b",
    r"\blet'?s (?:dive|jump|get) (?:right )?(?:in|into it|started)\b",
    r"\blet'?s (?:find out|take a look|explore|break it down)\b",
    r"\byou won'?t believe\b",
    r"\bwelcome (?:back )?to (?:our|the|my|this) channel\b",
    r"\bwithout further ado\b",
    r"\bbuckle up\b",
    r"\bstay tuned\b",
    r"\bbut (?:that'?s|that is) not all\b",
    r"\b(?:make sure to|don'?t forget to) (?:like|subscribe|hit)\b",
    r"\bhave you ever wondered\b",
    r"\bkeep watching to\b",
    r"\bwatch (?:until|till) the end\b",
)
_FILLER_RE = re.compile("|".join(FILLER_PATTERNS), re.I)
# A filler opener that can simply be cut off the front of a sentence.
_LEAD_IN_RE = re.compile(
    r"^\s*(?:so,?\s+)?(?:in (?:this|today'?s) (?:video|short|episode)\s*,?\s*(?:we(?:'ll| will)?|i(?:'ll| will)?)?\s*"
    r"(?:(?:are going to|will|'ll)\s+)?(?:look at|explore|discover|find out|learn|uncover|see)?\s*:?\s*"
    r"|let'?s (?:dive|jump) (?:right )?in(?:to it)?[.!,:]?\s*"
    r"|you won'?t believe\s+(?:this|it)?[.!,:]?\s*"
    r"|without further ado,?\s*)",
    re.I,
)

LINE2_MAX_WORDS = {"short": 14, "long": 24}
_TITLE_REPEAT = 0.6
_PREV_REPEAT = 0.6
_NEAR_DUP_JACCARD = 0.55
_SEQ_DUP = 0.8


def _template_phrases() -> tuple[str, ...]:
    try:
        from .video_qa import TEMPLATE_PHRASES
        return tuple(TEMPLATE_PHRASES)
    except Exception:
        return ()


def _stem(word: str) -> str:
    if len(word) > 4:
        for suffix, repl in (("ies", "y"), ("ing", ""), ("ed", ""), ("es", ""), ("s", "")):
            if word.endswith(suffix) and len(word) - len(suffix) >= 3:
                return word[: len(word) - len(suffix)] + repl
    return word


def content_words(text: str) -> set[str]:
    words = re.findall(r"[a-z0-9]+(?:'[a-z]+)?", str(text).lower().replace("’", "'"))
    return {_stem(w) for w in words if (len(w) > 2 or w.isdigit()) and w not in _STOP}


def _norm(text: str) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", str(text).lower()))


def _seq(a: str, b: str) -> float:
    return difflib.SequenceMatcher(None, _norm(a), _norm(b)).ratio()


def _overlap(a: set, b: set) -> float:
    return len(a & b) / min(len(a), len(b)) if a and b else 0.0


def _jaccard(a: set, b: set) -> float:
    return len(a & b) / len(a | b) if a and b else 0.0


def _is_question(text: str) -> bool:
    return str(text).strip().endswith("?")


def _modal_start(text: str) -> str:
    match = re.match(r"\s*(could|will|can|would|is|are|did|does|how|what|why|might)\b", str(text), re.I)
    return match.group(1).lower() if match else ""


def sentences(text: str) -> list[str]:
    return [s for s in re.split(r"(?<=[.!?])\s+", str(text).strip()) if s.strip()]


def numbers(text: str) -> set[str]:
    from .verified_facts import numbers_in
    return numbers_in(text)


def names(text: str) -> set[str]:
    """Capitalised words (names), including a sentence-opening one that is not a common starter."""
    from .verified_facts import _names_in

    found = set(_names_in(text))
    for sentence in sentences(text):
        first = sentence.split()[0].strip("\"'“”‘’()[],.;:!?—–-") if sentence.split() else ""
        first = re.sub(r"['’]s$", "", first)
        if len(first) > 2 and first[:1].isupper() and first.lower() not in _STOP \
                and first.lower() not in _SPOKEN_STARTERS:
            found.add(first)
    return found


def facts_elsewhere(line: str, others: list[str]) -> bool:
    """True when every number and name in `line` is said in one of `others`."""
    other_text = " ".join(others)
    if not numbers(line) <= numbers(other_text):
        return False
    low = other_text.lower()
    return all(re.search(r"\b" + re.escape(name.lower()) + r"\b", low) for name in names(line))


def _droppable(index: int, lines: list[str], title: str, dropped: set[int]) -> bool:
    others = [l for j, l in enumerate(lines) if j != index and j not in dropped]
    if not facts_elsewhere(lines[index], others):
        return False
    own = content_words(lines[index])
    known = set().union(*(content_words(l) for l in others)) | content_words(title)
    novel = own - known
    return len(novel) <= max(2, int(0.25 * len(own)))


def title_similarity(line: str, title: str) -> float:
    """Share of the title said again in `line`, with a nudge for the same question shape."""
    t_words, l_words = content_words(title), content_words(line)
    if not t_words or not l_words:
        return 0.0
    shared = t_words & l_words
    coverage = len(shared) / len(t_words)
    # A short title ("Why Mudskippers Climb Trees") shares two words with half the
    # script; only three shared words, or the whole title asked again, is a repeat.
    if len(shared) < 3 and not (coverage == 1.0 and _is_question(line)):
        return round(min(coverage, 0.5), 2)
    score = max(coverage, 0.5 * coverage + 0.5 * _seq(line, title))
    if _is_question(line) and (_is_question(title) or _modal_start(title)) and \
            (_modal_start(line) == _modal_start(title) or _modal_start(line) in {"how", "could", "will", "can"}):
        score += 0.15
    return round(score, 2)


# ----------------------------------------------------------------- detect --

def detect(lines: list[str], title: str, long_form: bool = False) -> list[dict]:
    """Every repetition/filler problem in the script, one dict per finding.

    Each: {"line": index from 0, "kind": ..., "detail": str, "score": float, "other": index|None}.
    """
    issues: list[dict] = []
    templates = _template_phrases()
    words = [content_words(l) for l in lines]
    seen_sentences: dict[str, int] = {}
    for i, line in enumerate(lines):
        low = line.lower()
        hit = _FILLER_RE.search(line)
        tmpl = next((p for p in templates if p in low), None)
        if hit or tmpl:
            issues.append({"line": i, "kind": "filler", "detail": (hit.group(0) if hit else tmpl),
                           "score": 1.0, "other": None})
        # Early lines (or any question) asking the title again lose the viewer; a later
        # line that answers the title ("fusion might power cities by 2045") is the ending.
        if i > 0 and title and (i <= 2 or _is_question(line)):
            sim = title_similarity(line, title)
            if sim >= _TITLE_REPEAT:
                issues.append({"line": i, "kind": "title_repeat", "detail": f"repeats the title ({sim:.2f})",
                               "score": sim, "other": None})
        if i > 0:
            ov, sq = _overlap(words[i], words[i - 1]), _seq(line, lines[i - 1])
            if (ov >= _PREV_REPEAT and min(len(words[i]), len(words[i - 1])) >= 3) or sq >= _SEQ_DUP:
                issues.append({"line": i, "kind": "prev_repeat",
                               "detail": f"repeats line {i} (overlap {ov:.2f}, wording {sq:.2f})",
                               "score": round(max(ov, sq), 2), "other": i - 1})
        for j in range(0, i - 1):
            jac, sq = _jaccard(words[i], words[j]), _seq(line, lines[j])
            if (jac >= _NEAR_DUP_JACCARD and len(words[i]) >= 4) or sq >= _SEQ_DUP:
                issues.append({"line": i, "kind": "near_duplicate",
                               "detail": f"near-duplicate of line {j + 1} (overlap {jac:.2f}, wording {sq:.2f})",
                               "score": round(max(jac, sq), 2), "other": j})
                break
        for sentence in sentences(line):
            key = _norm(sentence)
            if len(key.split()) >= 6:
                if key in seen_sentences and seen_sentences[key] != i:
                    issues.append({"line": i, "kind": "near_duplicate",
                                   "detail": f"sentence repeated from line {seen_sentences[key] + 1}: {sentence[:60]}",
                                   "score": 1.0, "other": seen_sentences[key], "sentence": sentence})
                seen_sentences.setdefault(key, i)
    if len(lines) > 1:
        limit = LINE2_MAX_WORDS["long" if long_form else "short"]
        n = len(lines[1].split())
        if n > limit:
            issues.append({"line": 1, "kind": "long_line2", "detail": f"line 2 has {n} words (max {limit})",
                           "score": round(n / limit, 2), "other": None})
    return issues


# -------------------------------------------------------------------- fix --

def _strip_filler(line: str, templates: tuple[str, ...]) -> str:
    """The line without filler sentences / lead-ins; '' if nothing else is left."""
    kept: list[str] = []
    for sentence in sentences(line):
        low = sentence.lower()
        if any(p in low for p in templates):
            continue
        cut = _LEAD_IN_RE.sub("", sentence, count=1).strip()
        if not cut or not content_words(cut):
            continue          # the whole sentence was the lead-in ("Let's dive in!")
        if cut != sentence.strip():
            if re.match(r"(?i)(how|why|what|whether|that)\b", cut) and not cut.endswith("?"):
                kept.append(sentence)     # "In this video, we explore how X" -> needs a real rewrite
                continue
            cut = cut[0].upper() + cut[1:]
        if _FILLER_RE.search(cut) and len(content_words(_FILLER_RE.sub("", cut))) <= 1:
            continue          # the whole sentence is filler ("Let's dive in!")
        kept.append(cut or sentence)
    return " ".join(kept).strip()


def _max_drops(count: int, long_form: bool) -> int:
    if long_form:
        return max(1, int(count * 0.15))
    return max(0, min(2, count - 9)) if count >= 9 else (1 if count >= 6 else 0)


_HEDGE_RE = re.compile(r"\?|\b(could|might|may|would|perhaps|possibly|maybe|if|hope|hopes|aim|aims|"
                       r"think|thinks|believe|believes|suggest|suggests|likely|unlikely|potential|"
                       r"potentially|someday|one day)\b", re.I)


def _hedged(text: str) -> bool:
    return bool(_HEDGE_RE.search(str(text)))


def _valid_rewrite(old: str, new: str, others: list[str], title: str) -> str | None:
    """Why a rewrite must be refused (a fact lost or added), or None when it is safe."""
    if not new or len(new.split()) < 3:
        return "empty"
    if _hedged(old) and not _hedged(new):
        return "turns a question or possibility into a stated fact"
    whole = " ".join(others + [old, title])
    lost_numbers = numbers(old) - numbers(new) - numbers(" ".join(others))
    if lost_numbers:
        return f"drops number(s) {sorted(lost_numbers)}"
    added_numbers = numbers(new) - numbers(whole)
    if added_numbers:
        return f"adds number(s) {sorted(added_numbers)}"
    new_low, others_low, whole_low = new.lower(), " ".join(others).lower(), whole.lower()
    lost = [n for n in names(old) if n.lower() not in new_low and n.lower() not in others_low]
    if lost:
        return f"drops name(s) {lost}"
    added = [n for n in names(new) if n.lower() not in whole_low]
    if added:
        return f"adds name(s) {added}"
    # Softer facts (what happened, to what): most of the line's own words must survive.
    own = content_words(old)
    lost_words = own - content_words(new) - set().union(*(content_words(o) for o in others))
    if own and not _is_question(old) and len(lost_words) > max(2, int(0.35 * len(own))):
        return f"drops too much of the line ({', '.join(sorted(lost_words)[:6])})"
    return None


def _ai_rewrite(lines: list[str], title: str, flagged: dict[int, list[str]], long_form: bool) -> dict[int, str]:
    from .genre_topics import _script_json

    limit = LINE2_MAX_WORDS["long" if long_form else "short"]
    numbered = "\n".join(f"{i + 1}. {l}" for i, l in enumerate(lines))
    problems = "\n".join(f"- line {i + 1}: {'; '.join(r)}" for i, r in sorted(flagged.items()))
    prompt = (
        "You edit a narrated video script for viewer retention. Rewrite ONLY the lines listed under "
        "PROBLEMS; leave every other line alone.\n"
        "Rules:\n"
        "- Keep every number, date, name and fact the line states. Do not add any new fact, number, "
        "name, place or claim that is not already in the script.\n"
        "- Never restate the title or ask the title's question again.\n"
        f"- Line 2 must be at most {min(limit, 12)} words and give a concrete reason to keep watching "
        "(a surprising detail already in the line or script), not a generic question.\n"
        "- Do not repeat the line before it. Cut filler such as 'in this video', 'let's dive in', "
        "'you won't believe'.\n"
        "- Keep uncertainty: a question or a 'could/might/may' line must stay a question or keep its "
        "hedge. Never turn a possibility into a stated fact.\n"
        "- Same tone, spoken English, one or two sentences.\n"
        'Return ONLY JSON: {"lines": [{"n": line number, "text": "the new line"}]}\n\n'
        f"TITLE: {title}\n\nSCRIPT:\n{numbered}\n\nPROBLEMS:\n{problems}"
    )
    raw = _script_json(prompt)
    out: dict[int, str] = {}
    for item in raw.get("lines") or []:
        try:
            index = int(item.get("n")) - 1
        except (TypeError, ValueError, AttributeError):
            continue
        text = " ".join(str(item.get("text") or "").split())
        if 0 <= index < len(lines) and index in flagged and text:
            out[index] = text
    return out


def fix(lines: list[str], title: str, long_form: bool = False, use_ai: bool = True) -> tuple[list[str], dict]:
    """(fixed lines, report). report["kept_from"][k] = index of the input line output line k came from."""
    lines = [" ".join(str(l or "").split()) for l in lines]
    original = list(lines)
    issues = detect(lines, title, long_form)
    report: dict = {"issues": issues, "changes": [], "refused": [], "ai_calls": 0, "error": ""}
    if not issues:
        report["kept_from"] = list(range(len(lines)))
        return lines, report
    templates = _template_phrases()

    # 1. filler and repeated sentences inside a line: cut them, keep the rest.
    for issue in issues:
        i = issue["line"]
        if issue["kind"] == "filler":
            cut = _strip_filler(lines[i], templates)
            # Stock padding names the title and "part 4"; those are not facts of the line.
            padding = re.sub(r"\bpart \d+\b", " ", lines[i], flags=re.I)
            padding = re.sub(re.escape(title), " ", padding, flags=re.I) if title else padding
            if cut and cut != lines[i] and facts_elsewhere(padding, [cut, title] + lines[:i] + lines[i + 1:]):
                report["changes"].append({"line": i, "action": "cut_filler", "before": lines[i], "after": cut})
                lines[i] = cut
            elif not cut:
                issue["whole_line"] = True
        elif issue.get("sentence") and len(sentences(lines[i])) > 1:
            kept = [s for s in sentences(lines[i]) if _norm(s) != _norm(issue["sentence"])]
            new = " ".join(kept)
            if kept and new != lines[i] and facts_elsewhere(lines[i], [new] + lines[:i] + lines[i + 1:]):
                report["changes"].append({"line": i, "action": "cut_repeated_sentence",
                                          "before": lines[i], "after": new})
                lines[i] = new

    # 2. whole duplicate / filler lines: drop them when nothing is lost.
    dropped: set[int] = set()
    # A line that was nothing but filler carries nothing: dropping it is always right
    # and does not count against the budget (the hook line stays regardless).
    for issue in issues:
        i = issue["line"]
        if issue["kind"] == "filler" and issue.get("whole_line") and i > 0 and i not in dropped \
                and len(lines) - len(dropped) > 3:
            dropped.add(i)
            report["changes"].append({"line": i, "action": "drop_line", "before": lines[i], "after": "",
                                      "reason": f"filler only: {issue['detail']}"})
    budget = _max_drops(len(lines), long_form)
    used = 0
    filler_lines = {x["line"] for x in issues if x["kind"] == "filler"} - dropped
    drop_kinds = {"prev_repeat", "near_duplicate", "title_repeat"}
    for issue in sorted(issues, key=lambda x: -x["score"]):
        if issue["kind"] not in drop_kinds or issue.get("sentence") or used >= budget:
            continue
        # Of a repeated pair, drop the copy that still carries filler, else the later one.
        pair = [issue["line"]]
        if issue.get("other") is not None:
            pair = sorted([issue["line"], issue["other"]], key=lambda j: (j not in filler_lines, -j))
        for i in pair:
            if i == 0 or i in dropped:
                continue
            if _droppable(i, lines, title, dropped):
                dropped.add(i)
                used += 1
                report["changes"].append({"line": i, "action": "drop_line", "before": lines[i], "after": "",
                                          "reason": issue["detail"]})
                break

    # 3. what is left: one AI rewrite of the flagged lines, checked before use.
    still: dict[int, list[str]] = {}
    remaining = detect([l for j, l in enumerate(lines) if j not in dropped], title, long_form)
    kept_index = [j for j in range(len(lines)) if j not in dropped]
    for issue in remaining:
        if issue["kind"] == "near_duplicate" and issue.get("sentence"):
            continue
        still.setdefault(kept_index[issue["line"]], []).append(issue["detail"])
    if still and use_ai:
        try:
            report["ai_calls"] += 1
            view = [lines[j] for j in kept_index]
            local = {kept_index.index(i): r for i, r in still.items()}
            for k, text in _ai_rewrite(view, title, local, long_form).items():
                i = kept_index[k]
                others = [lines[j] for j in kept_index if j != i]
                why = _valid_rewrite(lines[i], text, others, title)
                if why:
                    report["refused"].append({"line": i, "text": text, "why": why})
                    continue
                report["changes"].append({"line": i, "action": "ai_rewrite", "before": lines[i], "after": text,
                                          "reason": "; ".join(still[i])})
                lines[i] = text
        except Exception as exc:
            report["error"] = f"AI rewrite failed: {exc}"[:300]
    elif still:
        report["unfixed"] = {str(i + 1): r for i, r in still.items()}

    out = [l for j, l in enumerate(lines) if j not in dropped]
    report["kept_from"] = kept_index
    report["before"], report["after"] = original, out
    return out, report


# ---------------------------------------------------------------- summary --

def summary(db_path=None, limit: int = 10) -> list[dict]:
    """Latest repetition checks: [{created_at, channel_id, topic_key, title, issues, changes, ...}]."""
    from .script_review import rows

    out = []
    for row in rows(db_path, limit):
        out.append({
            "created_at": row["created_at"], "channel_id": row["channel_id"], "topic_key": row["topic_key"],
            "title": row["title"], "content_type": row["content_type"],
            "issues": row["repetition_issues"], "changes": row["repetition_changes"],
            "lines_before": len(row["lines_before"]), "lines_after": len(row["lines_after"]),
        })
    return out
