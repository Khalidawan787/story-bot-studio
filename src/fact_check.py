"""F022: fact check for every channel, after a script is written and before it is rendered.

Steps (two small AI calls per script, Wikipedia lookups are free):

  1. extract  - one AI call lists the material claims (numbers, dates, names,
                "scientists found X", records, predictions), each with a
                short Wikipedia search query;
  2. evidence - for each claim: Wikipedia search + plain-text extract of the
                top articles, cut to the sentences that best match the claim
                (plus the channel's own source article when there is one);
  3. verify   - one AI call judges every claim against its evidence and
                proposes line fixes: rewrite to what the evidence says, hedge
                ("scientists think ..."), or remove;
  4. guard    - a fix is only applied when it adds no number or name that is
                in neither the old line nor that claim's evidence. Without
                evidence a line can only be hedged or trimmed, never given a
                new fact.

Future-science speculation ("could X happen by 2045?") is fine as long as it
is framed as speculation; any present-day fact inside it must still be true.

If no evidence can be fetched the script is kept unchanged and the reason is
logged: a fact check never blocks a video.

Public:
  check(lines, title, channel=None, long_form=False, source=None) -> (lines, report)
  summary(db_path=None, limit=10) -> list[dict]   (rows of script_checks)
"""
from __future__ import annotations

import json
import re
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

WIKI_API = "https://en.wikipedia.org/w/api.php"
USER_AGENT = "StoryBotStudio/1.0 (script fact check)"
_TIMEOUT = 15
MAX_CLAIMS = {"short": 8, "long": 14}
_EVIDENCE_CHARS = 700          # per article, per claim
_ARTICLES_PER_CLAIM = 2
_EVIDENCE_SECONDS = 75         # Wikipedia time budget per script; later claims stay unchecked


# ------------------------------------------------------------- wikipedia --

class _Wiki:
    """Tiny Wikipedia client with a per-script cache; gives up after repeated network failures."""

    def __init__(self) -> None:
        import time

        self.cache: dict[str, str] = {}
        self.failures = 0
        self.requests = 0
        self.deadline = time.time() + _EVIDENCE_SECONDS

    def _get(self, params: dict) -> dict:
        import time

        if self.failures >= 3:
            raise RuntimeError("Wikipedia unreachable")
        if time.time() > self.deadline:
            raise RuntimeError("evidence time budget used up")
        query = urllib.parse.urlencode({**params, "format": "json", "formatversion": "2"})
        request = urllib.request.Request(f"{WIKI_API}?{query}", headers={"User-Agent": USER_AGENT})
        import time

        waits = (2, 6, None)       # Wikimedia answers 429 to bursts; wait and try again
        for wait in waits:
            try:
                self.requests += 1
                with urllib.request.urlopen(request, timeout=_TIMEOUT) as response:
                    self.failures = 0
                    return json.loads(response.read().decode("utf-8"))
            except urllib.error.HTTPError as exc:
                if wait is None or exc.code not in (429, 500, 502, 503, 504):
                    self.failures += 1
                    raise
                retry_after = exc.headers.get("Retry-After") if exc.headers else None
                time.sleep(min(15, int(retry_after)) if str(retry_after or "").isdigit() else wait)
            except (urllib.error.URLError, ConnectionError, TimeoutError, OSError):
                if wait is None:
                    self.failures += 1
                    raise
                time.sleep(wait)
        raise RuntimeError("unreachable")

    def search(self, query: str) -> list[str]:
        data = self._get({"action": "query", "list": "search", "srsearch": query, "srlimit": "3",
                          "srprop": ""})
        return [str(hit.get("title")) for hit in (data.get("query") or {}).get("search") or []]

    def text(self, title: str) -> str:
        if title not in self.cache:
            data = self._get({"action": "query", "prop": "extracts", "explaintext": "1", "redirects": "1",
                              "titles": title})
            pages = (data.get("query") or {}).get("pages") or []
            extract = str(pages[0].get("extract") or "") if pages else ""
            self.cache[title] = re.sub(r"\n=+[^=\n]+=+\n", "\n", extract)
        return self.cache[title]


def _claim_words(claim: str) -> set[str]:
    from .repetition import content_words
    return content_words(claim)


