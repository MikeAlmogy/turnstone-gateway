"""Discord slash commands. Imported only when the Discord channel starts (needs the discord library)."""
from __future__ import annotations

from typing import Any, Awaitable, Callable, Optional

import discord
from discord import app_commands

Runner = Callable[[discord.Interaction, str, dict], Awaitable[None]]


def build_tree(client: discord.Client, run: Runner, core: Any) -> app_commands.CommandTree:
    tree = app_commands.CommandTree(client)

    def catalog() -> dict:
        commands = getattr(core, "commands", None)
        return commands.cached_catalog() if commands is not None else {"personas": [], "models": []}

    @tree.command(name="status", description="Turnstone, model and gateway health")
    async def status(interaction: discord.Interaction) -> None:
        await run(interaction, "status", {})

    @tree.command(name="sessions", description="Sessions that are running now")
    async def sessions(interaction: discord.Interaction) -> None:
        await run(interaction, "sessions", {})

    @tree.command(name="help", description="How to use the Turnstone Gateway commands")
    async def help_(interaction: discord.Interaction) -> None:
        await run(interaction, "help", {})

    @tree.command(name="new", description="Start a new Turnstone session")
    @app_commands.describe(
        task="What the agent should do",
        kind="interactive = one agent does the work; coordinator = a manager that starts child agents",
        agent="Agent type (persona). Leave empty for the default of the chosen kind",
        model="Model for an interactive session. Leave empty for the default",
        name="Session name. Leave empty to use the start of the task",
    )
    @app_commands.choices(kind=[
        app_commands.Choice(name="interactive (one agent)", value="interactive"),
        app_commands.Choice(name="coordinator (manages child agents)", value="coordinator"),
    ])
    async def new(interaction: discord.Interaction, task: str, kind: Optional[str] = None,
                  agent: Optional[str] = None, model: Optional[str] = None, name: Optional[str] = None) -> None:
        await run(interaction, "new", {"text": task, "kind": kind or "", "persona": agent or "",
                                       "model": model or "", "name": name or ""})

    @new.autocomplete("agent")
    async def agent_choices(interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
        kind = getattr(interaction.namespace, "kind", None)
        out = []
        for p in catalog()["personas"]:
            if kind and kind not in p["kinds"]:
                continue
            label = f"{p['display_name']} ({'/'.join(p['kinds'])})" + (" - default" if p["default"] else "")
            if current.lower() in label.lower() or current.lower() in p["name"].lower():
                out.append(app_commands.Choice(name=label[:100], value=p["name"]))
        return out[:25]

    @new.autocomplete("model")
    async def model_choices(interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
        return [app_commands.Choice(name=m, value=m) for m in catalog()["models"] if current.lower() in m.lower()][:25]

    @tree.command(name="send", description="Send a message to a running Turnstone session")
    @app_commands.describe(session="Session name or id (choose from the list)", message="What to tell the session")
    async def send(interaction: discord.Interaction, session: str, message: str) -> None:
        await run(interaction, "send", {"session": session, "text": message})

    @send.autocomplete("session")
    async def session_choices(interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
        commands = getattr(core, "commands", None)
        if commands is None:
            return []
        try:
            rows = await commands.live_sessions()
        except Exception:
            return []
        out = []
        for r in rows:
            label = f"{(r.get('name') or r.get('title') or '(no name)')[:60]} | {r.get('kind')}, {r.get('state')}"
            if current.lower() in label.lower():
                out.append(app_commands.Choice(name=label[:100], value=str(r.get("id", ""))))
        return out[:25]

    @tree.command(name="mute", description="Silence notifications (for a meeting, the night, ...)")
    @app_commands.describe(session="Leave empty for every session", minutes="Leave empty for no end time")
    async def mute(interaction: discord.Interaction, session: Optional[str] = None,
                   minutes: Optional[int] = None) -> None:
        await run(interaction, "mute", {"session": session or "", "minutes": str(minutes) if minutes else ""})

    @tree.command(name="unmute", description="Let notifications through again")
    @app_commands.describe(session="Leave empty to unmute everything")
    async def unmute(interaction: discord.Interaction, session: Optional[str] = None) -> None:
        await run(interaction, "unmute", {"session": session or ""})

    for command in (mute, unmute):
        command.autocomplete("session")(session_choices)

    @tree.command(name="admin", description="Who may approve on this bot, and add or remove them")
    @app_commands.describe(
        action="Leave empty to see the list",
        who="The numeric id of the person (right-click a user, Copy User ID)",
    )
    @app_commands.choices(action=[
        app_commands.Choice(name="add an admin (may approve)", value="add"),
        app_commands.Choice(name="add a user (notifications only)", value="user"),
        app_commands.Choice(name="remove from this bot", value="remove"),
    ])
    async def admin(interaction: discord.Interaction, action: Optional[str] = None,
                    who: Optional[str] = None) -> None:
        await run(interaction, "admin", {"verb": action or "", "who": who or ""})

    @tree.command(name="approvals", description="Where approval cards go: the room, or the admins privately")
    @app_commands.describe(where="Leave empty to see where they go now")
    @app_commands.choices(where=[
        app_commands.Choice(name="the room, where everybody there can see them", value="group"),
        app_commands.Choice(name="privately to the admins of this bot", value="direct"),
    ])
    async def approvals(interaction: discord.Interaction, where: Optional[str] = None) -> None:
        await run(interaction, "approvals", {"mode": where or ""})

    @tree.command(name="config", description="What the gateway is running on now (no secrets)")
    async def config(interaction: discord.Interaction) -> None:
        await run(interaction, "config", {})

    @tree.command(name="reload", description="Re-read the config file and say what took effect")
    async def reload_config(interaction: discord.Interaction) -> None:
        await run(interaction, "reload", {})

    return tree
