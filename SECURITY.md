# Security

## Reporting a problem

Please do **not** open a public issue. Use GitHub's private reporting: **Security → Report a vulnerability** on this
repository.

## Who can do what

- The panel and its whole API are for administrators only. The actions (`automation_advisor.*`) can be called by
  administrators and by automations.
- Suggestions change nothing until an administrator accepts them. The automation is checked again at that moment.
- Everybody may switch live control **off** or Shadow mode **on**. Only administrators and automations may do the
  opposite. Home mode can be changed by everybody, like a light.

## What an automation may contain

An automation from an AI, or edited in the panel, must pass `security.py` and Home Assistant's own validator:

- **Only listed actions** (`ALLOWED_ACTIONS`). Everything else is refused at every nesting level, including actions that
  Home Assistant adds in the future. Not on the list, among others: unlocking, disarming, opening valves, shell and
  Python scripts, REST commands, MQTT, events, restarts, backups, and switching automations on or off.
- **Only listed kinds of steps**, each with only its own fields. No device actions, blueprints, or `service_template`.
- **No templates**, no `!include` or `!secret`, and only entities, devices and rooms that exist.
- **No opening of garage doors and gates**, whether they are named directly, by device, by room or by a generic action.
  They are recognised by device class and by the names of entity, device and room. Scripts, scenes, buttons and plugs
  whose names suggest unlocking or opening are refused as well.

The description on a card is made from the automation itself and names every step. Steps it does not know are shown as they
are.

## What live control may do

- Only lights, plugs, fans, blinds, heating and media. Never locks, alarms, garage doors or gates, nor plugs named
  like a fridge, server, router, pump or medical device. This is checked for each single command, whichever model decided.
- A model can only pick from the answers it is offered. Unknown options, levels outside the scale and numbers that
  are not finite count as no answer.
- Plugs are only logged until you allow them. A device someone just set by hand is left alone.
- At most 100 questions per minute (30 for general AIs), so a broken sensor cannot run up a bill.

## Keys and network

- Keys and tokens are kept in Home Assistant's `.storage`, in files only the Home Assistant user can read. They are never
  sent to the panel, and are masked in logs, errors and diagnostics.
- A key only goes to the address it was entered for. Change the address and it has to be entered again. The same goes for
  the token of another Home Assistant.
- Over plain `http`, keys are only sent to addresses on your own network. A decision server outside it always needs
  `https`.
- Addresses with a user name, cloud metadata addresses and unusual spellings of IP addresses are refused. Redirects are not
  followed.
- The activity log (`.storage/automation_advisor.db`) stays on your system, readable only by the Home Assistant user.

## Text from outside

Names of devices, rooms and automations can come from anywhere, for example from a neighbour's Bluetooth device. They are
cleaned before they go into a prompt, marked as data there, escaped in the panel, and cannot contain links in
notifications. An AI that is fooled anyway still has to get past the checks above and your click.

## Known limits

- Host names are not resolved before use. A name that points to an internal address is only caught when it is written as
  an address.
- Garage doors, gates and plugs that must stay on are recognised by device class, and by names that are mostly English. Give
  yours a device class, or put them under **Ignore these entities**.
- What a script or scene does is not looked into; only its name is checked.
- `scripts/ollama_lan.sh start` lets every device on your network use Ollama without a password, until you run `stop`. Never
  open port 11434 to the internet.
- For another Home Assistant, use a separate token, and leave **Allow changes on the connected Home Assistant** off unless
  you need it.
