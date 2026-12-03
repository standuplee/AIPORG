"""Deterministic cleaning of collected documents (implementation spec §7, P0-C).

Order: period → text/format → duplicate (same story, other URL) → ad/spam →
relevance. Same-URL duplicates are already merged when the page is stored
(``research_documents`` is unique per canonical URL).

Ads are never decided from one keyword. A post is SPAM only when at least two
kinds of ad signal meet (selling/recruiting words, contact details, prices,
sponsored-post wording, repeated copies) and it carries no policy content;
with policy content it goes to REVIEW instead. Every decision keeps its
reason, the signals behind it and ``FILTER_VERSION``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import Enum
from typing import Optional

from app.schemas.research import IssueInput
from app.search.deduplicator import normalize_title
from app.search.period import classify_period
from app.search.schemas import PeriodStatus, SearchResult
from app.search.signals import noise_flags

FILTER_VERSION = "clean-v1"
MIN_TEXT_CHARS = 15
REPEAT_COPIES = 3  # the same title prefix this many times in one batch counts as repetition


class Decision(str, Enum):
    ACCEPTED = "ACCEPTED"  # in the monthly sample
    HELD = "HELD"  # usable for qualitative reading, out of the monthly denominators (no date)
    EXCLUDED = "EXCLUDED"
    REVIEW = "REVIEW"  # a person decides


class Reason(str, Enum):
    OK = "OK"
    OUT_OF_PERIOD = "OUT_OF_PERIOD"
    DATE_UNKNOWN = "DATE_UNKNOWN"
    DUPLICATE = "DUPLICATE"
    SPAM = "SPAM"
    IRRELEVANT = "IRRELEVANT"
    INSUFFICIENT_TEXT = "INSUFFICIENT_TEXT"
    REVIEW_REQUIRED = "REVIEW_REQUIRED"


_AD_PATTERNS = {
    "sales": re.compile(r"분양|매물|급매|모델하우스|견적|시공|상담\s*(?:문의|신청|예약)|예약\s*문의|할인|이벤트|특가|매매|임대|전세|월세|입주\s*모집|벌목\s*업체|업체\s*문의"),
    "contact": re.compile(r"01[016789][-.\s]?\d{3,4}[-.\s]?\d{4}|0\d{1,2}[-.\s]\d{3,4}[-.\s]\d{4}|카카오\s*톡|카톡|오픈\s*채팅|문의\s*(?:주세요|바랍니다|환영)|DM\s*주세요"),
    "price": re.compile(r"\d[\d,.]*\s*(?:만\s*)?원(?!\s*(?:장|회|들|칙))|평당|분양가|최저가"),
    "sponsored": re.compile(r"체험단|협찬|원고료|소정의|광고\s*포함|업체로부터"),
}
_POLICY = re.compile(r"정부|도청|충남도|충청남도|도지사|지사|시장|군수|의회|예산|정책|사업|공공기관|이전|유치|방제|지정|법안|건의|발표|산림청|국비")


@dataclass
class Judgement:
    decision: Decision
    reason: Reason
    signals: list[str] = field(default_factory=list)
    duplicate_of: Optional[str] = None  # document id of the first copy


def ad_signals(text: str) -> list[str]:
    return [name for name, pattern in _AD_PATTERNS.items() if pattern.search(text)]


def has_policy_content(text: str) -> bool:
    return bool(_POLICY.search(text))


def _norm(text: str) -> str:
    return re.sub(r"\s+", "", text).casefold()


class Cleaner:
    """Judge one issue's documents in discovery order; remembers what it accepted for duplicate checks."""

    def __init__(self, issue: IssueInput, issue_terms: list[str]) -> None:
        self.issue = issue
        self.terms = [_norm(t) for t in issue_terms if t.strip()]
        self.accepted_titles: dict[str, str] = {}  # normalized title -> document id
        self.title_prefix_count: dict[str, int] = {}

    def remember(self, document_id: str, result: SearchResult) -> None:
        """Register an already accepted document (from an earlier round)."""
        title = normalize_title(result.title)
        if title:
            self.accepted_titles.setdefault(title, document_id)

    def observe(self, results: list[SearchResult]) -> None:
        """Count title prefixes across a batch before judging it (repetition signal)."""
        for r in results:
            prefix = normalize_title(r.title)[:20]
            if prefix:
                self.title_prefix_count[prefix] = self.title_prefix_count.get(prefix, 0) + 1

    def judge(self, document_id: str, result: SearchResult) -> Judgement:
        text = f"{result.title} {result.snippet}"
        period = classify_period(result, self.issue.start_date, self.issue.end_date)
        if period is PeriodStatus.OUT_OF_PERIOD:
            return Judgement(Decision.EXCLUDED, Reason.OUT_OF_PERIOD)
        flags = noise_flags(result)
        if "EMPTY" in flags or len(re.sub(r"\s+", "", text)) < MIN_TEXT_CHARS:
            return Judgement(Decision.EXCLUDED, Reason.INSUFFICIENT_TEXT, flags)
        if flags:
            return Judgement(Decision.EXCLUDED, Reason.IRRELEVANT, flags)
        title = normalize_title(result.title)
        first = self.accepted_titles.get(title) if title else None
        if first is not None and first != document_id:
            return Judgement(Decision.EXCLUDED, Reason.DUPLICATE, duplicate_of=first)

        signals = ad_signals(text)
        if self.title_prefix_count.get(title[:20], 0) >= REPEAT_COPIES:
            signals.append("repeated")
        if len(signals) >= 2:
            if has_policy_content(text):
                return Judgement(Decision.REVIEW, Reason.REVIEW_REQUIRED, signals)
            return Judgement(Decision.EXCLUDED, Reason.SPAM, signals)

        if self.terms and not any(t in _norm(text) for t in self.terms):
            return Judgement(Decision.EXCLUDED, Reason.IRRELEVANT, signals)

        if title:
            self.accepted_titles.setdefault(title, document_id)
        if period is PeriodStatus.UNKNOWN:
            return Judgement(Decision.HELD, Reason.DATE_UNKNOWN, signals)
        return Judgement(Decision.ACCEPTED, Reason.OK, signals)
