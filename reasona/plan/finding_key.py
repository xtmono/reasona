"""Deterministic edit-invariant finding keys -- port of plan-ralf's
`tools/finding_key.py` (SKILL.md convergence policy A / H substrate).

The plan is re-edited every cycle, so a plan LINE NUMBER is not a stable
identity for "is this the same finding as last cycle". This module derives
the key `orchestrate.py` must use for recurrence/escalation, so key
normalisation is a deterministic process step instead of a per-cycle
re-derivation that could drift (drift => recurrence never matches =>
escalation policy A never fires => the loop oscillates to `max_cycles`).

Scope resolution (in order):
  1. the finding cites a REPO path (not the plan file)  -> scope `repo`,
     key = `<repo-relative path>:<symbol>` when the ref names one (stable
     across plan edits AND across the line moving under an unrelated
     merge -- a symbol survives both, a line number neither). A repo ref
     that carries a LINE instead falls back to `<path>|<signature>`
     (`covered_by_escalated`/`unstamp_key` treat it exactly like scope 4's
     key -- see `make_key()`'s own docstring for why the fallback trades
     away reword-resistance rather than edit-invariance)
  2. the finding cites a plan line INSIDE a `## PR <n>:` section -> scope
     `pr`, key = `PR-<n>|<signature>`
  3. the finding cites a plan line inside `## Open decisions (human)`
     and names the entries it is about -> scope `decision`, key =
     `decision|<key>+<key>`. The named keys are the identity; the wording
     is not, because a reviewer restates the same operator choice
     differently every cycle.
  4. the finding cites a plan line OUTSIDE every PR section -> scope
     `plan-level`, key = `plan-level|<signature>`

`<signature>` is a token signature of the description: lowercased, inline
code / file paths / `:line` refs / bare numbers / punctuation stripped,
stopwords dropped, deduped, sorted. Two reviewers rarely word a finding
identically, so recurrence is matched by Jaccard similarity over the token
set (default threshold 0.5), never raw string equality.

Two limits, both deliberate:

  * Compute the key at MERGE time, before DEV_FIX edits the plan -- a plan
    `:line` is resolved against the file as it is on disk NOW.
  * Token matching is monolingual -- a Korean finding and its English
    restatement share no tokens (Jaccard 0.0). Recurrence is therefore
    matched *per reviewer*, which is the case the escalation policy
    actually needs.
"""

from __future__ import annotations

import json
import os
import re

from reasona import open_decisions
from reasona.plan.parse_plan import parse

# Deliberately small: dropping too much collapses distinct findings onto
# one key (a false recurrence would escalate prematurely). `pr`, `items`
# and `tests` earn their place on the opposite ground: they name the plan
# format's own sections, so they sit in nearly every plan finding and
# separate none of them. Measured on `target-repo` plan 59, `pr`
# appeared in 12 of 15 signature keys and `items` in 8, inflating Jaccard
# between findings that shared nothing else.
_STOP = {
    "the", "and", "for", "that", "this", "with", "not", "but", "are", "was",
    "has", "have", "its", "it's", "from", "into", "onto", "than", "then",
    "which", "when", "where", "what", "must", "should", "would", "could",
    "add", "fix", "use", "via", "per", "any", "all", "one", "two",
    "pr", "items", "tests",
    "은", "는", "이", "가", "을", "를", "의", "에", "에서", "으로", "로",
    "하고", "하는", "한다", "된다", "있다", "없다", "것", "수", "및", "또는",
}
_CODE = re.compile(r"`[^`]*`")
# The trailing `:<line>` OR `:<symbol>` a reviewer's prose citation carries
# (`src/a.rs:142` or `src/a.rs:parse_header`) -- both must leave the
# description the same way, or a repo key built on the symbol (`make_key()`
# below) would still shift `plan-level|`/`PR-<n>|` signatures every time a
# reviewer's own wording happens to spell the file+symbol out. The suffix is
# `\S+`, the SAME symbol token `_REF` accepts, because anything narrower
# splits the citation mid-symbol and leaves the tail behind as a token: a
# dotted `Config.load` left `load`, and a Rust generic `foo::<Config>` left
# `config`, so rewording one valid symbol form into another moved a
# persisted signature. Whitespace is what ends it, so a colon followed by a
# SPACE (ordinary sentence punctuation after a path) still consumes the
# path alone and never reaches into the sentence after it.
_PATH = re.compile(r"[\w./-]+\.(?:rs|md|ya?ml|toml|json|py|sh|jq)(?::\S+)?")
_LINEREF = re.compile(r":\d+(?:-\d+)?")
_NUM = re.compile(r"\d+")
_PUNCT = re.compile(r"[^\w가-힣]+")
# `<path>:<line>` or `<path>:<symbol>` -- the FIRST CHARACTER after the
# colon decides which, and nothing after it does: a digit opens a line
# (`142`, the range `142-150` `_LINEREF` already spells, and a citation
# that kept the punctuation it sat next to, `142,` / `142)`), anything
# else opens a symbol (`parse_header`, a Rust `Type::method` whose
# embedded `::` is itself non-whitespace, `L142`). Requiring the WHOLE
# remainder to be digits instead is what let a range reach the `symbol`
# branch and mint a repo key out of line numbers -- `<path>:142-150` --
# with no `fallback` flag, so `append_cycle()` reported no substitution
# and the next cycle's re-cite at `:150-158` recurred against nothing.
# `int(m.group("line"))` reads the START line, which is what
# `_pr_index_for_line()`/`_decision_keys_for_line()` want from a range.
# A bare path with no colon at all matches with both groups `None`,
# exactly as before this ref shape existed.
_REF = re.compile(r"^(?P<path>[^\s:]+)(?::(?:(?P<line>\d+)\S*|(?P<symbol>\S+)))?$")

