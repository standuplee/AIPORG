"""Reaction labels: who speaks and how; rules that must not depend on the model (spec §9·§10)."""

import asyncio
from datetime import date
from types import SimpleNamespace

from app.research.labels import ReactionLabel, ReactionLabelBatch, finalize, label_reactions


def _label(rid="r1", **kw):
    base = dict(result_id=rid, author_type="public", target="방제 속도", type="evaluation", stance="criticism",
                sentiment="negative", reason="'늦다'는 표현")
    return ReactionLabel(**{**base, **kw})


def test_a_question_or_request_alone_is_not_negative() -> None:
    assert finalize(_label(type="question", stance="question"), "BLOG")["sentiment"] == "neutral"
    assert finalize(_label(type="request", stance="request"), "CAFE")["sentiment"] == "neutral"
    assert finalize(_label(type="request", stance="criticism"), "CAFE")["sentiment"] == "negative"


def test_news_quotes_are_marked_by_who_was_quoted() -> None:
    resident = finalize(_label(author_type="public"), "NEWS")
    official = finalize(_label(author_type="official"), "NEWS")
    assert (resident["source_kind"], resident["public"]) == ("news_interview", True)
    assert (official["source_kind"], official["public"]) == ("news", False)
    assert finalize(_label(), "YOUTUBE")["source_kind"] == "post"


def test_skipped_candidates_stay_unlabeled_and_answered_ones_are_kept() -> None:
    calls = []

    class LLM:
        async def chat(self, prompt, user, schema):
            calls.append(user)
            return ReactionLabelBatch(labels=[_label("r1"), _label("zz")])  # never answers r2; zz is not asked

    issue = SimpleNamespace(region="충청남도", issue="재선충", start_date=date(2026, 10, 1))
    cands = [SimpleNamespace(result_id=r, channel="BLOG", title="t", snippet="s", reaction_evidence="q")
             for r in ("r1", "r2")]
    labels = asyncio.run(label_reactions(LLM(), issue, cands))
    assert set(labels) == {"r1"}
    assert len(calls) == 2  # one re-ask for the skipped item, then given up
