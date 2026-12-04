"""Who is speaking and how, for each reaction candidate (implementation spec §9 ReactionExtractor fields).

The 10월 보고서 kept two things apart that the first automated draft mixed up: public reactions
(posts and comments by ordinary users, residents quoted in interviews) and stakeholder statements
(도·군·정부·의원의 발표, 단체 성명, 기자의 해설). Qwen labels each candidate from its quote and post;
code then applies the rules that must not depend on the model:

* the author type is taken only from what the text says; otherwise ``unknown`` (spec: no guessing),
* a question or a request is never turned into negative sentiment by itself,
* a quote taken from a news article is marked ``news_interview`` / ``news`` by channel, so a
  resident quoted in an article counts as a reaction "obtained from news" (spec §9).
"""

from __future__ import annotations

import json
from typing import Literal, Optional

from app.schemas.common import SchemaBase

AuthorType = Literal["public", "official", "politician", "organization", "media", "unknown"]
Sentiment = Literal["positive", "negative", "neutral", "mixed"]
Stance = Literal["support", "oppose", "criticism", "request", "question", "experience", "neutral"]
ReactionType = Literal["evaluation", "request", "question", "experience"]

LABEL_BATCH = 8
LABEL_PROMPT = """
너는 지방행정 온라인 여론 보고서의 검수 보조다. 각 항목은 게시글(또는 댓글·기사)과 그 안에서 뽑은 반응 문장(quote)이다.
항목마다 다음을 판정한다.

- author_type: 이 문장을 말한 주체. 글에 명시된 경우에만 고른다.
  public(일반 이용자·주민·댓글 작성자·인터뷰한 주민), official(도청·군청·정부·공공기관의 발표나 공무원 발언),
  politician(국회의원·도의원·군의원·단체장의 정치적 발언), organization(시민단체·노조·협회의 성명),
  media(기자의 해설·사설), unknown(알 수 없음).
- target: 평가나 요구의 대상(예: "방제 속도", "통합본사 입지", "공공기관 이전 일정"). 짧은 명사구.
- type: evaluation(평가), request(요구·제안), question(질문), experience(경험·목격).
- stance: support, oppose, criticism, request, question, experience, neutral 중 하나.
- sentiment: positive, negative, neutral, mixed 중 하나. 질문이나 요구라는 이유만으로 negative로 하지 않는다.
- reason: 판정 근거 한 문장(인용문 안의 표현을 근거로).

규칙: 입력에 없는 사실을 만들지 않는다. 정책 발표나 사실 서술만 있으면 sentiment는 neutral이다.
모든 항목의 result_id를 그대로 돌려준다.
"""


class ReactionLabel(SchemaBase):
    result_id: str
    author_type: AuthorType
    target: str
    type: ReactionType
    stance: Stance
    sentiment: Sentiment
    reason: str


class ReactionLabelBatch(SchemaBase):
    labels: list[ReactionLabel]


NEWS_CHANNELS = {"NEWS", "WEB"}


def source_kind(channel: str, author_type: Optional[str]) -> str:
    """news_interview: a member of the public quoted in an article; news: any other article quote."""

    if channel in NEWS_CHANNELS:
        return "news_interview" if author_type == "public" else "news"
    return "post"


def finalize(label: ReactionLabel, channel: str) -> dict:
    out = label.model_dump(mode="json")
    out.pop("result_id")
    if out["type"] in ("question", "request") and out["sentiment"] == "negative" and out["stance"] not in ("criticism", "oppose"):
        out["sentiment"] = "neutral"  # a question or request alone is not negative (spec §10)
    out["source_kind"] = source_kind(channel, out["author_type"])
    out["public"] = out["author_type"] == "public"
    return out


async def label_reactions(llm, issue, candidates) -> dict[str, dict]:
    """result_id → label dict. A candidate Qwen skips twice is left unlabeled (absent), never guessed;
    the labels it did give are kept (unlike ``_ask_all``, one skipped item does not void the batch)."""

    channels = {c.result_id: str(getattr(c.channel, "value", c.channel)) for c in candidates}
    answers: dict[str, ReactionLabel] = {}
    for i in range(0, len(candidates), LABEL_BATCH):
        todo = list(candidates[i : i + LABEL_BATCH])
        for _ in range(2):
            payload = {"region": issue.region, "issue": issue.issue, "items": [
                {"result_id": c.result_id, "channel": channels[c.result_id], "title": c.title, "post": c.snippet,
                 "quote": c.reaction_evidence} for c in todo]}
            out = await llm.chat(LABEL_PROMPT, json.dumps(payload, ensure_ascii=False), ReactionLabelBatch)
            wanted = {c.result_id for c in todo}
            answers.update({l.result_id: l for l in out.labels if l.result_id in wanted})
            todo = [c for c in todo if c.result_id not in answers]
            if not todo:
                break
    return {rid: finalize(label, channels[rid]) for rid, label in answers.items()}


def dumps(labels: dict[str, dict]) -> str:
    return json.dumps(labels, ensure_ascii=False)
