# Known bugs and limitations

- Deny, Always approve (including the second tap) and a late tap on an answered request were tested only against a simulated Turnstone.
- A real Turnstone outage, a message from an unknown Telegram user and a network cut while sending to Discord were not tested live.
- Always approve applies to the whole tool, not to one command.
- Sessions cannot be stopped, closed or resumed from chat.
- The gateway token needs write access to Turnstone.
