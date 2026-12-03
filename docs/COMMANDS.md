# Using the gateway from Discord and Telegram

The gateway does two things in your messaging app:

1. It **tells you** what happens in Turnstone: an approval is waiting, a job finished, a job failed, something is down.
2. It **takes commands** from you: look at the state, start a session, send a message to a session.

Only people on the allowlist can use it. In Discord that is `channels.discord.allowed_user_ids` in
`config/config.yaml`; in Telegram it is the variable `TELEGRAM_AUTH_USER_ID` in `.env` (see README.md).
Everyone else is refused (Discord) or ignored without any reply (Telegram), and you get a notice about it.

Every `new` and `send` command is written to the gateway's audit log (who, when, which session; not the text).

## The five commands

| Command | What it does |
| --- | --- |
| `/status` | Turnstone nodes, the model, running sessions, approvals waiting for you, gateway health, and the list of agent types and models you can use |
| `/sessions` | The sessions that are running now, with kind, state and short id |
| `/new` | Starts a new session |
| `/send` | Sends a message to a session that is running |
| `/mute` | Silences notifications **in this app only**, for a meeting or the night |
| `/unmute` | Lets them through again, in this app |
| `/help` | A short reminder of all this |

## Starting a session: `/new`

You choose up to four things. Only the task is required.

| Choice | Values | If you leave it out |
| --- | --- | --- |
| **task** | free text: what the agent should do | (required) |
| **kind** | `interactive` = one agent does the work itself. `coordinator` = a manager that splits the work and starts child agents | `interactive`, or whatever fits the agent type you named |
| **agent type** (persona) | read from Turnstone. Today: for interactive `engineer` (default), `researcher`, `scribe`, `writer`; for coordinator `orchestrator` (default), `executive` | the default of the kind |
| **model** | read from Turnstone. Today: `Qwen3.8Local` (default), `Qwen2.5Local`. Interactive sessions only; a coordinator always uses Turnstone's coordinator model | the default |
| **name** (Discord only) | the session's name | the first words of the task |

`/status` always shows the current list of agent types and models, so this table cannot go stale.

The answer tells you what was started and its short id, for example:

    Started: "Fix the failing build" (interactive, agent type engineer), id 9ece437e.
    You will get a message when it finishes or needs an approval.

Things to know:

- An agent type belongs to one kind. `engineer` with kind `coordinator` is refused with an explanation; nothing is started.
- Turnstone renames a session after its first message, so the name in later messages may differ. The id stays.
- Starting a **coordinator** when Turnstone is at its limit of active coordinators can make Turnstone unload an
  idle one. If the limit is reached and none can be unloaded, the gateway tells you and starts nothing.
- A "finished" message is sent for the session you started. For a coordinator job you get ONE message when the
  coordinator finishes, not one per child agent (config: `notifications.job_finished.include_children`).

### In Discord

Type `/new`. Discord shows the fields:

- `task`: type the text.
- `kind`: pick from the two choices.
- `agent`: start typing; the list comes from Turnstone and is narrowed to the kind you picked.
- `model`: start typing; pick one.
- `name`: optional.

Examples:

    /new task: Fix the failing build in project Pong
    /new task: Plan and write chapter 5   kind: coordinator
    /new task: Find three papers on RAG evaluation   agent: researcher   model: Qwen2.5Local   name: Paper hunt

### In Telegram

One line of text. The optional words come first, in any order, then the task:

    /new <task>
    /new [interactive|coordinator] [agent type] [model=NAME] <task>

Examples:

    /new Fix the failing build in project Pong
    /new engineer Fix the failing build in project Pong
    /new coordinator Plan and write chapter 5
    /new coordinator executive Decide what to build next
    /new researcher model=Qwen2.5Local Find three papers on RAG evaluation

The first words are only read as kind / agent type / model while they match one; the task starts at the first
word that does not. If your task itself starts with such a word, put the agent type in front:
`/new engineer coordinator scripts need a cleanup` sends "coordinator scripts need a cleanup" to an engineer.

## Talking to a running session: `/send`

The session must be running (see `/sessions`). Closed sessions cannot be written to from here; open them in the browser.

### In Discord

    /send session: <start typing, pick from the list>   message: <your text>

The list shows name, kind and state of every running session.

### In Telegram

    /send <session name or id>: <message>

The colon separates the session from the message. Examples:

    /send Docs Index Setup: continue with chapter 4
    /send 95c7cdfd: stop after the current chapter and report

The session can be given by its full name, a part of the name, or the first characters of its id (at least 4).
If the words match more than one session the gateway lists them and sends nothing; use the id then.

