# Live control decided by Gemini Decision 2

Status: experimental, since v0.8.0. Off by default; the local model stays the default decider.

## What happens

```
sensor change -> one question set about that room -> safety guards -> device
                                                         |
                                  "Should this be an automation?"
                                                         | yes
          your AI provider (or Gemini Helium) writes it from the recorded decisions -> Suggestions tab
```

For each device in the room, Gemini answers a small tree of questions:

```
Switch on Counter lights?
  yes -> How bright?
         How long after the last motion does it go off? (one of the answers: it stays on)
  no  -> nothing
```

All questions go in one request, because a request per step would triple the wait. Only the answers
on the branch that was taken are used. When the room empties, the delay chosen at switch-on is used
without asking again, for up to an hour. It is asked again if someone disagreed, your wishes changed,
or something changed for the whole house (sunset, home mode, everyone left).

"Switch on?" and "how bright?" stay separate on purpose. Merged into one question, Gemini switched
things on more readily: a second kitchen light at 3 am went from 28% to 67% yes. Merging them saved
tokens but no time.

## What it can operate

| Device | Decisions | Carried out by default |
|---|---|---|
| Lights | on, off, brightness, switch-off delay | yes |
| Fans | on, off, speed, switch-off delay | yes |
| Blinds and curtains | open, close, half open | yes |
| Heating and cooling | on, off, mode, target temperature (16-26 C) | yes |
| TVs and speakers | off (or pause) after the room empties | yes |
| Smart plugs and switches | on, off, switch-off delay | no: logged only |

Smart plugs start as logged only because Gemini cannot know what is plugged into them. Click
**switch: shadow** under **Live domains** to let it act. Plugs named like a fridge, freezer, server,
router, pump or medical device are never touched. Only options a device supports are offered.

Appliance lights that show up as lights, such as a 3D printer's, are included. Exclude them under
**Configure** -> **Excluded entities** if you do not want them switched.

Eight seconds after a command, the device's state is checked. If it did not respond, the command is
sent once more. If that fails too, it shows in **Recent decisions**, and Gemini is told next time. A
switch-off that failed is tried again after 5 minutes.

**Decided by Gemini:** whether to act, brightness or level, whether to switch off, and after how long.

**Fixed in code:**
- Which sensor changes are worth asking about: presence starting and ending, a door or window opening,
  a clear drop in light, temperature or humidity shifts, media, sunset and sunrise, and the first
  person arriving or last one leaving.
- The range of possible answers: 10-100 % brightness, 30 seconds to 2 hours or "stays on".
- How sure Gemini must be before anything changes (60 %, adjustable).
- The safety guards. Locks, alarms, garage doors and gates are never touched; a device someone just set
  by hand is left alone; devices that an enabled automation controls are left to it (a setting under
  **Configure**, on by default).

## What it learns from

Each decision is stored with its inputs and what people did next: kept, undone, or switched by hand.
The recent ones for the room go along with the next question. So do your own words from
**What Gemini should know**, for example "The kitchen lights stay on too long after motion clears".
Within 10 minutes the same situation reuses the last answer, unless someone disagreed with it.

## Should this be an automation?

After an action, Gemini sees how often it happened, on how many days, at what times and levels, and how
often people undid it. On yes, the AI provider set up in the integration gets the full table of
decisions and writes the automation. It waits under **Suggestions** for your
click. Once you enable it, live control leaves those devices to it (same setting).

The AI set up in the integration writes it, for example Ollama on a computer at home. If none is set up
or it fails, Gemini Helium does it with the same key. Besides the usual checks, the automation must do
what was decided: start on the presence sensor, not switch on and straight off again, and switch off if the
decisions did. A result that fails gets one repair attempt before the next AI is asked. That can be switched off in **Gemini settings**.

## Set it up

1. Create a Gemini API key in Google AI Studio.
2. **Live control** tab -> **Gemini settings** -> paste the key -> **Save key**. If Google is already the
   integration's AI provider, that key is used.
3. **Decided by** -> **Gemini Decision 2**.
4. Switch on **Shadow mode** for a day and read **Recent decisions**, then switch it off.
5. Turn off the automations for the rooms you want it to control. With the default setting it does not touch
   their devices otherwise.

## When Gemini does not answer

Nothing new is switched on. If someone just walked in, it asks again for about 15 seconds. Lights that
were already on still go off after the delay Gemini chose earlier. You get a notification after 5 minutes,
or at once if the key is refused. **Let the local model decide while Gemini can't be reached** is an
optional fallback, off by default.

## Speed, cost, privacy

- Measured from a Mac with made-up rooms: 0.18 s typical in the latest runs, 0.55 s in earlier ones, 0.76 s
  at the slowest. A Raspberry Pi and your connection may differ; the panel shows the real figure.
- Those requests averaged about 650 tokens. Real rooms with history are larger. At $0.10 per million input
  tokens, 1,000 requests of 1,500 tokens cost about $0.15. The panel shows today's use.
- Requests are capped at 100 a minute.
- What is sent to Google: see [Privacy](../README.md#privacy).

Try it on made-up rooms: `GEMINI_API_KEY=... .venv/bin/python scripts/try_gemini.py`
