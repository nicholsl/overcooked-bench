"""Configurable team communication channel (silent, unrestricted, bandwidth-limited)."""

from __future__ import annotations

from .schemas import ChatMessage, CommunicationConfig, CommunicationMode


class CommunicationBus:
    """Routes optional team chat messages between ticks under experimental constraints."""

    def __init__(self, config: CommunicationConfig) -> None:
        self.config = config
        self.history: list[ChatMessage] = []

    def is_enabled(self) -> bool:
        return self.config.mode != CommunicationMode.SILENT

    def post(
        self,
        *,
        tick: int,
        game_time_sec: float,
        sender_id: str,
        sender_color: str,
        raw_text: str | None,
    ) -> ChatMessage | None:
        if raw_text is None:
            return None
        text = raw_text.strip()
        if not text:
            return None

        if self.config.mode == CommunicationMode.SILENT:
            msg = ChatMessage(
                tick=tick,
                game_time_sec=game_time_sec,
                sender_id=sender_id,
                sender_color=sender_color,
                text=text,
                delivered=False,
                rejection_reason="silent_condition",
            )
            self.history.append(msg)
            return msg

        if self.config.mode == CommunicationMode.BANDWIDTH_LIMITED:
            window_start = max(0, tick - self.config.window_ticks + 1)
            recent_from_sender = sum(
                1
                for m in self.history
                if m.delivered
                and m.sender_id == sender_id
                and m.tick >= window_start
            )
            if recent_from_sender >= self.config.max_messages_per_agent_window:
                msg = ChatMessage(
                    tick=tick,
                    game_time_sec=game_time_sec,
                    sender_id=sender_id,
                    sender_color=sender_color,
                    text=text,
                    delivered=False,
                    rejection_reason="rate_limited",
                )
                self.history.append(msg)
                return msg
            if len(text) > self.config.max_chars_per_message:
                text = text[: self.config.max_chars_per_message]

        msg = ChatMessage(
            tick=tick,
            game_time_sec=game_time_sec,
            sender_id=sender_id,
            sender_color=sender_color,
            text=text,
            delivered=True,
        )
        self.history.append(msg)
        return msg

    def visible_messages(self, current_tick: int) -> list[ChatMessage]:
        """Return recent delivered messages (persisting across ticks up to max_messages_visible)."""
        if not self.is_enabled():
            return []
        delivered = [m for m in self.history if m.delivered and m.tick <= current_tick]
        if self.config.max_messages_visible > 0:
            return delivered[-self.config.max_messages_visible :]
        min_tick = max(0, current_tick - self.config.history_ticks_visible)
        return [m for m in delivered if m.tick >= min_tick]
