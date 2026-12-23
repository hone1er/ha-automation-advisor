# Live control

Live control switches devices by itself, right when something happens in a room. It is experimental
and off by default. Code: `custom_components/automation_advisor/realtime/`.

```
something happens ─► decision model ─► safety check ─► device
in a room            (the one you pick)                  │
                           ▲                             ▼
                           └── what people kept or undid ┘
                                                         │
                           "should this be an automation?" ─► the AI that writes automations ─► you approve
```

## Who decides

Pick it under **Live control → Decided by**. Switching takes effect at once and keeps everything else.

| | How it decides | Speed* | Good to know |
|---|---|---|---|
| **Built-in local model** (default) | Rules per room, adjusted by what people do | under 5 ms | No server and no cloud. Lights, blinds, fans, heating, media |
| **Gemini Decisions** | Google's decision model | 0.18 s | Cloud. About $0.10 per million input tokens |
| **Decision server** | Any server that answers `POST /v1/systemone`, like Ollama with a decision model | about 2 s at home** | At home or in the cloud |
| **Any LLM** (Ollama, OpenAI, Anthropic, Google, ...) | Answers the same questions as JSON | 4 to 5 s | Its percentages are its own guess. Try it in Shadow mode first |

\* Median on made-up rooms from a Mac: Gemini Decision 2, and as LLMs Gemini Helium (5.3 s) and qwen3:14b on
an M1 with 16 GB (3.8 s, first answer 21 s). In that test qwen3:14b said "make it an automation" 85% of the
time whether it had happened once or 30 times. Try your own:
`python scripts/try_decisions.py --help`.

