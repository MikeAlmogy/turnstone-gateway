"""Where an approval card goes: to the whole group, or privately to the bot's admins (H.9a).

Both behaviours have to exist. Sending approvals privately only would
ruin the group use, where the point is that everybody can see what the agent asked; sending them
only to the group means a card with buttons sits where anyone in the room can see it.

    group  (default)  the bot's normal audience, exactly as v1 behaved
    direct            only the admins of that bot

**It is never allowed to lose an approval.** If a direct message cannot be delivered -- on Telegram
the person has never pressed Start, on Discord they share no server or have blocked DMs -- the card
goes to the group instead, with a line saying why. A card in the wrong place is a nuisance; a card
nowhere means an agent waits for an answer that can never come.

The setting lives in the config, and a bot admin may change it from chat with `/approvals`. The
chat value wins and takes effect at once, with no reload: it is kept in the gateway's own key-value
store, one key per bot.
"""
from __future__ import annotations

import logging
from typing import Any

from .addr import label

log = logging.getLogger(__name__)

GROUP, DIRECT = "group", "direct"
MODES = (GROUP, DIRECT)
_KV = "bot.approval_delivery:"


def configured(settings: Any) -> str:
    """The mode written in the config for this bot, or `group` when it says nothing."""
    value = str((settings or {}).get("approval_delivery") or GROUP).strip().lower()
    return value if value in MODES else GROUP


def mode(state: Any, addr: str, settings: Any) -> str:
    """The mode in force for this bot: what chat set, else what the file says, else `group`."""
    stored = str(state.kv_get(_KV + addr) or "").strip().lower()
    return stored if stored in MODES else configured(settings)


def set_mode(state: Any, addr: str, value: str, by: str) -> str:
    """Change it from chat. Returns the line to show; audited, effective at once."""
    value = str(value or "").strip().lower()
    if value not in MODES:
        return f"Say either group or direct. Now: {mode(state, addr, None)}."
    state.kv_set(_KV + addr, value)
    state.audit(by, "approval_delivery", addr, value)
    log.info("approval delivery changed", extra={"bot": addr, "mode": value, "by": by})
    if value == DIRECT:
        return (f"Approvals on {label(addr)} now go privately to its admins only. If I cannot "
                "message an admin, the card goes to the group instead so it is never lost.")
    return f"Approvals on {label(addr)} now go to the group, where everybody there can see them."
