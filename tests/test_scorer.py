import pytest

from src.scorer import (_normalise, aggregate, keyword_in, score_review,
                        split_findings)


def _in(keyword: str, text: str) -> bool:
    return keyword_in(keyword, _normalise(text))


# ─── the false matches the old substring scorer produced ─────────────────────

@pytest.mark.parametrize("keyword,text", [
    ("EX", "this needs more context"),
    ("EX", "an exception is thrown"),
    ("any", "anyway, the company code looks fine"),
    ("ANY", "many callers"),
    ("100", "a 1000 ms delay"),
    ("100", "100ms timeout"),
    ("lock", "the try block"),
    ("null", "a nullable column"),
    ("429", "error 4290"),
    ("N+1", "n+10 requests"),
    ("Stripe", "see stripeService.ts"),
    ("loop", "the event loophole"),
])
def test_no_false_substring_matches(keyword, text):
    assert not _in(keyword, text)


@pytest.mark.parametrize("keyword,text", [
    ("EX", "redis.set(key, value) has no `EX` argument"),
    ("EX", "SET key value EX 300"),
    ("any", "parameter typed as any"),
    ("ANY", "WHERE id = ANY($1)"),
    ("100", "multiply by 100."),
    ("revoke", "the old token is never revoked"),
    ("expire", "entries never expiring"),
    ("invalidate", "is not invalidated after rotation"),
    ("lock", "no locking around the miss path"),
    ("prefix", "keys need prefixes"),
    (".catch()", "add a .catch() handler"),
    ("rows[0]", "rows[0].id may be undefined"),
    ("next()", "calls next() after res.send"),
    (">= RATE_LIMIT", "use count >= RATE_LIMIT"),
    ("N+1", "classic N+1 query"),
    ("JWT_SECRET", "JWT_SECRET is hardcoded"),
    ("SQL injection", "possible SQL\n   injection here"),   # whitespace collapsed
    ("null", "non-null assertion"),
    ("X-Forwarded-For", "trusts x-forwarded-for blindly"),
])
def test_true_matches_still_work(keyword, text):
    assert _in(keyword, text)


# ─── recall ──────────────────────────────────────────────────────────────────

def _task(*bugs):
    return {"id": "t", "bugs": [
        {"id": f"bug_{i}", "bug_key": key, "category": cat, "keywords": kws, "description": ""}
        for i, (key, cat, kws) in enumerate(bugs, 1)
    ]}


NO_TTL = ("no_ttl", "performance", ["TTL", "EX", "eviction"])
COLLISION = ("key_collision", "logic", ["key collision", "prefix"])


def test_recall_score_and_categories():
    res = score_review("Missing TTL on set. Also context matters.", _task(NO_TTL, COLLISION))
    assert res.score == 0.5
    assert [b.bug_key for b in res.caught] == ["no_ttl"]
    assert res.caught[0].matched_keyword == "TTL"
    assert res.by_category()["logic"] == {"caught": 0, "total": 1, "rate": 0.0}


def test_context_no_longer_counts_as_ex():
    res = score_review("Please add more context to the PR.", _task(NO_TTL))
    assert res.score == 0.0


# ─── precision ───────────────────────────────────────────────────────────────

REVIEW = """Intro text.

[SEVERITY: HIGH] Line 3 — No TTL on cache entries
Category: performance
Detail: entries never expire.

[SEVERITY: LOW] Line 9 — Variable naming
Category: style
Detail: rename x to count.
"""


def test_findings_are_split_and_classified():
    assert len(split_findings(REVIEW)) == 2
    res = score_review(REVIEW, _task(NO_TTL))
    assert res.n_findings == 2
    assert res.n_matched_findings == 1
    assert res.n_spurious_findings == 1
    assert res.finding_precision == 0.5
    assert res.format_ok


def test_precision_undefined_without_tagged_findings():
    res = score_review("Looks like a TTL problem.", _task(NO_TTL))
    assert res.n_findings == 0
    assert res.finding_precision is None
    assert not res.format_ok


def test_clean_task_passes_only_without_findings():
    clean = {"id": "c", "bugs": []}
    ok = score_review("No issues found.", clean)
    assert ok.is_clean and ok.score == 1.0 and ok.format_ok
    flagged = score_review(REVIEW, clean)
    assert flagged.score == 0.0 and flagged.n_spurious_findings == 2
    unformatted = score_review("I think this is fine.", clean)
    assert unformatted.score == 0.0


def test_aggregate_separates_clean_tasks():
    buggy = score_review(REVIEW, _task(NO_TTL))            # recall 1.0, precision 1/2
    clean_ok = score_review("No issues found.", {"id": "c", "bugs": []})
    clean_bad = score_review(REVIEW, {"id": "d", "bugs": []})
    agg = aggregate([buggy, clean_ok, clean_bad])
    assert agg["mean_score"] == 1.0                       # clean tasks never enter recall
    assert agg["n_clean_tasks"] == 2
    assert agg["clean_pass_rate"] == 0.5
    assert agg["n_findings"] == 4
    assert agg["finding_precision"] == 0.25