\*\* T-Decision-1 (4B) in Ollama on that M1, for a room with six devices ([how](connections.md#a-decision-model-in-ollama)).
It did the same as Gemini in 3 out of 4 new situations, but was poor at picking a brightness. That makes it a good
backup rather than a first choice.

The rest of this page is about a connected model, unless it says otherwise.

## What it decides

For each device in the room the model walks a small tree:

```
Switch on Counter lights?
  yes ─► How bright?
         How long after the last motion does it go off? (one answer: it stays on)
  no  ─► nothing
```

All questions go in one request; only the answers on the branch that was taken count. Which lamps go on and how
bright is decided per lamp. When they go off is decided once for the room: all its lamps share one delay, chosen at
switch-on and used when the room empties without asking again. Fans, TVs and plugs (also plugs shown as a light)
have their own delay, and so does a lamp you mention by name under **What it should know**.

Brightness and delay are positions on a scale. When the model clearly means one step, that step is used, so "always
100%" gives 100%; otherwise the result lies between the likely steps.

A group of lamps, like the ones a Hue bridge makes for its rooms, is not a device of its own when the lamps in it have
a room: they are decided about, the group is not. If all of them are in another room than the group, the motion
sensors next to the group count for that room too.

| Device | Decisions | Allowed at first |
|---|---|---|
| Lights | on, off, brightness, switch-off delay | yes |
| Fans | on, off, speed, switch-off delay | yes |
| Blinds and curtains | open, close, half open | yes |
| Heating and cooling | on, off, mode, temperature (16-26 °C) | yes |
| TVs and speakers | off or pause after the room empties | yes |
| Plugs and switches | on, off, switch-off delay | no: only logged, because nobody knows what is plugged in |

It is asked when: presence starts or ends, a door or window opens, it gets clearly darker, temperature or
humidity shifts, media starts or stops, the sun rises or sets, the first person arrives or the last one leaves.
Only devices with a room in Home Assistant take part.

## Who may act

From coarse to fine; the most careful one wins, except that a device set to **Acts** may act before its whole
kind does (one plug, for example).

| Setting | Where |
|---|---|
| Live control on or off | the switch at the top, `switch.automation_advisor_ai_control` |
| **Shadow mode**: decide and write down, switch nothing | the second switch, `switch.automation_advisor_ai_control_shadow_mode` |
| Kinds of devices | **May switch** |
| One room: **Acts**, **Shadow**, **Paused** | next to the room |
| One device: **Acts**, **Shadow**, **Paused** | next to the device |
| Never look at a device | **Configure → Ignore these entities** |

Anybody may switch live control off or Shadow mode on. Only an administrator (or an automation) may do the opposite.
Home mode can be changed by everybody.

## Always true, whichever model decides

- A plug that Home Assistant shows as something else ("Show as" light, fan, lock, ...) counts once, as what it is
  shown as. The hidden plug itself is never switched.
- Locks, alarms, garage doors and gates are never touched, nor plugs named like a fridge, freezer, server,
  router, pump or medical device.
- Only a real change counts as somebody changing it. A lamp that reports again, or comes back online, does not.
- A device somebody just changed by hand is left alone for 5 minutes; if they undid what live control did, for 30.
- A device that people keep undoing is only logged for 6 hours.
- Devices that one of your enabled automations controls are left to it (**Configure**, on by default).
- An answer that was not among the options, or is less sure than the limit you set (60%), changes nothing.
- 8 seconds after a command the device is checked. It is told once more, then reported under **Recent decisions**.

## What it learns from

Every decision is kept with its inputs and what people did next. The recent ones of the room go along with the
next question, and so does what you write under **What it should know**. Write one wish per line: a line that names
a room only goes along for that room, the others for every room. The model itself is not trained: nothing you write
or do changes it for anybody else, and it knows nothing about your home between two questions. The built-in model adjusts its own
probabilities instead, once a day and on **Learn from history**.

## Should this be an automation?

After an action the model sees how often it did this, on how many days, and how often people undid it. On yes, the
AI that writes your automations gets the recorded decisions and writes one; if it fails or is off, the backup
writer does. It must do what was decided, passes the same checks as every suggestion, and waits under
**Suggestions** for your click.

## When it does not ask

A question costs time and, with a cloud model, a little money, so it is only asked when there is something new:

- A light that is already on is not asked about when somebody moves. When the room empties, the switch-off
  delay chosen earlier is used.
- One request per room, not per device, and a lamp that is also in a group is asked about once.
- An answer about a device holds for 30 minutes, whichever sensor saw you. Walking back and forth past three
  sensors is one question.
- It asks again at once when the situation changes: home mode, intents, who is home, sunrise and sunset, clearly
  more or less light, your notes, or a person undoing what it did.
- One brightness, temperature or humidity sensor counts as news at most every 10 minutes.
- "Should this be an automation?" is asked at most once a day for the same devices.

- "Should this be an automation?" is not asked while the model does not answer; its backup has no say in that.

## A model at home

A computer at home reads far slower than a data centre, so a model there gets less to read:

- Lamps that are alike are one question and get the same answer.
- It does not hear about other rooms, and gets at most five earlier moments: those that are about this event.
- It gets one request at a time. Somebody walking in goes before everything else.

Together with a server that reads the room once for all questions, this took T-Decision-1 from about 30 seconds to
2 for the room above.

## When the model does not answer

Pick a backup under **Settings → When it does not answer**: another connection, for example a model at home behind
one in the cloud, or the built-in model. Then this counts, in this order:

1. **What the model itself decided** the last time somebody walked in with about the same light, at about the same time
   of day (within 3 hours), with the same home mode and the same wishes. If people undid that, it is not repeated.
   For a room that empties: the switch-off delay it chose there last time.
2. **The backup.** It is asked when the first model fails, or has not answered after 1.5 seconds (or twice its usual
   time, if that is longer). The first answer counts. A first model at home gets all the time it needs.

Meanwhile a backup at home works out in advance what happens when somebody walks into a room, so that nobody waits
for a slow computer. It is also tried every 6 hours, and the panel says so when it does not work.
Who decided is in **Recent decisions**.

Without a backup nothing new is switched on. If somebody just walked in, it asks again for about 15 seconds, but after
three failures in a row it waits a minute.

Either way, planned switch-offs still happen. The history shows once per room that nobody could decide. You get a
notification after 5 minutes, or at once when the key is refused, and
`binary_sensor.automation_advisor_decision_model_online` turns off.

## Taking over an automation

**Hand over an automation…** turns the automation off (it is never deleted) and lets live control do its job.
**Take back** turns it on again. With the built-in model you can first replay it on your history.

## Inside

| File | What it does |
|---|---|
| `brain.py` | Turns events into questions, answers into actions, keeps the switch-off plans |
| `tree.py` | The questions, and how answers become a plan. No I/O |
| `moments.py` | What makes two moments in a room alike. No I/O |
| `deciders/` | One client per kind of model. `base.py` has the limits, retries and pauses they share |
| `engine.py` | The built-in model's hot path, and the guards every action passes |
| `handoff.py` | From repeated decisions to an automation |
| `context.py` | The live state of the home as features |
| `bootstrap.py`, `rdm.py`, `models.py`, `training.py` | The built-in model: rules from your devices, the decision graph, learning |
| `policy_llm.py`, `dsl.py` | "Teach it": the LLM proposes rule templates, never code |
| `simulator.py` | Replays recorded history through the real engine |
| `controller.py` | The Home Assistant side: settings, start and stop, status |
