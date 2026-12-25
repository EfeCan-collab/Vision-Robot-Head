# Vision Robot Head: software

The robot is a talking, emotional companion. Its **brain runs on the robot's
own Raspberry Pi**, so it's always on and needs no extra server. Claude does
the thinking in the cloud with your API key. You talk to it out loud, or
through a chat page on your phone or laptop. Your **laptop can connect
whenever you like** and lend the robot its MCP tools (files, calendar, notes
and so on). It asks you before running anything.

```
                    ┌────────────────── Raspberry Pi Zero 2 W (in the head) ───────────────────┐
  you talk ───────► │ microphone → Vosk (offline speech-to-text) ─┐                            │
                    │                                             ▼                            │
  phone/laptop ───► │ chat page :8790 ──────────────────► BRAIN (robot_app)  ◄──► Claude API   │
  browser           │                                     · conversation loop   (your key,     │
                    │                                     · MCP servers on Pi    Haiku 5.5     │
  desktop app      ►│ /companion (Wi-Fi or Tailscale) ──► · laptop's MCP tools   by default)   │
  (lends its MCPs)  │                                             │ MCP                        │
                    │ ROBOT SERVER (robot_head) ◄─────────────────┘                            │
                    │ eyes · lids · jaw · camera · Piper voice · alarms · (IR remote)          │
                    └───────────────┬──────────────────────────────────────────────────────────┘
                                    │ UART
                        ESP32-S3 firmware → 2× PCA9685 → 9 servos (hard limits, smooth motion)
```

## What it costs

| | |
|---|---|
| Claude API | **Haiku 5.5 is the default**: roughly $0.001–0.003 per exchange, about $1–3/month of normal use (estimate). The chat page shows a running cost estimate. You can switch to Sonnet or Opus in Settings. |
| Speech recognition (Vosk), voice (Piper / espeak), alarms | Free, run on the Pi |
| Remote access (Tailscale) | Free personal plan |
| Brain server | Free, runs on the Pi you already have |

## Parts

| Folder | Runs on | What it does |
|---|---|---|
| `firmware/esp32_servo/` | ESP32-S3 | Servo control over UART with hard limits (jaw 0 to 15°). Optional IR LED and receiver for TV/AC remote. |
| `robot_head/` | Pi | Robot MCP server: `speak` (with emotion), `set_expression` (14 emotions with intensity), `gesture` (wink, eye roll, laugh…), `look`, `set_eyelids`, `blink`, `set_jaw`, `capture_image`, alarms, timers and reminders. Also the microphone listener and the calibration tool. |
| `robot_app/` | Pi (brain) and laptop (companion) | `brain`: Claude loop plus chat page. `companion`: lends the laptop's MCP servers to the brain. |
| `install_pi.sh` | Pi | One-command install of everything as boot services |
| `tests/` | anywhere | End-to-end tests with a simulated robot and a fake Claude API |

---

## 1. Set up the Pi (one command)

Flash **Raspberry Pi OS Lite (64-bit)** with Raspberry Pi Imager. In the
settings, set hostname `robothead`, your Wi-Fi, and enable SSH. Then SSH in
and run:

```bash
curl -fsSL https://raw.githubusercontent.com/EfeCan-collab/Vision-Robot-Head/main/software/install_pi.sh | bash
# Turkish speech recognition and voice instead of English:
curl -fsSL https://raw.githubusercontent.com/EfeCan-collab/Vision-Robot-Head/main/software/install_pi.sh | ROBOT_LANG=tr bash
```

It installs the robot server and the brain as services, downloads the speech
model and the voice, and prints:

* the **chat page link** (`http://<pi-ip>:8790/?k=<key>`). Open it, go to
  **Settings**, and paste your Claude API key (from console.anthropic.com →
  API keys).
* the **app key** the laptop companion needs.

Reboot once after the first install.

## 2. Flash the ESP32

Easiest: download `esp32_servo_merged.bin` from the repo's **Releases** page.
Then open https://espressif.github.io/esptool-js/ in Chrome or Edge, connect
the ESP32-S3 by USB, and flash the file at address `0x0`.

Or build it yourself in the Arduino IDE 2: add *esp32 by Espressif* (3.x)
in Boards Manager, install *Adafruit PWM Servo Driver Library*, open
`firmware/esp32_servo/esp32_servo.ino`, choose **ESP32S3 Dev Module** and
upload. Either way, the Serial Monitor at 115200 should say
`PCA9685 0x40: found` and `0x41: found`.