# Korean josa / verb endings. Without stripping these, `섹션이` and `섹션은`
# are different tokens and two identically-meant Korean findings score
# ~0.5 Jaccard (right at the threshold) -- a slight rewording would then
# miss the recurrence. A particle attaches to an identifier just as readily
# as to a Hangul word, so stripping is not restricted to all-Hangul tokens:
# `items에` and `items의` would otherwise never match each other, nor the
# bare `items`.
_KO_SUFFIX = (
    "에서는", "으로는", "이라는", "않는다", "습니다", "합니다", "된다는",
    "에서", "에게", "으로", "부터", "까지", "보다", "처럼", "같이", "마다",
    "이나", "라도", "조차", "밖에", "이며", "하는", "되는", "하고", "되고",
    "하며", "되며", "하지", "되지", "한다", "된다", "했다", "됐다", "이다",
    "있다", "없다", "이고", "만이", "만을", "만은",
    "은", "는", "이", "가", "을", "를", "의", "에", "와", "과", "도", "만",
    "로", "고", "며", "한", "된", "뿐", "별",
)


def _ko_stem(tok: str) -> str:
    """Strip one trailing particle, leaving at least two characters.

    The length floor is what keeps a short word whose tail merely looks
    like a particle (`구별`) whole, and it is also why a pure-ASCII token
    is safe here: no suffix in `_KO_SUFFIX` can end one.
    """
    for suf in _KO_SUFFIX:  # longest-first (tuple is ordered that way)
        if tok.endswith(suf) and len(tok) - len(suf) >= 2:
            return tok[: -len(suf)]
    return tok


def tokens(desc: str) -> list[str]:
    d = desc.lower()
    d = _CODE.sub(" ", d)
    d = _PATH.sub(" ", d)
    d = _LINEREF.sub(" ", d)
    d = _NUM.sub(" ", d)
    d = _PUNCT.sub(" ", d)
    out = set()
    for t in d.split():
        t = _ko_stem(t)
        if len(t) > 1 and t not in _STOP:
            out.add(t)
    return sorted(out)


def signature(toks: list[str], cap: int = 10) -> str:
    return "-".join(toks[:cap]) or "empty"


#: Scope 3's key prefix. The keys that follow it ARE the identity, so this
#: scope matches by key set rather than by token similarity.
_DECISION_PREFIX = "decision|"


def _decision_keys_for_line(plan: str, line: int, desc: str) -> tuple[str, ...]:
    try:
        text = open(plan, encoding="utf-8").read()
    except OSError:
        return ()
    return open_decisions.decision_keys_cited(text, line, desc)


