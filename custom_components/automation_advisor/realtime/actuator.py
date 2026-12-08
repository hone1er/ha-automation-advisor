"""Actuators: turn a ResolvedAction into a non-blocking Home Assistant service call."""

from __future__ import annotations

from collections.abc import Callable
import inspect
import logging
from typing import TYPE_CHECKING, Any
import uuid

from homeassistant.core import Context

from .contract import ResolvedAction

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)


def _supports_eager_start(hass: Any) -> bool:
    try:
        return "eager_start" in inspect.signature(hass.async_create_task).parameters
    except (TypeError, ValueError, AttributeError):
        return False


class HassActuator:
    """Schedules service calls without awaiting them; returns the Context id it used.

    Must be called from the event loop (e.g. inside a @callback).
    """

    def __init__(
        self,
        hass: HomeAssistant,
        on_error: Callable[[ResolvedAction, BaseException], None] | None = None,
        on_context: Callable[[str], None] | None = None,
    ) -> None:
        self.hass = hass
        self.on_error = on_error
        # Called with the context id BEFORE the call is scheduled: an eager service can write
        # state before execute() returns, and that change must already be recognisable as ours.
        self.on_context = on_context
        self._eager = _supports_eager_start(hass)

    def execute(self, action: ResolvedAction) -> str:
        ctx = Context()
        if self.on_context is not None:
            self.on_context(ctx.id)
        domain, service = action.service.split(".", 1)
        data = {**action.data, "entity_id": action.entity_id}
        coro = self._call(action, domain, service, data, ctx)
        name = f"automation_advisor realtime {action.service} {action.entity_id}"
        try:
            if self._eager:
                self.hass.async_create_task(coro, name, eager_start=True)
            else:
                self.hass.async_create_task(coro, name)
        except Exception as err:  # noqa: BLE001 - never raise into the hot path
            coro.close()
            self._failed(action, err)
        return ctx.id

    async def _call(self, action: ResolvedAction, domain: str, service: str, data: dict, ctx: Context) -> None:
        try:
            await self.hass.services.async_call(domain, service, data, blocking=False, context=ctx)
        except Exception as err:  # noqa: BLE001
            self._failed(action, err)

    def _failed(self, action: ResolvedAction, err: BaseException) -> None:
        _LOGGER.warning("Real-time control: %s on %s failed: %s", action.service, action.entity_id, err)
        if self.on_error is not None:
            try:
                self.on_error(action, err)
            except Exception:  # noqa: BLE001
                _LOGGER.exception("on_error callback failed")


class RecordingActuator:
    """Records actions instead of calling services (tests, dry runs)."""

    def __init__(self) -> None:
        self.actions: list[ResolvedAction] = []
        self.ids: list[str] = []

    def execute(self, action: ResolvedAction) -> str:
        ctx_id = uuid.uuid4().hex
        self.actions.append(action)
        self.ids.append(ctx_id)
        return ctx_id