def best_sentences(text: str, claim: str, chars: int = _EVIDENCE_CHARS) -> str:
    """The sentences of `text` that best match `claim` (numbers count triple), in text order."""
    from .repetition import numbers

    want, nums = _claim_words(claim), numbers(claim)
    parts = [s.strip() for s in re.split(r"(?<=[.!?])\s+|\n+", text) if len(s.strip()) > 20]
    scored = []
    for index, sentence in enumerate(parts):
        score = len(want & _claim_words(sentence)) + 3 * len(nums & numbers(sentence))
        if score:
            scored.append((score, index))
    picked = sorted(i for _, i in sorted(scored, reverse=True)[:4])
    if not picked and parts:
        picked = [0]
    out = ""
    for i in picked:
        if len(out) + len(parts[i]) > chars:
            break
        out += parts[i] + " "
    return out.strip() or (parts[picked[0]][:chars] if picked else "")


def gather_evidence(claims: list[dict], source=None) -> tuple[dict[int, str], list[str]]:
    """{claim id: evidence text}, notes. Claims without evidence are absent."""
    wiki = _Wiki()
    notes: list[str] = []

    def one(claim: dict) -> tuple[int, str]:
        pieces: list[str] = []
        if source is not None and getattr(source, "text", ""):
            found = best_sentences(source.text, claim["claim"])
            if found:
                pieces.append(f"[{source.title}] {found}")
        query = str(claim.get("query") or "").strip()
        if query:
            try:
                for title in wiki.search(query)[:_ARTICLES_PER_CLAIM]:
                    found = best_sentences(wiki.text(title), claim["claim"])
                    if found:
                        pieces.append(f"[{title}] {found}")
            except Exception as exc:
                notes.append(f"claim {claim['id']}: Wikipedia lookup failed ({str(exc)[:80]})")
        return claim["id"], "\n".join(pieces)

    with ThreadPoolExecutor(max_workers=1) as pool:
        results = list(pool.map(one, claims))
    return {cid: text for cid, text in results if text}, notes


# ------------------------------------------------------------------ AI ----

def is_speculative(channel) -> bool:
    """Future-science channels: predictions are allowed when framed as predictions."""
    text = f"{getattr(channel, 'genre', '')} {getattr(channel, 'tone', '')}".lower()
    return "future" in text or "speculat" in text


def extract_claims(lines: list[str], title: str, channel=None, long_form: bool = False) -> list[dict]:
    from .genre_topics import _script_json

    limit = MAX_CLAIMS["long" if long_form else "short"]
    genre = getattr(channel, "genre", "") or "general"
    numbered = "\n".join(f"{i + 1}. {l}" for i, l in enumerate(lines))
    raw = _script_json(
        f"You prepare a fact check of a {genre} YouTube video script.\n"
        "List the MATERIAL factual claims a viewer would take as true: numbers, dates, named people, "
        "organisations, places or products, 'scientists found X' statements, records and superlatives, "
        "and predictions about the future. Skip opinions, rhetorical questions and narration flourishes. "
        f"At most {limit} claims, the most important and most checkable first.\n"
        "For each give: line (number), claim (the exact claim in under 20 words), kind "
        "(number|date|name|finding|record|speculation), and query: 2-6 words to search Wikipedia for "
        "the article that would confirm it (empty string for pure speculation).\n"
        'Return ONLY JSON: {"claims": [{"line": 1, "claim": "...", "kind": "...", "query": "..."}]}\n\n'
        f"TITLE: {title}\n\nSCRIPT:\n{numbered}"
    )
    claims = []
    for item in raw.get("claims") or []:
        if not isinstance(item, dict):
            continue
        try:
            line = int(item.get("line")) - 1
        except (TypeError, ValueError):
            continue
        claim = " ".join(str(item.get("claim") or "").split())
        if 0 <= line < len(lines) and claim:
            claims.append({"id": len(claims) + 1, "line": line, "claim": claim,
                           "kind": str(item.get("kind") or "finding").lower(),
                           "query": " ".join(str(item.get("query") or "").split())[:80]})
        if len(claims) >= limit:
            break
    return claims


