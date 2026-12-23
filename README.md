# Jarvis: AI for your Home Assistant

A custom integration for [Home Assistant](https://www.home-assistant.io/) that does two things:

1. **It writes automations for you.** Jarvis studies how your home is really used, suggests new automations, fixes
   the ones that misbehave and sets up new devices when you ask. Each one is checked against your devices and
   replayed on your own history before you see it. Nothing changes without your click.
2. **It can run the house itself** (live control, experimental, off by default). When something happens in a room, a
   decision model decides what to do with the lights, blinds, fans, heating and media there. What it keeps doing
   the same way becomes a suggestion for a normal automation, which then runs without any AI.

**Bring your own AI.** Use a model at home (Ollama, LM Studio, vLLM, llama.cpp), in the cloud (OpenAI, Anthropic,
Google, OpenRouter, ...) or one that Home Assistant already has. Save several and switch with one click.

![How Jarvis runs a home](docs/architecture.svg)

## Requirements

- Home Assistant 2025.9 or newer. Tested on 2025.9.4 and 2026.10.4.
- An administrator account: the Jarvis panel is for administrators.
- An AI, for suggestions. Live control also works without one, with a small model built into the integration.

## Install

**HACS:** ⋮ → Custom repositories → add this repository as type **Integration** → install **Automation Advisor** →
restart Home Assistant.

**By hand:** download `automation_advisor-<version>.zip` from the [latest release](../../releases/latest), unzip it, and
copy the folder to `config/custom_components/`. Restart Home Assistant. Step by step for a Raspberry Pi:
[INSTALL_PI.md](INSTALL_PI.md).

Then:

1. Settings → Devices & services → **Add integration** → **Automation Advisor** → **This Home Assistant**.
2. Open **Jarvis** in the sidebar → **AI models** → **Add a connection**.
3. **Suggestions** → **Analyse now**. The first run reads up to 10 days of history from Home Assistant.

### A model on your own computer

With [Ollama](https://ollama.com) on a Mac with 16 GB or more, or a PC with a recent graphics card:

```bash
ollama pull gemma4:12b-it-q4_K_M          # about 8 GB; qwen3.5:9b-q4_K_M is lighter, with fewer usable ideas
scripts/ollama_lan.sh start               # macOS: lets your network reach it, prints the address; stop when done
```

Elsewhere: `OLLAMA_HOST=0.0.0.0:11434 ollama serve`. If that computer is not always on, set
**Configure → Analyse every** to 0, so Jarvis only asks when you press **Analyse now**.

## Using it

### Suggestions

| You want to | Do this |
|---|---|
| Get ideas from your habits | **Analyse now**, or wait for the daily run |
| Understand one | It says what it does, why, and how it would have gone on your history. **Exact steps** come from the YAML itself |
| Change it first | **Change with Jarvis** (*"wait 15 minutes instead"*) or **Edit YAML** |
| Apply or undo it | **Create & enable**; later **Roll back** under **Applied**, where you also see how well it works |
| Fix an automation | **Fix an automation…**, and say what goes wrong |
| Set up a remote, sensor or idea | **Set something up…**; Jarvis maps the device's real button events |
| Teach it your taste | 👍 and 👎 |

### Live control

![Live control](docs/live-control.png)

Start with **Shadow mode**: it decides and writes down what it would do, but switches nothing. Read **Recent
decisions** for a day, then switch it off. You choose what may act by kind of device, by room and by device.
By default it leaves devices alone that your automations control. Locks, alarms, garage doors and gates are
never touched.

Details: [docs/live-control.md](docs/live-control.md)

### AI models

One page for every AI. Four jobs each point to a saved connection: who **writes automations**, who **runs live
control**, and a **backup** for each of them.

For live control a real decision model works best: Gemini Decisions answered in 0.18 s in our tests, general
AIs in 4 to 5 s. You can also connect your own decision server, or use one at home (Ollama can be one) as the
backup for when the internet is down.

Details and the server protocol: [docs/connections.md](docs/connections.md)

## Settings

AI is set up in the panel. The rest is under Settings → Devices & services → Automation Advisor → **Configure**:

| Option | Default | |
|---|---|---|
| Analyse every | 24 h | 0 = only when you press **Analyse now** |
| Look back over | 14 days | Longer finds weekly habits, reacts more slowly |
| Minimum times a pattern must happen | 5 | On at least 3 different days |
| Minimum confidence | 0.6 | Share of your actions the pattern must explain |
| Undo window | 90 s | Reversing something within this time counts as "you undid it" |
| Keep dismissed suggestions for | 30 days | Not suggested again meanwhile |
| Privacy mode | standard | **Anonymized** hides people and trackers from the AI that writes automations |
| Ignore these entities | none | Never logged, suggested or switched |
| Live control: leave devices my automations control alone | on | |
| Live control: lights off after a room is empty for | 10 min | Built-in model only |

**Actions for your automations:** `automation_advisor.run_analysis`, `decide`, `set_intent` (for example "keep the living
room on for 3 hours"), `clear_intent` and `set_room_mode`. Only administrators and automations can call them.

**Entities:** the number of waiting suggestions, live control on/off, Shadow mode, home mode, and whether the decision
model is answering (with the name and state of its backup).

## Privacy

What leaves your home depends on the connection you pick for each job. The panel marks every connection
**At home** or **Cloud**.

- **AI at home, or none:** nothing leaves your network.
- **A cloud AI writes automations:** it gets a summary of your home: entity IDs, names, rooms, automations and when things
  were switched. **Anonymized** replaces people and trackers by neutral names, and puts them back afterwards.
- **A cloud model runs live control:** every time something happens in a room it gets that room's state: room and device
  names, what is on, which rooms are occupied, how many people are home (not who), time, weather, recent changes and
  what you wrote for it. No entity IDs. **Anonymized** does not change room and device names. The panel asks before
  you switch to such a model.
- What a provider does with it is in its terms. Google may use requests on its free tier to improve its products.

## Good to know

- Only automations made in Home Assistant's editor (in `automations.yaml`) can be changed. For the others Jarvis suggests
  a new one.
- Jarvis only writes automations made of a [fixed list of actions](SECURITY.md). It refuses templates, blueprints,
  device actions, events, `mqtt.publish` and `remote.send_command`, also when you edit the YAML in its panel.
  Use Home Assistant's own editor for those.
- "By hand" means "not by Home Assistant". Schedules inside another hub look like someone doing it by hand.
- Home Assistant forgets who caused a change in its history. That is why Jarvis keeps its own log
  (`.storage/automation_advisor.db`), and why it gets better after a few days.

**Updating from 0.8:** your AI settings move to **AI models** by themselves. Before you go back to an older version, note
your keys: 0.8 does not read the new place.

**Trying it without installing it at home:** `scripts/mac_advisor.sh` starts a separate Home Assistant on your Mac
that reads your real one (**Another Home Assistant on my network**, read-only by default).

## Security

See [SECURITY.md](SECURITY.md) for how Jarvis protects your home and how to report a problem privately.

## Development

```bash
uv venv --python 3.13 .venv
uv pip install --python .venv "pytest-homeassistant-custom-component==0.13.281" \
    "home-assistant-frontend==20250903.5" ollama "pycares<5"
.venv/bin/python -m pytest tests -q
```

| In `custom_components/automation_advisor/` | |
|---|---|
| `manager.py` | The centre: schedule, suggestions, accept, roll back |
| `connections.py`, `providers.py` | Saved AI connections and their jobs; one client per LLM provider |
| `collector.py`, `archive.py` | The log of what happened and who caused it |
| `analysis.py`, `backtest.py`, `learning.py` | Finding habits, replaying on history, learning from outcomes |
| `digest.py`, `llm.py`, `describe.py` | What the AI is told, what it answers, and what that means in plain words |
| `security.py`, `safety.py` | What an automation may contain; what live control may touch |
| `automations.py`, `sources.py` | Reading and writing automations, here or on another Home Assistant |
| `realtime/` | Live control, see [docs/live-control.md](docs/live-control.md#inside) |
| `websocket.py`, `frontend/` | The panel and its API (plain JavaScript, no build step) |

Release zip:

```bash
cd custom_components && zip -r ../automation_advisor-$(python3 -c "import json;print(json.load(open('automation_advisor/manifest.json'))['version'])").zip automation_advisor -x "*/__pycache__/*"
```

MIT licensed, see [LICENSE](LICENSE).
