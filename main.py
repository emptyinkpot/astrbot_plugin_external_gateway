from __future__ import annotations

import json
from typing import Any

import aiohttp

from astrbot.api import logger, star
from astrbot.api.event import AstrMessageEvent, MessageEventResult, filter

PLUGIN_NAME = "astrbot_plugin_external_gateway"


@star.register(
    PLUGIN_NAME,
    "emptyinkpot",
    "Forward AstrBot messages to an external HTTP agent runtime.",
    "0.1.0",
)
class ExternalGatewayPlugin(star.Star):
    def __init__(
        self,
        context: star.Context,
        config: star.AstrBotConfig | None = None,
    ) -> None:
        super().__init__(context)
        self.config = config or {}
        self._session: aiohttp.ClientSession | None = None

    async def terminate(self) -> None:
        if self._session and not self._session.closed:
            await self._session.close()

    @filter.command("gateway")
    async def gateway_command(
        self,
        event: AstrMessageEvent,
    ) -> MessageEventResult | None:
        """Forward the command text to the configured external gateway."""
        text = self._strip_command(event.get_message_str())
        return await self._forward_and_build_result(
            event,
            text=text,
            triggered_by="command",
        )

    @filter.event_message_type(filter.EventMessageType.ALL)
    async def gateway_listener(
        self,
        event: AstrMessageEvent,
    ) -> MessageEventResult | None:
        """Optionally forward ordinary messages to the configured external gateway."""
        if not self._cfg_bool("listen_all", False):
            return None
        if self._cfg_bool("require_wake", True) and not (
            event.is_wake_up() or event.is_at_or_wake_command or event.is_private_chat()
        ):
            return None
        if event.get_message_str().lstrip().startswith("/gateway"):
            return None
        return await self._forward_and_build_result(
            event,
            text=event.get_message_str(),
            triggered_by="listener",
        )

    async def _forward_and_build_result(
        self,
        event: AstrMessageEvent,
        *,
        text: str,
        triggered_by: str,
    ) -> MessageEventResult | None:
        if not self._is_allowed(event):
            return None

        gateway_url = str(self.config.get("gateway_url", "")).strip()
        if not gateway_url:
            if triggered_by == "command":
                return event.plain_result("External gateway is not configured.")
            return None

        payload = self._build_payload(event, text=text, triggered_by=triggered_by)
        try:
            response = await self._post_gateway(gateway_url, payload)
        except Exception as exc:
            logger.error("External gateway request failed: %s", exc, exc_info=True)
            if triggered_by == "command":
                return event.plain_result(f"External gateway request failed: {exc}")
            return None

        reply_text = self._extract_reply_text(response)
        if not reply_text:
            return None

        result = event.plain_result(reply_text)
        stop_event = bool(
            response.get("stop_event", self._cfg_bool("stop_event_on_reply", True)),
        )
        if stop_event:
            result.stop_event()
        return result

    def _build_payload(
        self,
        event: AstrMessageEvent,
        *,
        text: str,
        triggered_by: str,
    ) -> dict[str, Any]:
        message_obj = event.message_obj
        return {
            "schema_version": 1,
            "source": PLUGIN_NAME,
            "triggered_by": triggered_by,
            "platform": event.get_platform_name(),
            "platform_id": event.get_platform_id(),
            "message_type": str(event.get_message_type()),
            "conversation_id": event.unified_msg_origin,
            "session_id": event.get_session_id(),
            "group_id": event.get_group_id(),
            "sender_id": event.get_sender_id(),
            "sender_name": event.get_sender_name(),
            "self_id": event.get_self_id(),
            "message_id": str(getattr(message_obj, "message_id", "")),
            "text": text,
            "raw_text": event.get_message_str(),
            "message_outline": event.get_message_outline(),
            "is_admin": event.is_admin(),
            "is_private": event.is_private_chat(),
            "is_wake": event.is_wake_up(),
            "is_at_or_wake_command": bool(event.is_at_or_wake_command),
            "metadata": {
                "extras": event.get_extra() or {},
            },
        }

    async def _post_gateway(
        self,
        gateway_url: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        timeout = aiohttp.ClientTimeout(
            total=max(1, self._cfg_int("timeout_seconds", 30)),
        )
        headers = {
            "Content-Type": "application/json",
            "User-Agent": f"{PLUGIN_NAME}/0.1.0",
        }
        headers.update(self._extra_headers())

        secret = str(self.config.get("secret", "")).strip()
        secret_header_name = str(
            self.config.get("secret_header_name", "X-External-Gateway-Secret")
        ).strip()
        if secret and secret_header_name:
            headers[secret_header_name] = secret

        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(timeout=timeout)

        async with self._session.post(gateway_url, json=payload, headers=headers) as resp:
            body = await resp.text()
            if resp.status >= 400:
                raise RuntimeError(f"HTTP {resp.status}: {body[:300]}")
            if not body.strip():
                return {}
            try:
                data = json.loads(body)
            except json.JSONDecodeError as exc:
                raise RuntimeError(
                    f"gateway returned non-JSON response: {body[:300]}",
                ) from exc
            if not isinstance(data, dict):
                raise RuntimeError("gateway response must be a JSON object")
            return data

    def _extract_reply_text(self, response: dict[str, Any]) -> str:
        for key in ("reply_text", "text", "message", "reply"):
            value = response.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        return ""

    def _is_allowed(self, event: AstrMessageEvent) -> bool:
        allowed_platforms = self._cfg_list("allowed_platforms")
        if allowed_platforms and event.get_platform_name() not in allowed_platforms:
            return False
        allowed_sessions = self._cfg_list("allowed_sessions")
        if allowed_sessions and event.unified_msg_origin not in allowed_sessions:
            return False
        return True

    def _extra_headers(self) -> dict[str, str]:
        raw = str(self.config.get("extra_headers_json", "{}") or "{}").strip()
        if not raw:
            return {}
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            logger.warning("Invalid extra_headers_json; ignoring it.")
            return {}
        if not isinstance(data, dict):
            return {}
        return {str(k): str(v) for k, v in data.items() if k and v is not None}

    def _cfg_bool(self, key: str, default: bool) -> bool:
        value = self.config.get(key, default)
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            return value.lower() in {"1", "true", "yes", "on"}
        return bool(value)

    def _cfg_int(self, key: str, default: int) -> int:
        try:
            return int(self.config.get(key, default))
        except (TypeError, ValueError):
            return default

    def _cfg_list(self, key: str) -> list[str]:
        value = self.config.get(key, [])
        if isinstance(value, list):
            return [str(v) for v in value if str(v).strip()]
        if isinstance(value, str) and value.strip():
            return [v.strip() for v in value.split(",") if v.strip()]
        return []

    def _strip_command(self, text: str) -> str:
        stripped = text.strip()
        if stripped.startswith("/gateway"):
            return stripped[len("/gateway") :].strip()
        return stripped