## Looking: `/status` and `/sessions`

    /status

    Turnstone: 4/4 nodes up
    Model: Qwen3.8FlashQ4
    Sessions: 2 thinking, 1 idle
    Waiting for your approval: 0
    Gateway: ok
    Agent types: interactive: engineer (default); interactive: researcher; coordinator: orchestrator (default); ...
    Models: Qwen2.5Local, Qwen3.8Local (default)

    /sessions

    - Docs Index Setup | coordinator, idle | id 95c7cdfd
    - Docs Index Chapter | interactive, thinking | id 5be9c5dc

## Messages the gateway sends you

| Message | When | What you can do |
| --- | --- | --- |
| Approval needed: <session> | a tool call is really waiting for you (not the split-second auto-approved ones) | press **Approve**, **Deny** or **Always approve** (see below) |
| Still waiting: <session> | an approval has been waiting (15 minutes by default) and nothing can continue until you answer | answer it |
| Approval handled | the approval was answered: by you here, in the other app, or in the browser. The earlier message is edited to say which | nothing |
| Finished: <session> | a top-level session finished its turn; the text is the agent's last answer, shortened | `/send` a follow-up |
| Error: <session> | a session reported an error | open it in the browser |
| Gateway started | the gateway (re)started; events during the gap were not reported | nothing |
| Unauthorized ... | someone not on the allowlist tried to use the bot | check who it was |
| Mute ended: ... | a mute you set has ended | read what you missed; re-shown approvals follow |
| Problem: Turnstone | Turnstone has not answered for a while (90 seconds by default) | look at the NAS / Dockge |
| Problem: The AI model | a node reports its model backend as unhealthy, or no node is reachable | look at the model server |
| Problem: The connection to Turnstone's event stream | the gateway lost the live stream; it keeps retrying and the 10-second poll still finds approvals | usually fixes itself |
| Still failing: ... | the same problem is still there (repeated every 30 minutes by default) | |
| Back: ... | it works again, and how long it was broken | nothing |
| A session has been failing ... | a session has been busy with no change for 30 minutes | open it in the browser |

## Silencing notifications: `/mute` and `/unmute`

**A mute covers the app you type it in, and nothing else.** Muting from Discord silences Discord; Telegram keeps
notifying you until you open Telegram and mute there too. You cannot reach into another app from here.

Four ways to use it. The session and the number of minutes are both optional:

| What you type (in Discord) | What it does |
| --- | --- |
| `/mute` | everything **on Discord**, until you unmute |
| `/mute 30` | everything **on Discord**, for 30 minutes |
| `/mute Docs Index Setup` | only that session, **on Discord**, until you unmute |
| `/mute Docs Index Setup 45` | only that session, **on Discord**, for 45 minutes |

`/unmute` is the same in reverse, and also only here: `/unmute` lets everything through again on this bot,
`/unmute Docs Index Setup` only that session. A number means nothing there and is ignored.

Why per app, and not everywhere at once: the everywhere version is the dangerous one. If `/mute` on Discord
silences only Discord, Telegram keeps talking and you can tell you are still covered. If it silenced everything,
you would be in total silence with nothing left to remind you. That is not hypothetical - on 2026-11-16 a mute
with no end time ran for two and a half hours across three failed sessions before anyone noticed.

Every reply tells you what is still talking, so you never have to guess:

    Everything here is muted with no end time, on discord only. telegram still notifies you;
    mute there separately. Nothing in Turnstone changes: agents keep running and approvals keep waiting.

In Discord both are slash commands with two optional fields, `session` (pick from the running sessions) and
`minutes`. Discord keeps those fields separate, so after typing `/mute` press Tab or click to choose which field
you are filling. Typing `/mute 2` and nothing else still works: a bare number is read as the minutes. In Telegram it is one line, and **the last word is the time if it is a number**, so a session name with
spaces works: `/mute Docs Index Setup 45`.

### What muting does and does not do

- It silences **messages to you**. Nothing changes inside Turnstone: agents keep working, and an approval request
  keeps waiting exactly as it would have.
- **Approval requests are silenced too.** That is the point of a mute, but it means an agent can sit blocked
  without you hearing about it. So when the mute ends, the gateway tells you what it held back and **shows every
  approval that is still waiting all over again**. Nothing is lost, only delayed.
- Replies to your own commands always come through. `/status` works while muted and shows what is muted and for
  how much longer.
- A mute survives a restart of the gateway.
- Muting a session and muting the whole channel can both be on at once. If a session mute ends while the channel
  is still muted, you hear nothing yet; what it held back is reported when the channel mute ends.
- The "mute ended" summary itself can never be muted.
- The summary, and the approvals that are shown again, go **only to the channel that was muted**. The other apps
  were never silenced, so they already have those cards and must not get a second copy.