## 3. Calibrate the servos (before the face shells go on)

```bash
sudo systemctl stop robot-head
cd ~/robothead && venv/bin/python -m robot_head calibrate
sudo systemctl start robot-head
```

In the calibration tool: `sel left_eye_x` → nudge with `++ -- + -` →
`set center` / `set min` / `set max` (for lids and jaw: `set open` /
`set closed`) → `test` → `save`. If "look right" moves an eye left, flip
`invert` for that joint.

## 4. Talk to it

* **By voice:** say the wake word, for example *"Robot, what's on my calendar
  today?"*. For about 20 seconds after it answers you can keep talking
  without the wake word. Change the word with `--wake-word` in
  `/etc/systemd/system/robot-head.service`.
* **By chat:** open the chat page on any phone or laptop on your Wi-Fi.

It answers out loud, in the language you use, with expressions and gestures
that match what it says.

## 5. The desktop app (RobotHead.exe)

Download `RobotHead.exe` from **Releases** and open it. It's one window
(Turkish or English) that does everything; no terminal, no typing keys:

1. **Find:** it finds the robot on your Wi-Fi by itself (mDNS). You can also
   type `robothead.local` or the Pi's IP.
2. **Pair:** the robot **says a 4-digit code out loud**. Type it in. The app
   then gets the robot's app key and remembers it. Codes expire after two
   minutes and allow 5 tries.
3. **Claude API key:** paste it once. It's stored only on the robot
   (`~/.config/robothead/config.json`) and shown masked afterwards.
4. **MCPs** tab: **+ Add MCP** with a command (`npx …`) or a URL, and pick
   where it runs:
   * **On this computer:** runs on your PC while the app is open (files,
     calendar, notes…). Each call pops up an approval card (Yes / No /
     Always) unless you turn "ask every time" off.
   * **On the robot:** runs on the Pi, works even when your PC is off. Best
     for remote MCP servers with a URL.
   One click imports the servers you already have in Claude Desktop.
5. **Chat** tab: talk to the robot by text (it still answers out loud).
6. **Settings:** model and thinking level, **Connect to Claude Desktop**
   (adds the robot as an MCP server in Claude Desktop, with a backup of
   its config), unpair, language.

The app keeps its settings in `%APPDATA%\RobotHead\` (`desktop.json`,
`companion.json`). The `companion.json` format is the same as Claude
Desktop's:

```json
{
  "mcpServers": {
    "filesystem": {"command": "npx", "args": ["-y", "@modelcontextprotocol/server-filesystem", "C:\\Users\\YOU\\Documents"]}
  }
}
```

From source: `python -m robot_app app` (add `--browser` to use the browser
instead of a window). The older terminal companion still works:
`python -m robot_app companion --robot robothead.local --key <app key>`.

## 6. The phone app

Open `http://robothead.local:8790` on your phone (same Wi-Fi), tap **Get a
code**, type the code the robot says, then **Add to Home Screen**. It works
like an app: chat, approval cards for your computer's MCP tools, model
picker and cost. Pairing locks for an hour after 15 wrong codes. Turkish
guide for phone + SolidWorks: [docs/telefon-ve-solidworks-tr.md](docs/telefon-ve-solidworks-tr.md).
The old chat page is at `/classic?k=<app key>`.

**Accounts.** The phone app has sign up / log in. Accounts live only on the
robot (`~/.config/robothead/accounts.json`: scrypt password hashes and
hashed session tokens). Signing up needs the code the robot says out loud;
the first account is the owner, who can list and remove the others
(`/api/account/users`, `/api/account/remove`). Wrong passwords are
rate-limited. Note: everyone on one robot still shares one conversation.

**Ready-made MCPs** (desktop app → MCPs): Claude Code (built in: the robot
hands coding jobs to Claude Code in a projects folder and reports back),
Files, SolidWorks, 3D printer (`mcp-3d-printer-server`: Bambu, OctoPrint,
Klipper, Prusa…) and Outlook (`outlook-desktop-mcp`). Pictures that tools
return (CAD screenshots, camera photos) show up in the chat.

Replies are streamed, so text appears on the phone while Claude is still
writing.

In the desktop app, closing the window keeps it running in the background
(open RobotHead again to bring it back, or use **Quit** in Settings), and
the packaged app can start with Windows.

