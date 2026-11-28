"""
Scores an agent's code review against the planted bugs in a task.

Recall (the original metric)
  For each planted bug, check whether any of its keywords appear in the
  normalised (lower-cased, whitespace-collapsed) review text.

      score = (bugs caught) / (total bugs)

  Keywords are matched on word / phrase boundaries, not as raw substrings, so
  ``EX`` no longer matches "context", ``any`` no longer matches "company" or
  "anyway" and ``100`` no longer matches "1000". A boundary is only enforced on
  a side of the keyword that starts / ends with a letter, digit or underscore,
  so punctuation-heavy keywords such as ``.catch()``, ``rows[0]`` or
  ``>= RATE_LIMIT`` still work. Common English inflections are allowed after a
  keyword that ends in a letter ("revoke" matches "revoked", "expire" matches
  "expiring", "lock" matches "locking"). camelCase identifiers are *not*
  split: "cacheKey" does not match ``cache key`` (splitting them was tried and
  produced as many false matches as it fixed).

Precision (new)
  Reviews are asked (by skill.md) to emit findings as ``[SEVERITY: …]``
  blocks. Each block is checked against the planted bugs' keywords:

      matched finding   — mentions at least one planted bug
      spurious finding  — mentions none (a false-positive proxy)
      finding_precision = matched / total findings      (None if no findings)

  Bug-free control tasks (``"bugs": []``, see dataset v2) have no recall; their
  ``score`` is 1.0 if the review raises no findings and follows the output
  format (tagged findings or "No issues found"), otherwise 0.0. Aggregators
  report them separately as ``clean_pass_rate`` — they never enter the recall
  mean.

Limitations: keyword matching is still a proxy. A review that mentions a
keyword while explaining why something is fine still counts as "caught", and
generic keywords (``catch``, ``null``) match many reviews. Precision is only
measured for reviews that use the ``[SEVERITY: …]`` format.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from functools import lru_cache


@dataclass
class BugResult:
    bug_id: str
    bug_key: str
    category: str
    caught: bool
    matched_keyword: str | None  # first keyword that triggered a hit


@dataclass
class ScoreResult:
    score: float                       # 0.0 – 1.0 (recall; clean-pass for clean tasks)
    caught: list[BugResult] = field(default_factory=list)
    missed: list[BugResult] = field(default_factory=list)
    is_clean: bool = False             # task has no planted bugs
    n_findings: int = 0                # [SEVERITY: …] blocks in the review
    n_matched_findings: int = 0        # findings mentioning >= 1 planted bug
    format_ok: bool = False            # tagged findings or "No issues found"

    @property
    def n_bugs(self) -> int:
        return len(self.caught) + len(self.missed)

    @property
    def n_caught(self) -> int:
        return len(self.caught)

    @property
    def n_spurious_findings(self) -> int:
        return self.n_findings - self.n_matched_findings

    @property
    def finding_precision(self) -> float | None:
        if self.n_findings == 0:
            return None
        return self.n_matched_findings / self.n_findings

    def by_category(self) -> dict[str, dict]:
        """Return per-category catch rates for diagnostics."""
        cats: dict[str, dict[str, int]] = {}
        for r in self.caught + self.missed:
            c = cats.setdefault(r.category, {"caught": 0, "total": 0})
            c["total"] += 1
            if r.caught:
                c["caught"] += 1
        return {
            cat: {"caught": v["caught"], "total": v["total"],
                  "rate": v["caught"] / v["total"]}
            for cat, v in cats.items()
        }


# ─── matching ────────────────────────────────────────────────────────────────

_WORD_CHAR = re.compile(r"[a-z0-9_]")
# inflections allowed after a keyword ending in a letter: revoke→revoked,
# lock→locking, prefix→prefixes, swallow→swallowed …
_INFLECTION = r"(?:s|es|d|ed|ing|er|ers)?"
_SEVERITY_TAG = re.compile(r"\[\s*severity\s*:", re.IGNORECASE)
_NO_ISSUES = re.compile(r"\bno issues found\b", re.IGNORECASE)
# a finding block is capped so a trailing summary isn't attributed to it
_MAX_FINDING_CHARS = 800


def _normalise(text: str) -> str:
    """Lowercase and collapse whitespace."""
    return re.sub(r"\s+", " ", text.lower()).strip()


@lru_cache(maxsize=4096)
def keyword_pattern(keyword: str) -> re.Pattern[str]:
    """Compile a boundary-aware regex for one keyword (matched on normalised text)."""
    norm = _normalise(keyword)
    if not norm:
        raise ValueError("empty keyword")
    left = r"(?<![a-z0-9_])" if _WORD_CHAR.match(norm[0]) else ""
    if norm.endswith("e") and len(norm) > 3:
        # expire → expires / expired / expiring; invalidate → invalidating
        body = re.escape(norm[:-1]).replace(r"\ ", " ") + r"(?:e(?:s|d|r|rs)?|ing)"
        right = r"(?![a-z0-9_])"
    elif norm[-1].isalpha():
        body = re.escape(norm).replace(r"\ ", " ")
        right = _INFLECTION + r"(?![a-z0-9_])"
    elif _WORD_CHAR.match(norm[-1]):
        body = re.escape(norm).replace(r"\ ", " ")
        right = r"(?![a-z0-9_])"
    else:
        body = re.escape(norm).replace(r"\ ", " ")
        right = ""
    return re.compile(left + body + right)


def keyword_in(keyword: str, normalised_text: str) -> bool:
    """True if `keyword` occurs in already-normalised text on word boundaries."""
    return keyword_pattern(keyword).search(normalised_text) is not None


def first_match(keywords: list[str], normalised_text: str) -> str | None:
    for kw in keywords:
        if keyword_in(kw, normalised_text):
            return kw
    return None


def split_findings(review: str) -> list[str]:
    """Return the normalised text of each ``[SEVERITY: …]`` finding block."""
    starts = [m.start() for m in _SEVERITY_TAG.finditer(review)]
    blocks = []
    for i, s in enumerate(starts):
        end = starts[i + 1] if i + 1 < len(starts) else len(review)
        blocks.append(_normalise(review[s:min(end, s + _MAX_FINDING_CHARS)]))
    return blocks


# ─── scoring ─────────────────────────────────────────────────────────────────

def score_review(review: str, task: dict) -> ScoreResult:
    """
    Args:
        review: The agent's free-text code review (any format).
        task:   A task dict from tasks.json, containing a "bugs" list
                (empty for bug-free control tasks).

    Returns:
        ScoreResult with score, per-bug results, precision counters and
        category breakdown.
    """
    norm = _normalise(review)
    results: list[BugResult] = []

    for bug in task["bugs"]:
        matched = first_match(bug["keywords"], norm)
        results.append(BugResult(
            bug_id=bug["id"],
            bug_key=bug["bug_key"],
            category=bug["category"],
            caught=matched is not None,
            matched_keyword=matched,
        ))

    findings = split_findings(review)
    planted_keywords = [kw for bug in task["bugs"] for kw in bug["keywords"]]
    n_matched = sum(1 for f in findings if first_match(planted_keywords, f) is not None)
    format_ok = bool(findings) or bool(_NO_ISSUES.search(review))

    caught = [r for r in results if r.caught]
    missed = [r for r in results if not r.caught]
    is_clean = not results
    if is_clean:
        score = 1.0 if (format_ok and not findings) else 0.0
    else:
        score = len(caught) / len(results)

    return ScoreResult(
        score=score, caught=caught, missed=missed, is_clean=is_clean,
        n_findings=len(findings), n_matched_findings=n_matched, format_ok=format_ok,
    )


def score_batch(reviews: list[str], tasks: list[dict]) -> list[ScoreResult]:
    """Score a list of (review, task) pairs in order."""
    assert len(reviews) == len(tasks)
    return [score_review(r, t) for r, t in zip(reviews, tasks)]


def aggregate(results: list[ScoreResult]) -> dict:
    """Summarise a batch of ScoreResults for epoch-level reporting.

    ``mean_score`` is recall over tasks with planted bugs only; bug-free
    control tasks are reported as ``clean_pass_rate``.
    """
    if not results:
        return {}
    buggy = [r for r in results if not r.is_clean]
    clean = [r for r in results if r.is_clean]
    scores = [r.score for r in buggy]
    total_bugs = sum(r.n_bugs for r in buggy)
    total_caught = sum(r.n_caught for r in buggy)
    n_findings = sum(r.n_findings for r in results)
    n_matched = sum(r.n_matched_findings for r in results)

    # category breakdown across all tasks
    cat_totals: dict[str, dict[str, int]] = {}
    for result in buggy:
        for cat, data in result.by_category().items():
            acc = cat_totals.setdefault(cat, {"caught": 0, "total": 0})
            acc["caught"] += data["caught"]
            acc["total"]  += data["total"]

    return {
        "mean_score": sum(scores) / len(scores) if scores else 0.0,
        "min_score":  min(scores) if scores else 0.0,
        "max_score":  max(scores) if scores else 0.0,
        "total_bugs":  total_bugs,
        "total_caught": total_caught,
        "overall_catch_rate": total_caught / total_bugs if total_bugs else 0.0,
        "n_clean_tasks": len(clean),
        "clean_pass_rate": (sum(r.score for r in clean) / len(clean)) if clean else None,
        "n_findings": n_findings,
        "n_spurious_findings": n_findings - n_matched,
        "finding_precision": (n_matched / n_findings) if n_findings else None,
        "by_category": {
            cat: {**v, "rate": v["caught"] / v["total"]}
            for cat, v in cat_totals.items()
        },
    }