When the mute ends you get one message like:

    Mute ended: Everything
    Everything was muted on discord for 42 minutes, until you unmuted. 5 notifications were held back:
    1 approval required, 3 job finished, 1 job failed. 1 approval is still waiting and it is shown again now.

## Answering an approval from your phone

When a tool call really waits for you, the message carries three buttons. Whatever you press, the gateway
sends your decision to Turnstone and then edits the message so you can see what happened.

| Button | What it does |
| --- | --- |
| **Approve** | lets this one tool call run |
| **Deny** | refuses this one call. The agent is told and carries on with something else |
| **Always approve** | approves this call AND every future call of the same tool, in sessions of your Turnstone user |

Two of them ask for a second tap, because they are easy to regret:

- **Always approve** always asks. It creates a lasting rule: "always approve `bash`" means every later `bash`
  command runs without asking. The gateway tells you which tool it is about, you press the button again within
  two minutes, and afterwards you get a separate message recording the rule. Undo it in the Turnstone console.
- **Approve** asks only when the judge recommended DENY. You can still overrule the judge; it just takes the
  second tap.

**Deny never asks.** Refusing is always safe and immediate.

Other things worth knowing:

- **First answer wins.** If you answer in the browser, or in the other app, the message here is edited to
  "Approval handled" and the buttons stop working. A late tap answers "Too late" and changes nothing.
- **Always approve needs your own session.** It only works for sessions started by the gateway's Turnstone user.
  For somebody else's session the button is not shown, and pressing an old one is refused.
- **If anything goes wrong** (Turnstone unreachable, an error, the token not allowed) the gateway says so and
  changes nothing. You can always answer in the browser instead.
- **Every decision is recorded** in the gateway's audit log: who pressed what, from which app, for which session.
- **The gateway never decides by itself.** If you never answer, the request simply keeps waiting. There is no
  timeout that approves or denies anything.

## When something breaks

The gateway watches Turnstone, the nodes, the model backend, its own connection and its own storage. A check has
to stay bad for a while before you hear about it (90 seconds for Turnstone itself by default), so a restart of one
node or a short network blip says nothing. While a problem lasts you get a reminder every 30 minutes, and when it
clears you get one message saying it is back and how long it was broken.

If the gateway is restarted during an outage it neither repeats the alert nor forgets it.

When Turnstone itself is unreachable, everything that goes through it fails at the same time. You get **one**
message about Turnstone, not one per check; the others stay quiet until Turnstone answers again. A problem that
stands on its own, say the model backend failing while Turnstone is fine, still gets its own message.

Everything about this is in `config/config.yaml` under `checks:`: whether a check runs at all, how often, how many
failures before the first message, and how often to repeat. Two checks are off by default because they cost
something: asking the model to actually generate a word, and checking the judge model.

`/status` always shows the current state, and `http://192.0.2.10:8787/health` shows every check as JSON for
monitoring tools.

## What is not there yet

- Stopping, closing or resuming sessions, and starting or restarting servers: not built. Use the browser.

## When something does not work

| What you see | Meaning |
| --- | --- |
| Discord shows no `/new` etc. when you type `/` | the bot was invited without the "applications.commands" scope; invite it again with it. Messages and buttons still work. The gateway log says so at start. |
| "You are not allowed to use this." (Discord) / no answer at all (Telegram) | your user id is not on the allowlist |
| "Commands are not available right now" | the gateway has no connection to Turnstone (token or network); see `http://192.0.2.10:8787/health` |
| "Turnstone refused or is not reachable: ..." | Turnstone answered with an error; the text after the colon is its reason |
| "'x' matches N sessions" | be more specific or use the id from `/sessions` |
| No "Finished" message for a child agent | by design; only top-level sessions report (config switch above) |

## Managing a bot from chat (v2.0)

These work only for an admin of the bot you write to (`bot_admin_id`). Everyone else gets a plain
refusal and nothing is changed. See the glossary in README.md.

| Command | What it does |
| --- | --- |
| `/admin` | shows who may approve on this bot. `add <id>`, `user <id>` and `remove <id>` change it |
| `/approvals` | shows where approval cards go. `/approvals group` puts them where everybody on this bot sees them; `/approvals direct` sends them privately to this bot's admins. If no admin can be reached privately, the card goes to the group: an approval is never dropped |
| `/config` | shows what is running now: the bots, their people, the phraser (status only, never its address) |
| `/reload` | reads `config/config.yaml` again. If it has a mistake nothing changes. The answer lists what took effect and what still needs a restart |

`/mute` and `/unmute` act on **this bot only**; the same person's other bots are not silenced.

If a button says *Always approve is not available*, the run was started by somebody else.
Turnstone allows *Always* only to whoever started the run.
