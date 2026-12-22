"""Any server that answers ``POST /v1/systemone``: at home on a Mac, PC or Pi, or in the cloud."""

from __future__ import annotations

from typing import Any
from urllib.parse import urlsplit

from ...security import is_lan_url, require_safe_transport, validate_endpoint_url
from ..contract import System1Answer, System1Question
from .base import DecisionClient, DecisionsError
from .wire import parse_answers, serialize_question

PATH = "/v1/systemone"


def endpoint(url: str) -> str:
    """The full address; both the server's address and the complete one are accepted."""
    url = validate_endpoint_url(url)
    path = urlsplit(url).path.rstrip("/")
    if path.endswith("/systemone"):
        return url
    return url + ("/systemone" if path.endswith("/v1") else PATH)


class ServerDecisions(DecisionClient):
    def __init__(self, name: str, model: str = "", *, url: str, api_key: str = "", **kw: Any) -> None:
        self.url = endpoint(url)
        require_safe_transport(self.url, True)
        super().__init__(name, model, api_key=api_key, **{"timeout_s": 8.0, **kw})
        self.is_local = is_lan_url(self.url)

    async def _answer(self, state: dict[str, Any], questions: list[System1Question]
                      ) -> tuple[dict[str, System1Answer], int]:
        payload: dict[str, Any] = {"state": state, "questions": {q.id: serialize_question(q) for q in questions}}
        if self.model:
            payload["model"] = self.model
        headers = {"Content-Type": "application/json"}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        raw = await self._post(self.url, payload, headers)
        if not isinstance(raw, dict):
            raise DecisionsError("the answer was not a JSON object")
        return parse_answers(raw, questions), 0
