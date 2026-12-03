"""Discord: everything that can be decided without the Discord library (so it is testable offline)."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Optional

from ..events import Event

TITLE_MAX, TEXT_MAX, CUSTOM_ID_MAX = 256, 4000, 100
COLOURS = {"info": 0x3498DB, "warning": 0xF1C40F, "critical": 0xE74C3C}
HANDLED_COLOUR = 0x95A5A6
ICONS = {"approval_required": "??", "approval_handled": "?", "job_finished": "?",
         "job_failed": "?", "turnstone_down": "\U0001f534", "model_down": "\U0001f534",
         "gateway_started": "\U0001f7e2", "unauthorized_user": "\U0001f6ab"}
_PREFIX = "tg"


@dataclass(frozen=True)
class Button:
    custom_id: str
    label: str
    style: str            # default | positive | danger


@dataclass(frozen=True)
class Rendered:
    title: str
    text: str
    colour: int
    buttons: tuple[Button, ...]
    mention: str          # message content placed above the embed, e.g. "<@123>" ("" = none)


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 3].rstrip() + "..."


def button_id(action: str, key: str) -> str:
    """`tg|<action>|<event key>`. The key of an approval is `<ws_id>:<cycle_id>` (65 chars)."""
    value = f"{_PREFIX}|{action}|{key}"
    if len(value) > CUSTOM_ID_MAX:
        raise ValueError(f"button id too long for Discord ({len(value)} > {CUSTOM_ID_MAX})")
    return value


def parse_button_id(custom_id: str) -> Optional[tuple[str, str]]:
    """(action, key) for one of our buttons, None for anything else."""
    parts = (custom_id or "").split("|", 2)
    if len(parts) != 3 or parts[0] != _PREFIX or not parts[1] or not parts[2]:
        return None
    return parts[1], parts[2]


def allowed_ids(settings: Mapping[str, Any]) -> set[str]:
    return {str(x).strip() for x in settings.get("allowed_user_ids") or [] if str(x).strip()}


def is_allowed(user_id: Any, settings: Mapping[str, Any]) -> bool:
    """Deny by default: only ids listed in `allowed_user_ids` may press buttons or send commands."""
    return str(user_id) in allowed_ids(settings)


def render(event: Event, settings: Mapping[str, Any]) -> Rendered:
    icon = ICONS.get(event.type, "")
    title = _clip((icon + " " if icon else "") + (event.title or event.type.replace("_", " ").capitalize()), TITLE_MAX)
    buttons = tuple(Button(button_id(a.id, event.key), a.label, a.style) for a in event.actions if event.key)
    mention = ""
    if event.type in (settings.get("mention_on") or []):
        mention = " ".join(f"<@{uid}>" for uid in sorted(allowed_ids(settings)))
    colour = HANDLED_COLOUR if event.type == "approval_handled" else COLOURS.get(event.severity, COLOURS["info"])
    return Rendered(title=title, text=_clip(event.text, TEXT_MAX), colour=colour, buttons=buttons, mention=mention)