def _decision_keys_of(key: str) -> set[str]:
    """The keys a `decision|` key names; empty for every other scope."""
    if not key.startswith(_DECISION_PREFIX):
        return set()
    return set(key[len(_DECISION_PREFIX):].split("+"))


def covered_by_escalated(key: str, escalated: set[str]) -> bool:
    """Is this finding already escalated?

    Exact equality for every scope whose key is a token signature, plus one
    rule for `decision` scope: a finding naming a SUBSET of an escalated
    entry's keys asks for nothing new, so it is covered. A finding that
    names a key outside the escalated set is not -- it carries something
    the human has not seen."""
    if key in escalated:
        return True
    mine = _decision_keys_of(key)
    if not mine:
        return False
    return any(mine <= _decision_keys_of(e) for e in escalated)


def _pr_index_for_line(plan: str, line: int) -> str | None:
    d = parse(plan)
    if not d.get("has_manifest"):
        return None
    for u in d.get("pr_units") or []:
        sl = u.get("section_lines")
        if sl and sl[0] <= line <= sl[1]:
            return u["pr_index"]
    return None


#: The current key shape. Every store that persists a key across process
#: lifetimes (a plan's `[sig: ...]` tag, `state.escalated_keys`, a
#: `cycles.jsonl` record) stamps it with this value so a reader can tell a
#: key THIS release built from one an earlier release did -- the two are
#: strings this release can no longer produce (a repo key's `:line` ->
#: `:symbol`, `tokens()`'s own `_PATH` extension), so comparing them by
#: equality would silently match nothing while looking as though it still
#: worked. Bump this whenever `make_key()`/`tokens()` change what string
#: they produce for an existing input.
KEY_SCHEMA = "k1"


def stamp_key(key: str) -> str:
    """Frame `key` for a store that outlives this process: two fields
    separated by a single SPACE, `<KEY_SCHEMA> <key>`. The space is a total
    split, never a guess -- no key this project builds can contain one (a
    ref's path is matched by a whitespace-free character class, a signature
    is `-`-joined tokens taken from a whitespace split), unlike a `|`
    separator, which the repo-scope fallback below already uses INSIDE a
    key (`<path>|<signature>`)."""
    return f"{KEY_SCHEMA} {key}"


def unstamp_key(value: str) -> str | None:
    """The one reader of `stamp_key()`'s frame: split `value` once on the
    FIRST space and return the second field when the first equals the
    current `KEY_SCHEMA`, else `None` -- a foreign schema id, or a
    single-field value with no space at all, which is what every key
    written before this schema existed looks like. Splitting on the FIRST
    space (not `KEY_SCHEMA`-length) leaves the rest of the key intact
    however many `|` it carries of its own.

    A stamp is exactly TWO whitespace-free fields, so an empty or
    whitespace-carrying second field is malformed, not a valid key --
    `stamp_key()` can never build one (a ref's path is whitespace-free by
    construction, a signature is `-`-joined tokens taken from a whitespace
    split), so it can never equal a key `make_key()` produces. Returning it
    anyway looks usable to a caller that only checks `is not None`, which
    silently drops the escalation the caller believes it inherited."""
    schema, sep, key = (value or "").partition(" ")
    if not sep or schema != KEY_SCHEMA:
        return None
    if not key or any(c.isspace() for c in key):
        return None
    return key


def make_key(plan: str, ref: str | None, desc: str) -> dict:
    """`{"scope", "key", "tokens", "pr_index"?, "fallback"?}`.

    `fallback=True` marks a repo-scope key built WITHOUT a symbol -- the ref
    carried a line instead (`<path>|<signature>`, scope 1's fallback). The
    caller (`append_cycle()`) is the one that turns this into a warning: a
    fallback key keeps findings in one file apart but loses edit-invariance,
    the property scope 1 exists for, so it is worth flagging even though the
    run is never blocked on it."""
    toks = tokens(desc)
    plan_abs = os.path.abspath(plan)
    path, line, symbol = None, None, None
    if ref:
        m = _REF.match(ref.strip())
        if m:
            path = m.group("path")
            line = int(m.group("line")) if m.group("line") else None
            symbol = m.group("symbol")

    if path:
        same_plan = os.path.abspath(path) == plan_abs or os.path.basename(path) == os.path.basename(plan_abs)
        if not same_plan:
            if symbol:
                key = f"{path}:{symbol}"
            elif line:
                key = f"{path}|{signature(toks)}"
                return {"scope": "repo", "key": key, "tokens": toks, "fallback": True}
            else:
                key = path
            return {"scope": "repo", "key": key, "tokens": toks}

    if line is not None:
        idx = _pr_index_for_line(plan_abs, line)
        if idx is not None:
            return {"scope": "pr", "pr_index": idx, "key": f"PR-{idx}|{signature(toks)}", "tokens": toks}
        cited = _decision_keys_for_line(plan_abs, line, desc)
        if cited:
            return {"scope": "decision", "decision_keys": list(cited), "key": _DECISION_PREFIX + "+".join(cited), "tokens": toks}
    return {"scope": "plan-level", "key": f"plan-level|{signature(toks)}", "tokens": toks}