**Away from home: Cloudflare relay (free).** Deploy `relay/` once
(`npx wrangler login && npx wrangler deploy`, see [relay/README.md](../relay/README.md)),
then set `"relay": {"url": "https://robothead-relay.<you>.workers.dev"}` in
config.json or in the desktop app. The robot keeps one outgoing connection
to the relay and phones use `https://…workers.dev/r/<robot id>/` from
anywhere. Accounts, the API key and the chat stay on the robot.

**Away from home?** Install [Tailscale](https://tailscale.com) (free) on the
Pi (`curl -fsSL https://tailscale.com/install.sh | sh && sudo tailscale up`)
and on your laptop or phone. Then use the Pi's Tailscale name instead of
`robothead.local`. No port forwarding, and the traffic is encrypted.

### MCP servers on the robot itself

Servers that should work even when the laptop is off, such as remote MCP
servers with a URL, go in the chat page's **Settings → MCP servers**.
Laptop programs belong under "On this computer".

## Security notes

* Every page and connection needs the app key. Treat it like a password.
  Anyone with it can talk to your robot. Delete
  `~/.config/robothead/app_key.txt` and restart `robot-brain` to make a new one.
* On your home Wi-Fi the chat page is plain HTTP. Use Tailscale whenever
  you're on a network you don't trust.
* The robot server only listens on the Pi itself (`127.0.0.1`), and the
  brain talks to it with a separate token.
* Laptop tools ask on the laptop before every use unless you switch that
  off for a server in the app.
* Pairing only hands out the key after the spoken code is typed correctly,
  so someone has to be next to the robot to pair a new computer.
* The desktop app's own page only answers on `127.0.0.1` and needs a random
  key made at every start.

## Try it all on a PC without hardware

```bash
cd software
python -m venv .venv && . .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install -e ./robot_head -e ./robot_app

python -m robot_head serve --sim --no-auth --host 127.0.0.1     # terminal 1: fake robot
python -m robot_app brain --local --open --config config.json   # terminal 2: brain + chat page
```

`config.json` for that test: `{"robot": {"url": "http://127.0.0.1:8765/mcp"}}`.
Then add your API key in Settings.

Automatic tests (no API key needed):

```bash
python tests/test_sim_e2e.py      # robot tools through the agent loop
python tests/test_brain_e2e.py    # brain + robot + laptop companion + voice, with a fake Claude API
python tests/test_desktop_e2e.py  # desktop app + phone: find, pair, accounts, laptop MCP + approvals, Claude Desktop
python tests/test_claude_code.py  # built-in Claude Code MCP (Linux/macOS)
python tests/test_relay_e2e.py    # phone -> Cloudflare relay (wrangler dev) -> robot; needs `npm install` in relay/
```

## Making a release

Push a tag (`git tag v0.2.0 && git push --tags`). GitHub Actions builds
`RobotHead.exe` and the firmware `.bin` and attaches them to a
Release (`.github/workflows/release.yml`).

## Serial protocol (Pi ↔ ESP32)

| Command | Meaning |
|---|---|
| `PING` | `OK PONG pca1=1 pca2=1` |
| `S <id> <deg> [ms]` / `M <ms> <id>:<deg> …` | move one / several servos (eased) |
| `HOME [ms]`, `RELAX`, `GET`, `LIMITS` | rest pose, limp, angles, hard limits |
| `IRLEARN [ms]` / `IRSEND <khz> <t1,t2,…>` | learn / send a remote-control signal |

Servo ids: 0 jaw (PCA#1 ch0), 1 to 8 = PCA#2 ch0 to 7 (L eye up/down, L eye
left/right, L upper lid, L lower lid, then the same for the right eye).

## Optional extras already in the code

* **TV/AC universal remote** (about $2 of parts, wiring in the firmware
  header). Start the robot server with `--ir`, then ask the robot to *"learn
  my TV power button"*.
* **Home Assistant**: add `"home_assistant": {"url": "...", "token": "..."}`
  to the brain's config to control everything Home Assistant knows about.

## Known limits

* Piper on a Pi Zero 2 W takes about a second before each sentence. The
  Turkish voice is a "medium" model and is slower than the English "low"
  one. Use `--piper-model` with another voice, or remove that option to fall
  back to the instant (but robotic) espeak voice.
* Vosk's small models are fast but less accurate than cloud speech
  recognition. Speak clearly, near the head.
* Camera images stay in the conversation, which raises cost over long chats.
  Press **New chat** now and then.
