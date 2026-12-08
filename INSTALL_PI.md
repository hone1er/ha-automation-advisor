# Installing Jarvis on a Home Assistant Pi (AI on a Mac or Cloud)

**Where things run:**
- **On the Pi:** Jarvis (`automation_advisor`), inside Home Assistant. It reads the Pi's own activity, including who did what.
- **On the Mac (or Cloud):** The AI model — either local Ollama on your Mac (only when you run an analysis), LM Studio/vLLM on a LAN machine, or a cloud provider (OpenAI, Anthropic Claude, Google Gemini).

**Requirements:** Home Assistant OS 2025.9 or newer on the Pi. If using local Ollama on your Mac, install Ollama with `gemma4:12b-it-q4_K_M` and clone this repository on the Mac for `scripts/ollama_lan.sh`: `git clone` it anywhere (`<repo>` below means that folder).

Each step says where it happens: **[Pi]** means in Home Assistant's web page (from any browser, e.g. `http://homeassistant.local:8123`); **[Mac]** means on the Mac itself.

---

## Step 1 — Make a backup [Pi]
Settings → System → Backups → **Backup now**.

## Step 2 — Install the "Samba share" add-on [Pi]
The add-on makes the Pi's configuration folder appear as a network drive, so the Mac can copy the integration onto it. (If you install via HACS instead, you can skip Steps 2–4.)

1. Settings → **Add-ons** → **Add-on store** (bottom right).
2. Search **Samba share**, open it, click **Install**.
3. When it is installed, open its **Configuration** tab:
   - **Username:** e.g. `homeassistant`
   - **Password:** a password of your choice (this is only for the network drive)
   - Click **Save**.
4. Go back to the **Info** tab and click **Start**.

## Step 3 — Download or build the integration zip [Mac]
- **From GitHub Releases (recommended):** Download `automation_advisor-<version>.zip` from the repository's **Releases** page, open your `Downloads` folder in **Finder**, and double-click the zip file. A folder named `automation_advisor` appears next to it.
- **Or build from your cloned repo:** Run in Terminal:
  ```bash
  cd <repo>/custom_components && zip -r ../automation_advisor-$(python3 -c "import json;print(json.load(open('automation_advisor/manifest.json'))['version'])").zip automation_advisor -x "*/__pycache__/*"
  ```
  Then unzip `<repo>/automation_advisor-<version>.zip` to get the `automation_advisor` folder.

## Step 4 — Connect the Mac to the Pi's drive and copy the folder [Mac]
1. Click on the desktop or a Finder window so that **Finder** is the active app.
2. In the menu bar at the top of the screen, click **Go** → **Connect to Server…** (or press **⌘K**).
3. Type `smb://homeassistant.local` and click **Connect**.
   - If that is not found, use the Pi's IP address instead, e.g. `smb://192.168.1.50` (check Settings → System → Network in Home Assistant).
4. Choose **Registered User** and enter the username and password from Step 2.
5. Select **config** and click **OK**. A Finder window opens showing the Pi's configuration folder (with `configuration.yaml`).
6. If there is no folder named `custom_components`, create it: right-click an empty spot → **New Folder** → name it `custom_components`.
7. Open `custom_components` and drag the `automation_advisor` folder from Step 3 into it.

**Check:** `config/custom_components/automation_advisor/manifest.json` exists.

