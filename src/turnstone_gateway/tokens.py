"""Per-user Turnstone tokens, so a decision is submitted as the person who pressed the button.

Why this exists (v2.0 step 3):

- v1.0 submitted every decision under the gateway's own token. With one user that token *is*
  the user, so Turnstone's audit told the truth. With two users it would not: the audit would
  say the owner approved something the owner never saw, which makes the whole approval system theatre.

The gateway never mints tokens. Minting needs `admin.users` -- exactly the permission that
v2.0 step 4 takes away from the gateway. The operator mints one token per person and drops it
in the tokens directory; deleting that file revokes that person.

There is no fallback. If whoever pressed has no token, the decision is refused and nothing is
sent to Turnstone. Submitting it under another person's token would be impersonation.
"""
from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Mapping, Optional

from .config import Config, read_secret

log = logging.getLogger(__name__)

# A user id becomes a file name, so it may not wander out of the tokens directory.
_SAFE_NAME = re.compile(r"^[A-Za-z0-9._-]+$")


class TokenStore:
    """Turnstone tokens, one per user.

    Read on demand rather than cached, so adding or revoking a person takes effect without
    restarting the container. A tap is rare enough that a file read costs nothing.
    """

    def __init__(self, cfg: Config, env: Optional[Mapping[str, str]] = None) -> None:
        self._dir = cfg.turnstone.user_tokens_dir
        self._prefix = cfg.turnstone.user_token_env_prefix
        self._env = env

    def active(self) -> bool:
        """True when per-user tokens are configured at all.

        False is single-user mode: the gateway's own token is the only one there is. That is
        what v1.0 did and it stays correct while the gateway's Turnstone user is the only
        person pressing buttons. The moment a tokens directory is configured, every decision
        needs its own token and there is no way back to the gateway's.
        """
        return bool(self._dir or self._prefix)

    def for_user(self, user_id: str) -> str:
        """That user's token, or an empty string when they have none. Never raises."""
        if not user_id or user_id in {".", ".."} or not _SAFE_NAME.match(user_id):
            return ""
        env_name = self._prefix + re.sub(r"[.-]", "_", user_id).upper() if self._prefix else ""
        path = str(Path(self._dir) / user_id) if self._dir else ""
        try:
            return read_secret(env_name, path, f"Turnstone token for {user_id}", self._env)
        except Exception as exc:  # a broken file must not take the gateway down
            log.warning("cannot read a user token", extra={"user": user_id, "error": str(exc)[:120]})
            return ""

    def knows(self, user_id: str) -> bool:
        return bool(self.for_user(user_id))

    def provisioned(self) -> list[str]:
        """User ids that have a token file right now.

        Names only. A token value is never returned, logged or reported, so this is safe for
        /health to show.
        """
        if not self._dir:
            return []
        try:
            return sorted(p.name for p in Path(self._dir).iterdir()
                          if p.is_file() and _SAFE_NAME.match(p.name))
        except OSError:
            return []

    def count(self) -> int:
        return len(self.provisioned())
