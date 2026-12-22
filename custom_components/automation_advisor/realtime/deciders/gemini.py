"""Google's Gemini Decisions API. It returns probabilities, never text, for up to 1,000 typed
questions that do not see each other's answers."""

from __future__ import annotations

import json
from typing import Any

from ..contract import System1Answer, System1Question
from .base import DecisionClient, DecisionsError
from .wire import parse_answers, serialize_question

URL = "https://generativelanguage.googleapis.com/v1beta/decisions"
DEFAULT_MODEL = "gemini-decision-2"


class GeminiDecisions(DecisionClient):
    price_per_m_tokens = 0.10  # USD on the paid tier; input only, output is always 0 tokens

    def __init__(self, name: str, model: str = DEFAULT_MODEL, *, api_key: str, **kw: Any) -> None:
        if not api_key:
            raise ValueError("A Gemini API key is needed")
        super().__init__(name, model or DEFAULT_MODEL, api_key=api_key, **kw)

    async def _answer(self, state: dict[str, Any], questions: list[System1Question]
                      ) -> tuple[dict[str, System1Answer], int]:
        payload = {"model": self.model, "input": json.dumps(state, ensure_ascii=False),
                   "questions": {q.id: serialize_question(q, noul_keys=("true_description", "false_description"))
                                 for q in questions}}
        raw = await self._post(URL, payload, {"x-goog-api-key": self._api_key, "Content-Type": "application/json"})
        if not isinstance(raw, dict):
            raise DecisionsError("the answer was not a JSON object")
        usage = raw.get("usage")
        tokens = usage.get("total_input_tokens") if isinstance(usage, dict) else None
        return parse_answers(raw, questions), int(tokens) if isinstance(tokens, (int, float)) else 0
