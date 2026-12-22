# AI models: connections and jobs

Everything about AI is in one place: **Jarvis → AI models**.

A **connection** is one AI with its address, key and model. Save as many as you like. A **job** points to one
of them, so changing who does a job is one click. Nothing is reloaded and nothing is lost.

| Job | What it does | Without one |
|---|---|---|
| **Writes automations** | Suggestions, set-up and fixes on request | Jarvis only collects and does statistics |
| **Runs live control** | Decides what devices do when something happens | The built-in local model |
| **Backup writer** | Writes the automation live control asks for when the first AI is off or fails | Live control says it could not be written |

| Kind | Jobs | Needs |
|---|---|---|
| Gemini Decisions | live control | API key |
| Decision server | live control | address; key and model if the server wants them |
| Ollama | all | address if it is on another computer |
| OpenAI, Anthropic, Google | all | API key |
| OpenAI-compatible (LM Studio, vLLM, llama.cpp, OpenRouter, Groq, ...) | all | address |
| Home Assistant AI Task | all | an `ai_task.*` entity |

**Test** makes a real, harmless request. A decision model decides about a made-up room with three lamps, and the test
says so when it is too slow for live control. **Show models** asks the server which models it has.

## Keys

- Stored in Home Assistant's `.storage`, readable only by the Home Assistant user. The panel never gets them
  back, only whether there is one.
- A key belongs to the address it was entered for. Change the address and you enter the key again.
- Over plain `http` a key is only sent to an address on your own network. Decision servers outside your
  network always need `https`, because they get the state of your rooms.
- Use IP addresses for servers at home. Names ending in `.local` often cannot be resolved inside Home Assistant.

## Your own decision server

Jarvis sends `POST <address>/v1/systemone`, with `Authorization: Bearer <key>` if there is a key:

```json
{
  "model": "optional",
  "state": {"what_just_happened": "...", "room": {"name": "Kitchen", "someone_in_it": true}},
  "questions": {
    "a": {"type": "noul", "instructions": "Switch on Counter lights?", "criteria": {"true": "...", "false": "..."}},
    "b": {"type": "score", "instructions": "How bright?", "criteria": ["10%", "50%", "100%"]},
    "c": {"type": "choice", "instructions": "Move the blinds?", "criteria": {"keep": "...", "close": "..."}}
  }
}
```

and expects within 8 seconds:

```json
{"answers": {
  "a": {"noul": 0.88},
  "b": {"score": 1.4, "confidence": 0.7},
  "c": {"choice": "close", "probabilities": {"keep": 0.15, "close": 0.85}}
}}
```

`noul` is the probability of yes. `score` is a position on the scale, and may fall between two steps. Answers that
do not fit the question are ignored, and redirects are refused.

Try it on made-up rooms: `python scripts/try_decisions.py decision_server --url http://192.168.1.20:8000`

## Adding a kind of model

A model that speaks another protocol needs a subclass of `DecisionClient` with one method (`_answer`) in
`realtime/deciders/`, an entry in `TYPES` in `connections.py`, and a line in `build_decider`.
The panel builds its form from `TYPES`.