You can now eject the drive (⏏ in Finder's sidebar) and optionally stop the Samba add-on.

## Step 5 — Restart Home Assistant [Pi]
Settings → System → **⋮** (three dots, top right) → **Restart Home Assistant** → **Restart**.
Wait about a minute for Home Assistant to come back up.

## Step 6 — Start local AI on your Mac (skip if using a Cloud AI) [Mac]
Open **Terminal** and run:

```bash
<repo>/scripts/ollama_lan.sh start
```

**Check:** it prints `"Ollama is running and reachable on your network"` and the URL/IP to use (e.g. `http://192.168.1.20:11434`).

When you are done with an analysis:

```bash
<repo>/scripts/ollama_lan.sh stop
```

Nothing starts automatically at login. While it runs, devices on your local Wi-Fi can reach Ollama on port `11434`, so stop it when you do not need it.

## Step 7 — Add Jarvis in Home Assistant [Pi]
Jarvis connects directly to Ollama, OpenAI, Anthropic, Google Gemini, OpenAI-compatible servers, or an existing Home Assistant AI Task entity — no separate HA Ollama integration is required!

1. Settings → Devices & services → **Add integration** → search **Automation Advisor** → **This Home Assistant**.
2. Pick your **AI provider**:
   - **Ollama (local)** (recommended for private local AI):
     - **Endpoint URL:** the IP URL printed by `ollama_lan.sh start` (e.g. `http://192.168.1.20:11434`; give your Mac a DHCP reservation in your router so its IP doesn't change).
     - **Model:** `gemma4:12b-it-q4_K_M`
     - **Context window size:** `16384`
     - **Reasoning / thinking mode:** off (faster and more consistent for JSON automation output)
     - Jarvis tests the connection and available models automatically before saving.
   - **Cloud AI (OpenAI / Anthropic / Google Gemini)** or **OpenAI-compatible**:
     - Enter your API key (and endpoint URL if custom) and model name.
   - **Home Assistant AI Task**:
     - Pick an existing `ai_task.*` entity if you already have one configured.
3. Open **Configure** on the Jarvis integration entry:
   - **Analyse every:** set to `0` if Ollama runs on a laptop that sleeps or stops between runs (manual **Analyse now** only). Leave at `24` if your AI is always reachable.
   - **Privacy mode:** choose **Anonymized** if using a cloud provider and you want `person.*` and `device_tracker.*` names pseudonymized before prompts leave your home.
   - Optional: **Test mode: ignore my existing automations** to evaluate what Jarvis designs from scratch.
4. Open **Jarvis** in the left sidebar → click **Test AI** to verify connectivity → click **Analyse now**.

On the first run Jarvis reads up to 10 days of history from the Pi's recorder.

## Every time you want new suggestions (when running Ollama on a Mac)
1. **[Mac]** `<repo>/scripts/ollama_lan.sh start`
2. **[Pi]** Jarvis sidebar → **Analyse now**. Watch the live card stream progress (click **Cancel** anytime if you need to stop early).
3. **[Mac]** `<repo>/scripts/ollama_lan.sh stop`

The activity log keeps being collected on the Pi 24/7 even while the Mac is off.

## Switching AI providers later (Reconfigure)
Go to Settings → Devices & services → **Jarvis** → **⋮ → Reconfigure** to switch between local Ollama and cloud providers, update URLs/API keys, or toggle **Anonymized** privacy mode without losing your activity archive or suggestion history.

## Reviewing, Rolling Back, and Giving Feedback
- **Before applying:** Read **What it does**, **Why**, **Exactly**, and the **Today** vs **With this change** replay. Use **Copy YAML**, **Edit YAML**, or **Change with Jarvis**.
- **Feedback:** Click 👍 or 👎 (with optional reason tags) on any card so Jarvis learns your household preferences and stops repeating unwanted ideas.
- **After applying:** Watch the **Health** pill (`Healthy`, `Needs attention`, `Monitoring`) on **Applied** cards. If an automation doesn't behave as you want, click **Rollback** to revert it in one click, or use **Not working as expected? Tell Jarvis what's wrong**.

## Setting something up with Jarvis (e.g. a new remote)
At the top of the panel → **Set something up with Jarvis**:
1. Pick the device if it is about a specific remote, sensor, or plug (newest devices appear first).
2. Describe what you want (e.g. *"Use my new IKEA 4-button remote for the bedroom: up = lights on, down = off, left/right = dimmer/brighter."*).
3. Review **What it does** and **Exactly**, edit if needed, and click **Create & enable**.

## Updating to a new version
1. **[Mac]** Download the new release zip from **Releases** and unzip it.
2. **[Mac]** Connect to `smb://homeassistant.local` (Step 4), open `config/custom_components`, replace `automation_advisor` with the new folder.
3. **[Pi]** Restart Home Assistant (Step 5). Your settings, archive, learning history, and suggestions are preserved.

## Troubleshooting
- **Jarvis is not in the integration list.** Verify `config/custom_components/automation_advisor/manifest.json` exists, then restart Home Assistant again and check Settings → System → Logs for `automation_advisor`.
- **Ollama cannot connect.** Run `<repo>/scripts/ollama_lan.sh status` on the Mac, ensure the Mac is awake on the same LAN, use the IP address URL (not `.local` if mDNS fails), and click **Test AI** in the Jarvis panel.
- **Need to report a bug?** Use Settings → Devices & services → Jarvis → **⋮ → Download diagnostics** (secrets and tokens are automatically redacted).
- **Undo everything.** Delete the integration (Settings → Devices & services), remove `custom_components/automation_advisor`, and restart Home Assistant (or restore your backup).