def jaccard(a: list[str], b: list[str]) -> float:
    sa, sb = set(a), set(b)
    if not sa and not sb:
        return 1.0
    if not sa or not sb:
        return 0.0
    return len(sa & sb) / len(sa | sb)


_PR_KEY = re.compile(r"^PR-\d+\|")


def _scope_of(key: str) -> str:
    """A LAST-RESORT reader for a `cycles.jsonl` blocking record with no
    `scope` field of its own (a hand-assembled fixture, never one
    `append_cycle()` wrote) -- `make_key()`'s scope is the one source of
    truth everywhere else. The repo-scope fallback key (`<path>|<signature>`)
    is not disjoint from `PR-<n>|<signature>` when `path` itself starts with
    `PR-` (`PR-2.md|...`), so the `pr` prefix requires digits before the
    `|`, never a bare `PR-` string match."""
    if key.startswith(_DECISION_PREFIX):
        return "decision"
    if key.startswith("plan-level|"):
        return "plan-level"
    if _PR_KEY.match(key):
        return "pr"
    return "repo"


def codedepth(cycles: str, min_share: float = 0.5, consecutive: int = 2) -> dict:
    """Detect the code-detail treadmill -- the non-convergence mode that
    recurrence structurally cannot see.

    Failure shape: every cycle's BLOCKING is *new* code-level findings. The
    dev fixes them, which makes the reviewer read adjacent code and raise
    DIFFERENT new ones. No key ever repeats, so `recur` never escalates and
    the loop runs to `max_cycles`.

    A review cycle is "code-drilling" when its BLOCKING is dominated
    (>= min_share) by repo-scoped findings AND most of those keys were
    never raised before (a fresh drill, not a re-raise). Cycle 0 is
    EXEMPT -- the from-scratch plan-vs-code reconcile belongs there.
    `boundary_reached` = the current trailing streak of drilling cycles
    (>= 1) hits `consecutive`.
    """
    recs = []
    if os.path.isfile(cycles):
        for ln in open(cycles, encoding="utf-8"):
            ln = ln.strip()
            if not ln:
                continue
            try:
                rec = json.loads(ln)
            except json.JSONDecodeError:
                continue
            if rec.get("phase") == "review":
                recs.append(rec)
    recs.sort(key=lambda r: r.get("cycle", 0))

    seen_repo: set[str] = set()
    per_cycle, streak, boundary_cycle = [], 0, None
    for rec in recs:
        cyc = rec.get("cycle", 0)
        # A record from a foreign (or absent, pre-stamp) schema carries keys
        # this release did not build -- a stale repo key can no longer equal
        # a fresh one, so treating it as "seen" would silently under-count
        # `new_repo` for a real drill. Dropping the record outright (instead
        # of forcing it non-drilling) would let two CURRENT-schema cycles on
        # either side of it look adjacent, falsely completing a streak the
        # schema mismatch should have broken -- so it stays in the sequence
        # as a STREAK BARRIER: never drilling itself, but never invisible
        # either. `audit_cycles()` reports the count for an operator.
        stale = rec.get("key_schema") != KEY_SCHEMA
        bl = [] if stale else [b for b in (rec.get("blocking") or []) if b.get("key")]
        repo_keys = [b["key"] for b in bl if (b.get("scope") or _scope_of(b["key"])) == "repo"]
        new_repo = [k for k in repo_keys if k not in seen_repo]
        share = (len(repo_keys) / len(bl)) if bl else 0.0
        mostly_new = bool(repo_keys) and (len(new_repo) / len(repo_keys)) >= 0.5
        drilling = (not stale) and bool(bl) and cyc >= 1 and share >= min_share and mostly_new
        streak = streak + 1 if drilling else 0
        if boundary_cycle is None and streak >= consecutive:
            boundary_cycle = cyc
        per_cycle.append(
            {
                "cycle": cyc, "blocking": len(bl), "repo_blocking": len(repo_keys),
                "new_repo": len(new_repo), "repo_share": round(share, 2), "drilling": drilling,
                "stale_schema": stale,
            }
        )
        seen_repo.update(repo_keys)

    return {
        "per_cycle": per_cycle,
        "consecutive_drilling": streak,
        "boundary_reached": streak >= consecutive,
        "boundary_first_hit_cycle": boundary_cycle,
        "min_share": min_share,
        "consecutive": consecutive,
    }