def _verify(lines: list[str], title: str, claims: list[dict], evidence: dict[int, str],
            speculative: bool) -> dict:
    from .genre_topics import _script_json

    numbered = "\n".join(f"{i + 1}. {l}" for i, l in enumerate(lines))
    blocks = []
    for c in claims:
        ev = evidence.get(c["id"]) or "(no evidence found)"
        blocks.append(f"CLAIM {c['id']} (line {c['line'] + 1}, {c['kind']}): {c['claim']}\nEVIDENCE:\n{ev}")
    future_rule = (
        "- This is a future-science channel: a prediction ('could', 'might', 'by 2045') is fine when it is "
        "clearly framed as a possibility (verdict speculation_ok). A prediction stated as certain fact is "
        "speculation_unframed: reword it as a possibility, keeping the year. Any PRESENT-DAY fact inside "
        "a prediction must still be true.\n" if speculative else
        "- A prediction stated as certain fact is speculation_unframed: reword it as a possibility.\n"
    )
    prompt = (
        "You are a strict but fair fact checker for a narrated video script. Judge every CLAIM only "
        "against its EVIDENCE (Wikipedia extracts).\n"
        "Verdicts: supported | wrong (the evidence contradicts it) | unsupported (the evidence is clearly "
        "about the same subject but does not say it) | unchecked (no evidence, or the evidence is about "
        "something else) | speculation_ok | speculation_unframed.\n"
        "Fixes, only for wrong, unsupported and speculation_unframed claims:\n"
        "- wrong: rewrite the line to what the evidence says (you may use the evidence's numbers and names).\n"
        "- unsupported: hedge it ('scientists think', 'reportedly', 'may') or drop just that detail.\n"
        "- remove a line only when the whole line is the false claim and cannot be fixed; never line 1.\n"
        "- unchecked and supported claims: change nothing.\n"
        + future_rule +
        "- Never add a fact, number, name or place that is in neither the line nor the evidence. Keep the "
        "line's length, tone and spoken style; change as few words as possible.\n"
        'Return ONLY JSON: {"claims": [{"id": 1, "verdict": "...", "note": "under 20 words"}], '
        '"revisions": [{"line": n, "action": "rewrite|hedge|remove", "text": "the full new line", '
        '"claim_ids": [1]}]}\n\n'
        f"TITLE: {title}\n\nSCRIPT:\n{numbered}\n\n" + "\n\n".join(blocks)
    )
    return _script_json(prompt)


# ---------------------------------------------------------------- guard ---

def _safe(old: str, new: str, allowed_text: str, others: list[str]) -> str | None:
    """Why the revision would add a fact (or drop an unrelated one), or None when it is safe."""
    from .repetition import _hedged, names, numbers

    if not new or len(new.split()) < 3:
        return "empty"
    if _hedged(old) and not _hedged(new):
        return "turns a possibility into a stated fact"
    added = numbers(new) - numbers(old) - numbers(allowed_text)
    if added:
        return f"adds number(s) {sorted(added)} not in the line or its evidence"
    low = (old + " " + allowed_text).lower()
    new_names = [n for n in names(new) if n.lower() not in low]
    if new_names:
        return f"adds name(s) {new_names} not in the line or its evidence"
    return None


