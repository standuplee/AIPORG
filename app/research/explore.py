"""Coverage assessment and bounded follow-up search (implementation spec §8, P0-C).

After every collection round the documents found so far are cleaned, and
each channel is measured: results reviewed this round, new valid documents,
period fit, relevance, ad share and access problems. The next round is
planned only for channels still short of ``target_valid_posts``:

    round 1: deeper result pages of the base queries + period words ("2026년 10월")
    round 2: issue + policy names from the fact research + everyday terms (Qwen)

The loop stops at ``max_rounds``, when every channel reached its target, or
when a round's new-valid yield falls below ``min_new_yield``. A small sample
is not a failure; channels still short at the end get a browser/manual
supplement request instead of a lowered bar.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Optional

from app.research.clean import Decision, Reason


@dataclass(frozen=True)
class ExploreConfig:
    max_rounds: int = 3
    target_valid_posts: int = 10  # per channel × issue × purpose (spec §8 example value)
    min_new_yield: float = 0.15
    max_queries_per_round: int = 8
    deep_pages: tuple[int, ...] = (2, 3)
    per_query_limit: int = 15

    @classmethod
    def from_dict(cls, data: Optional[dict[str, Any]]) -> "ExploreConfig":
        data = dict(data or {})
        if "deep_pages" in data:
            data["deep_pages"] = tuple(data["deep_pages"])
        return cls(**data)

    def to_dict(self) -> dict[str, Any]:
        out = asdict(self)
        out["deep_pages"] = list(self.deep_pages)
        return out


@dataclass
class ChannelCoverage:
    channel: str
    reviewed: int = 0  # search results returned in this round
    new_valid: int = 0  # documents first found this round and accepted
    accepted: int = 0  # all rounds
    held: int = 0  # undated, all rounds
    decided_this_round: int = 0
    reasons_this_round: dict[str, int] = field(default_factory=dict)
    problems: dict[str, int] = field(default_factory=dict)  # page status -> pages (RATE_LIMITED, ACCESS_REQUIRED, ...)

    @property
    def period_fit(self) -> Optional[float]:
        if not self.decided_this_round:
            return None
        return 1 - self.reasons_this_round.get(Reason.OUT_OF_PERIOD.value, 0) / self.decided_this_round

    @property
    def relevance(self) -> Optional[float]:
        if not self.decided_this_round:
            return None
        return 1 - self.reasons_this_round.get(Reason.IRRELEVANT.value, 0) / self.decided_this_round

    @property
    def spam_share(self) -> Optional[float]:
        if not self.decided_this_round:
            return None
        return self.reasons_this_round.get(Reason.SPAM.value, 0) / self.decided_this_round

    def to_dict(self) -> dict[str, Any]:
        out = asdict(self)
        out.update(period_fit=_round(self.period_fit), relevance=_round(self.relevance),
                   spam_share=_round(self.spam_share))
        return out


@dataclass
class RoundPlan:
    stop_reason: Optional[str]
    short_channels: list[str]
    actions: list[str]  # "deeper_pages", "period_words", "policy_life_terms"
    yield_: Optional[float]

    def to_dict(self) -> dict[str, Any]:
        return {"stop_reason": self.stop_reason, "short_channels": self.short_channels, "actions": self.actions,
                "yield": _round(self.yield_)}


def measure(round_no: int, documents: list[dict[str, Any]], page_stats: dict[str, dict[str, Any]],
            channels: list[str]) -> dict[str, ChannelCoverage]:
    """``documents`` are ``CollectionRepository.issue_documents`` rows after this round's decisions."""

    cov = {ch: ChannelCoverage(ch) for ch in channels}
    for ch, stats in page_stats.items():
        entry = cov.setdefault(ch, ChannelCoverage(ch))
        entry.reviewed = stats["reviewed"]
        entry.problems = dict(stats["problems"])
    for doc in documents:
        entry = cov.setdefault(doc["channel"], ChannelCoverage(doc["channel"]))
        if doc["decision"] == Decision.ACCEPTED.value:
            entry.accepted += 1
            if doc["round"] == round_no:
                entry.new_valid += 1
        elif doc["decision"] == Decision.HELD.value:
            entry.held += 1
        if doc["round"] == round_no and doc["decision"] is not None:
            entry.decided_this_round += 1
            entry.reasons_this_round[doc["reason"]] = entry.reasons_this_round.get(doc["reason"], 0) + 1
    return cov


def plan_next(cfg: ExploreConfig, round_no: int, cov: dict[str, ChannelCoverage]) -> RoundPlan:
    short = sorted(ch for ch, c in cov.items() if c.accepted < cfg.target_valid_posts)
    reviewed = sum(c.reviewed for c in cov.values())
    new_valid = sum(c.new_valid for c in cov.values())
    yield_ = new_valid / reviewed if reviewed else None
    if not short:
        return RoundPlan("target_reached", [], [], yield_)
    if round_no + 1 >= cfg.max_rounds:
        return RoundPlan("max_rounds", short, [], yield_)
    if round_no > 0 and (yield_ is None or yield_ < cfg.min_new_yield):
        return RoundPlan("low_yield", short, [], yield_)
    if round_no == 0:
        return RoundPlan(None, short, ["deeper_pages", "period_words"], yield_)
    return RoundPlan(None, short, ["policy_life_terms"], yield_)


def supplement_channels(cfg: ExploreConfig, cov: dict[str, ChannelCoverage]) -> dict[str, str]:
    """Channels to hand to the browser/manual import step, with the reason shown to the user."""

    out = {}
    for ch, c in sorted(cov.items()):
        blocked = {k: v for k, v in c.problems.items() if k in ("ACCESS_REQUIRED", "RATE_LIMITED", "FAILED")}
        if blocked:
            out[ch] = f"검색 접근 문제 {blocked}"
        elif c.accepted < cfg.target_valid_posts:
            out[ch] = f"유효 문서 {c.accepted}건으로 목표 {cfg.target_valid_posts}건 미달"
    return out


def _round(value: Optional[float]) -> Optional[float]:
    return None if value is None else round(value, 2)