def recur(
    plan: str, cycles: str, ref: str | None, desc: str, thr: float = 0.5,
    *, current: tuple[int, str] | None = None,
) -> dict:
    """How many earlier cycles logged a finding like this one.

    `current` is the `(cycle, phase)` record the finding itself comes from.
    Callers log a cycle before asking about it, so without skipping that
    record every finding matches itself and escalates on first sight
    (plan 07, 2026-09-15: 40 of 41). A record of the other phase with the
    same number stays a prior record -- that is final<->reviewer
    oscillation.
    """
    cur = make_key(plan, ref, desc)
    matches = []
    if os.path.isfile(cycles):
        for ln in open(cycles, encoding="utf-8"):
            ln = ln.strip()
            if not ln:
                continue
            try:
                rec = json.loads(ln)
            except json.JSONDecodeError:
                continue
            # A record from a foreign (or absent) schema carries keys this
            # release cannot reproduce -- comparing them by equality would
            # never match, so the reset here is to make that record
            # invisible rather than let it silently fail every comparison.
            if rec.get("key_schema") != KEY_SCHEMA:
                continue
            if current is not None and (rec.get("cycle"), rec.get("phase")) == current:
                continue
            for b in rec.get("blocking") or []:
                k = b.get("key", "")
                if (b.get("scope") or _scope_of(k)) != cur["scope"]:
                    continue
                if cur["scope"] in ("repo", "decision"):
                    # Both identify a finding by something the reviewer
                    # cannot reword: a repo path, or the decision entries
                    # the finding is about.
                    if covered_by_escalated(cur["key"], {k}):
                        matches.append({"cycle": rec.get("cycle"), "phase": rec.get("phase"), "key": k, "jaccard": 1.0})
                    continue
                if cur["scope"] == "pr" and k.split("|", 1)[0] != cur["key"].split("|", 1)[0]:
                    continue
                prior = b.get("tokens") or tokens(b.get("desc", ""))
                j = jaccard(cur["tokens"], prior)
                if j >= thr:
                    matches.append({"cycle": rec.get("cycle"), "phase": rec.get("phase"), "key": k, "jaccard": round(j, 3)})
    cycles_seen = {m["cycle"] for m in matches}
    return {
        **cur, "recurrence": len(cycles_seen), "matched_cycles": sorted(cycles_seen),
        "matches": matches, "threshold": thr, "escalate_candidate": len(cycles_seen) >= 1,
    }


