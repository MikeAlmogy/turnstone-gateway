"""Who may talk to the gateway, and who they are in Turnstone.

Two sources can answer "may this chat id use the bot":

- the **allowlist** in the channel's own config - how v1 worked, a flat list of ids;
- the **directory**, which reads Turnstone's channel links - who the id actually belongs to.

Each channel picks with its own `identity_source` setting, so Discord and Telegram
can be migrated one at a time:

- `allowlist`  - v1 behaviour, the directory is ignored.
- `directory`  - only linked ids may use the bot. The allowlist is ignored.
- `both`       - the default while migrating: either source may let someone in.

`both` is deliberately the wider of the two, so that turning the directory on cannot
lock out somebody who was working a minute earlier. Narrow it to `directory` once every
id is linked.

A directory that could not be read knows nobody, so under `directory` nobody gets in -
the right way round for a thing that guards a door.
"""

from __future__ import annotations

import logging
from typing import Any, Optional

from .directory import Person

log = logging.getLogger(__name__)

ALLOWLIST, DIRECTORY, BOTH = "allowlist", "directory", "both"
SOURCES = (ALLOWLIST, DIRECTORY, BOTH)


class Identity:
    def __init__(self, directory: Optional[Any] = None) -> None:
        self.directory = directory

    def who(self, channel: str, chat_id: str) -> Optional[Person]:
        """The Turnstone user behind a chat id, when the directory knows one."""
        if self.directory is None:
            return None
        return self.directory.user_for(channel, chat_id)

    def may_use(self, channel: str, chat_id: str, on_allowlist: bool, source: str = BOTH) -> bool:
        source = (source or BOTH).strip().lower()
        if source not in SOURCES:
            log.warning("unknown identity_source, treating it as 'both'",
                        extra={"channel": channel, "identity_source": source})
            source = BOTH
        if source == ALLOWLIST:
            return on_allowlist
        known = self.directory is not None and self.directory.knows(channel, chat_id)
        if source == DIRECTORY:
            return known
        return on_allowlist or known

    def label(self, channel: str, chat_id: str) -> str:
        """For the audit: the Turnstone username when known, else the raw chat id.

        The id alone is unreadable six months later, and when several people share a
        group it is the only way to tell afterwards who pressed what.
        """
        who = self.who(channel, chat_id)
        return f"{who.username or who.user_id[:8]} ({chat_id})" if who is not None else str(chat_id)

    def user_id(self, channel: str, chat_id: str) -> str:
        """The Turnstone user_id behind a chat id, or "" - what v2.0 will submit decisions under."""
        who = self.who(channel, chat_id)
        return who.user_id if who is not None else ""