def check(lines: list[str], title: str, channel=None, long_form: bool = False, source=None,
          use_ai: bool = True) -> tuple[list[str], dict]:
    """(checked lines, report). Never raises; report["verdict"] says what happened.

    report: verdict (pass|fixed|no_evidence|no_claims|error|skipped), claims [{id, line, claim,
    kind, query, verdict, note, evidence}], changes [{line, action, before, after, claim_ids}],
    refused [...], notes [...], ai_calls, kept_from (index of the input line of each output line).
    """
    lines = [" ".join(str(l or "").split()) for l in lines]
    report: dict = {"verdict": "skipped", "claims": [], "changes": [], "refused": [], "notes": [],
                    "ai_calls": 0, "kept_from": list(range(len(lines)))}
    if not use_ai or not lines:
        return lines, report
    try:
        report["ai_calls"] += 1
        claims = extract_claims(lines, title, channel, long_form)
    except Exception as exc:
        report["verdict"], report["notes"] = "error", [f"claim extraction failed: {str(exc)[:200]}"]
        print(f"[fact_check] {report['notes'][0]}")
        return lines, report
    report["claims"] = claims
    if not claims:
        report["verdict"] = "no_claims"
        return lines, report

    evidence, notes = gather_evidence(claims, source)
    report["notes"] += notes
    for c in claims:
        c["evidence"] = (evidence.get(c["id"]) or "")[:900]
    speculative = is_speculative(channel)
    if not evidence and not any(c["kind"] == "speculation" for c in claims):
        report["verdict"] = "no_evidence"
        report["notes"].append("no evidence could be fetched; script kept unchanged")
        print("[fact_check] no evidence could be fetched; script kept unchanged")
        return lines, report

    try:
        report["ai_calls"] += 1
        raw = _verify(lines, title, claims, evidence, speculative)
    except Exception as exc:
        report["verdict"] = "error"
        report["notes"].append(f"verify call failed: {str(exc)[:200]}")
        print(f"[fact_check] verify call failed: {exc}")
        return lines, report

    by_id = {c["id"]: c for c in claims}
    for item in raw.get("claims") or []:
        if isinstance(item, dict):
            try:
                c = by_id.get(int(item.get("id")))
            except (TypeError, ValueError):
                c = None
            if c is not None:
                c["verdict"] = str(item.get("verdict") or "unchecked").lower()
                c["note"] = str(item.get("note") or "")[:200]
    for c in claims:
        c.setdefault("verdict", "unchecked")
        if c["id"] not in evidence and not c["verdict"].startswith("speculation"):
            c["verdict"] = "unchecked"      # nothing to judge it by: never changed
    bad = {c["id"] for c in claims if c["verdict"] in {"wrong", "unsupported", "speculation_unframed"}}

    removed: set[int] = set()
    max_removals = max(1, len(lines) // 8)
    for rev in raw.get("revisions") or []:
        if not isinstance(rev, dict):
            continue
        try:
            i = int(rev.get("line")) - 1
        except (TypeError, ValueError):
            continue
        if not (0 <= i < len(lines)) or i in removed:
            continue
        ids = [int(x) for x in rev.get("claim_ids") or [] if str(x).isdigit()]
        ids = [x for x in ids if x in by_id] or [c["id"] for c in claims if c["line"] == i]
        if not any(x in bad for x in ids):
            report["refused"].append({"line": i, "why": "no wrong/unsupported claim on this line"})
            continue
        action = str(rev.get("action") or "rewrite").lower()
        if action == "remove":
            if i == 0 or len(removed) >= max_removals:
                report["refused"].append({"line": i, "why": "removal not allowed (hook line or limit)"})
                continue
            removed.add(i)
            report["changes"].append({"line": i, "action": "remove", "before": lines[i], "after": "",
                                      "claim_ids": ids})
            continue
        text = " ".join(str(rev.get("text") or "").split())
        allowed = " ".join(evidence.get(x, "") for x in ids) + " " + title
        others = [l for j, l in enumerate(lines) if j != i]
        why = _safe(lines[i], text, allowed, others)
        if why:
            report["refused"].append({"line": i, "text": text, "why": why})
            continue
        if text != lines[i]:
            report["changes"].append({"line": i, "action": action, "before": lines[i], "after": text,
                                      "claim_ids": ids})
            lines[i] = text

    report["kept_from"] = [j for j in range(len(lines)) if j not in removed]
    out = [l for j, l in enumerate(lines) if j not in removed]
    report["verdict"] = "fixed" if report["changes"] else "pass"
    unchecked = sum(1 for c in claims if c["verdict"] == "unchecked")
    if unchecked:
        report["notes"].append(f"{unchecked} claim(s) could not be checked (no matching evidence)")
    return out, report


# --------------------------------------------------------------- summary --

def summary(db_path=None, limit: int = 10) -> list[dict]:
    """Latest fact checks, newest first: [{created_at, channel_id, topic_key, title, content_type,
    verdict, claims, changes, notes, counts}] for the dashboard."""
    from .script_review import rows

    out = []
    for row in rows(db_path, limit):
        claims = row["claims"]
        counts: dict[str, int] = {}
        for c in claims:
            counts[c.get("verdict", "unchecked")] = counts.get(c.get("verdict", "unchecked"), 0) + 1
        out.append({
            "created_at": row["created_at"], "channel_id": row["channel_id"], "topic_key": row["topic_key"],
            "title": row["title"], "content_type": row["content_type"], "verdict": row["fact_verdict"],
            "claims": claims, "changes": row["fact_changes"], "notes": row["fact_notes"], "counts": counts,
        })
    return out
