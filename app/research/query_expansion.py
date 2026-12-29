"""Qwen-backed research-question and search-query generation."""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import Mapping
from typing import Any, Protocol

import requests
from pydantic import BaseModel

from app.research.query.prompts import (
    QUERY_SYSTEM_PROMPT,
    SYSTEM_PROMPT,
    build_query_prompt,
    build_user_prompt,
)
from app.research.query.regions import BIAS_TERMS, REGION_ALIASES
from app.schemas.research import (
    IssueInput,
    QueryDraftSet,
    QueryExpansionResult,
    QueryType,
    ResearchPlan,
    SearchPurpose,
    SearchQuery,
)

QWEN_BASE_URL = "http://localhost:11434"
QWEN_MODEL = "qwen3:8b"
# Override per machine without code changes (e.g. a larger model on a 32GB Mac).
MODEL_ENV = "AIPORG2_QWEN_MODEL"
BASE_URL_ENV = "AIPORG2_OLLAMA_BASE_URL"
MAX_ATTEMPTS = 3


class _Response(Protocol):
    status_code: int

    def json(self) -> Any: ...


class _Transport(Protocol):
    async def post(
        self, url: str, *, json_body: Mapping[str, object]
    ) -> _Response: ...


class _RequestsTransport:
    async def post(
        self, url: str, *, json_body: Mapping[str, object]
    ) -> requests.Response:
        return await asyncio.to_thread(
            requests.post,
            url,
            json=dict(json_body),
            # Local 8B structured generation can exceed a normal web API timeout.
            timeout=600,
        )


class QwenQueryExpansionService:
    def __init__(
        self,
        *,
        model: str | None = None,
        base_url: str | None = None,
        transport: _Transport | None = None,
    ) -> None:
        # Explicit argument > environment > default. Read at construction so a
        # .env loaded by the entry point (load_dotenv) is honoured.
        self.model = model or os.getenv(MODEL_ENV) or QWEN_MODEL
        self.base_url = (base_url or os.getenv(BASE_URL_ENV) or QWEN_BASE_URL).rstrip("/")
        self.transport = transport or _RequestsTransport()

    async def chat(
        self, system: str, user: str, schema: type[BaseModel], *, num_ctx: int | None = None,
        num_predict: int | None = None, repeat_penalty: float | None = None,
    ) -> Any:
        body = {
            "model": self.model,
            "stream": False,
            "think": False,
            "format": schema.model_json_schema(),
            # Ollama's default context window is small and silently truncates long prompts.
            # num_predict caps the answer: a small model writing long prose can loop until the timeout
            "options": {"temperature": 0.2, **({"num_ctx": num_ctx} if num_ctx else {}),
                        **({"num_predict": num_predict} if num_predict else {}),
                        # long Korean prose from a small model can loop on the same phrase; penalise repeats
                        **({"repeat_penalty": repeat_penalty} if repeat_penalty else {})},
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
        }
        # Local Ollama intermittently drops connections or returns 5xx; a single blip
        # must not discard a long run. Timeouts are not retried (a 600s retry is too costly).
        for attempt in range(MAX_ATTEMPTS):
            try:
                response = await self.transport.post(f"{self.base_url}/api/chat", json_body=body)
            except requests.Timeout:
                raise
            except (requests.ConnectionError, ConnectionError):
                if attempt == MAX_ATTEMPTS - 1:
                    raise
                continue
            if response.status_code >= 500 and attempt < MAX_ATTEMPTS - 1:
                continue
            break
        if not 200 <= response.status_code < 300:
            raise ValueError(f"Qwen response returned HTTP {response.status_code}")
        try:
            return schema.model_validate_json(response.json()["message"]["content"])
        except (KeyError, IndexError, TypeError, ValueError) as exc:
            raise ValueError(f"Qwen response did not match {schema.__name__}: {exc}") from exc

    async def expand(self, issue: IssueInput) -> QueryExpansionResult:
        # Qwen #1: research questions only.
        plan = await self.chat(
            SYSTEM_PROMPT,
            build_user_prompt(
                issue.region,
                issue.start_date.isoformat(),
                issue.end_date.isoformat(),
                issue.issue,
            ),
            ResearchPlan,
        )
        input_text = f"{issue.region} {issue.issue}"
        decomposition = plan.decomposition.model_copy(
            update={
                field: [t.strip() for t in getattr(plan.decomposition, field) if t.strip() in input_text and t.strip()]
                for field in (
                    "subjects", "actions", "amounts", "locations",
                    "organizations", "policies", "explicit_in_input",
                )
            }
        )
        # Qwen #2: lexical query variants per question. REACTION gets neutral
        # corpus queries from code so the query itself cannot steer sentiment.
        asked = [q for q in plan.research_questions if q.type is not QueryType.REACTION]
        drafts = await self.chat(
            QUERY_SYSTEM_PROMPT,
            build_query_prompt(
                issue.region,
                issue.issue,
                json.dumps([q.model_dump(mode="json") for q in asked], ensure_ascii=False),
            ),
            QueryDraftSet,
        )
        by_id = {d.research_question_id: d.queries for d in drafts.drafts}
        aliases = REGION_ALIASES.get(issue.region, [issue.region])
        queries: list[SearchQuery] = []
        seen: set[str] = set()
        for question in plan.research_questions:
            if question.type is QueryType.REACTION:
                raw, purpose = [issue.issue, f"{issue.region} {issue.issue}"], SearchPurpose.OPINION_CORPUS
            else:
                if question.id not in by_id:
                    raise ValueError(f"Qwen produced no queries for {question.id}")
                raw = by_id[question.id]
                purpose = (
                    SearchPurpose.FRAME_DISCOVERY
                    if question.type is QueryType.CONCERN
                    else SearchPurpose.FACT_RESEARCH
                )
                if purpose is SearchPurpose.FACT_RESEARCH:
                    raw = [" ".join(t for t in r.split() if t not in BIAS_TERMS) for r in raw]
            for text in raw:
                for alias in aliases:
                    variant = " ".join(text.replace(issue.region, alias).split())
                    if variant and variant.casefold() not in seen:
                        seen.add(variant.casefold())
                        queries.append(
                            SearchQuery(
                                research_question_id=question.id,
                                type=question.type,
                                query=variant,
                                search_purpose=purpose,
                            )
                        )
        return QueryExpansionResult(
            issue=issue.issue,
            decomposition=decomposition,
            # Code-owned: the user's own wording must survive every later rewrite.
            protected_terms=list(dict.fromkeys(issue.issue.split())),
            research_questions=plan.research_questions,
            queries=queries,
        )