def append_cycle(
    plan: str, cycles: str, cycle: int, phase: str, verdict: str, findings: list[dict],
    *, reviewers_answered: int | None = None, reviewers_configured: int | None = None,
) -> dict:
    """Write ONE `cycles.jsonl` line, computing every key and token list here.

    The caller passes `{ref?, desc, reviewer?}` and this function derives
    `key`/`tokens`/`scope`/`pr_index` -- never accept those fields
    pre-assembled from a caller. plan-ralf's own rationale.md measured this:
    across 22 hand-assembled runs / 377 findings, `tokens` was missing on
    4.2% of records (one run lost all 5) -- a SILENT failure, since `recur`
    matches by Jaccard over `tokens`, so a record without them can never
    match: recurrence never fires and the finding is re-fixed every cycle
    until `max_cycles` with nothing erroring.

    `reviewers_answered`/`reviewers_configured`, when both given, are
    recorded on the line verbatim -- `orchestrate.review_all()`/
    `final_review()`'s own record of how many of the resolved reviewer set
    actually produced a readable RESULT block THIS cycle
    (docs/plans/01-1-model-spec-parser.md PR 6: "mark the cycle's own
    record with the reviewer set that actually answered"). Omitted by
    default so callers with no reviewer-set concept (bare test fixtures,
    hand-assembled records) don't have to pass a meaningless 1/1.
    """
    out = []
    fallback_descs = []
    for f in findings:
        k = make_key(plan, f.get("ref"), f.get("desc", ""))
        rec = {"key": k["key"], "tokens": k["tokens"], "scope": k["scope"], "desc": f.get("desc", "")}
        if k.get("pr_index"):
            rec["pr_index"] = k["pr_index"]
        for opt in ("reviewer", "ref"):
            if f.get(opt) is not None:
                rec[opt] = f[opt]
        out.append(rec)
        if k.get("fallback"):
            fallback_descs.append(rec["desc"][:60])

    line = {"cycle": cycle, "phase": phase, "verdict": verdict, "blocking": out, "key_schema": KEY_SCHEMA}
    if reviewers_answered is not None and reviewers_configured is not None:
        line["reviewers_answered"] = reviewers_answered
        line["reviewers_configured"] = reviewers_configured
    os.makedirs(os.path.dirname(os.path.abspath(cycles)) or ".", exist_ok=True)
    with open(cycles, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(line, ensure_ascii=False) + "\n")

    unkeyable = [r["desc"][:60] for r in out if not r["tokens"]]
    res = {"appended": len(out), "cycles": cycles, "keys": [r["key"] for r in out]}
    # One channel for both substitutions this function can make on a
    # finding's behalf -- `review_all()`/`final_review()`'s only two callers
    # already extend their own `warnings` with whatever comes back here, and
    # both flow into `run()`'s `run_warnings`, so either message reaches the
    # operator as a `WARNING:` line in the converged-run report.
    warnings = []
    if unkeyable:
        res["unkeyable"] = unkeyable
        warnings.append(
            "these findings tokenize to nothing and can never match in `recur` -- "
            "give each a longer, more specific desc so recurrence can fire"
        )
    if fallback_descs:
        res["repo_key_fallback"] = fallback_descs
        warnings.append(
            "these repo-scope findings carry a line instead of a symbol, so their key falls back to "
            "`<path>|<signature>` and loses edit-invariance -- ask the reviewer to cite the symbol "
            "instead: " + "; ".join(fallback_descs)
        )
    if warnings:
        res["warnings"] = warnings
    return res


def audit_cycles(cycles: str) -> dict:
    """Report records that cannot participate in recurrence matching."""
    total = bad_json = stale_schema = 0
    missing_tokens: list[str] = []
    missing_key: list[str] = []
    try:
        with open(cycles, encoding="utf-8") as fh:
            for ln in fh:
                ln = ln.strip()
                if not ln:
                    continue
                try:
                    d = json.loads(ln)
                except ValueError:
                    bad_json += 1
                    continue
                # A record `recur()`/`codedepth()` skip outright -- counted
                # here rather than silently invisible, so an operator reading
                # this report sees exactly how much recurrence history an
                # in-place upgrade reset.
                if d.get("key_schema") != KEY_SCHEMA:
                    stale_schema += 1
                for b in d.get("blocking") or []:
                    total += 1
                    if not isinstance(b, dict):
                        continue
                    if not b.get("key"):
                        missing_key.append(b.get("desc", "")[:60])
                    if not b.get("tokens"):
                        missing_tokens.append(b.get("key") or b.get("desc", "")[:60])
    except OSError as e:
        return {"verdict": "SKIP", "reason": str(e)}
    return {
        "verdict": "CLEAN" if not (missing_tokens or missing_key or bad_json) else "DEGRADED",
        "findings": total, "bad_json_lines": bad_json, "stale_schema": stale_schema,
        "missing_key": missing_key, "missing_tokens": missing_tokens,
    }
