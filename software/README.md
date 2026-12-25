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
| `firmware/esp32_servo/` | ESP32-S3 | Servo control over UART with hard limits from the head simulation (22 servos on 2 PCA9685). Optional IR LED and receiver for TV/AC remote. |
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
`invert` for that joint. Do every face servo (`list` shows them all: eyes,
lids, brows, mouth corners, upper lip, jaw). Left and right are mirrored, so
the defaults are only a guess: for the brows and mouth corners, `+` must mean
raised / smiling on both sides. Check each one with its linkage loose first,
the jaw especially (MG996R).

### Neck (Stewart platform + head yaw S7)

The neck stays off until you trim it. With the rods unhooked from the cranks:

```bash
sudo systemctl stop robot-head
cd ~/robothead && venv/bin/python -m robot_head calibrate
> neck on
> leg 1        # then + - ++ -- until the crank is level; same for leg 2..6
> yaw          # + - until the head looks straight ahead
> save
```

Hook the rods back on, set `"enabled": true` under `"neck"` in
`~/robothead/calibration.json`, and start the service again. Check the
directions once with the chat page ("nod", "tilt your head right"): if the head
tips the wrong way, flip `pitch_sign`, `roll_sign` or `yaw.sign`. If a bigger
pulse lowers the crank instead of raising it, set `servo_sign` to -1. Measure
the horn height h and set `horn_offset` to h − 3.0.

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
4. **Tools** page: **+ Add MCP** with a command (`npx …`) or a URL, and pick
   where it runs:
   * **On this computer:** runs on your PC while the app is open (files,
     calendar, notes…). Each call pops up an approval card (Yes / No /
     Always) unless you turn "ask every time" off.
   * **On the robot:** runs on the Pi, works even when your PC is off. Best
     for remote MCP servers with a URL.
   One click imports the servers you already have in Claude Desktop.
5. **Chat, Home, Notes, Care:** the same pages as the phone app (section 6),
   with the robot's state beside them in a wide window.
6. **Settings:** the phone app's settings plus thinking level, remote access, **Connect to Claude Desktop**
   (adds the robot as an MCP server in Claude Desktop, with a backup of
   its config), unpair, language.

The window is the phone app's page (`web/phone.html`) with `web/desktop.html`
added to it, so a change to a shared page shows up in both.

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

Open `http://robothead.local:8790` on your phone (same Wi-Fi), choose a
username and password, type the code the robot says, then **Add to Home
Screen**. It works like an app with five tabs:

* **Chat:** opens on shortcuts for your computer (draw, print, send a file,
  write code) and turns into the conversation as soon as you type. Approval
  cards for your computer's MCP tools appear here.
* **Home:** TV remote buttons, which go straight to the TV without Claude.
* **Notes:** notes and the calendar.
* **Care:** the state of the robot's parts, with movement tests, the fan and
  servo power. Servos send nothing back, so a test needs your eyes. Head
  temperature and servo current show "No sensor": the firmware doesn't measure
  them.
* **Settings:** camera, name, voice, personality, Claude key, model and cost.

Pairing locks for an hour after 15 wrong codes. Turkish
guide for phone + SolidWorks: [docs/telefon-ve-solidworks-tr.md](docs/telefon-ve-solidworks-tr.md).
The old chat page is at `/classic?k=<app key>`.

**Accounts.** The phone app has sign up / log in. Accounts live only on the
robot (`~/.config/robothead/accounts.json`: scrypt password hashes and
hashed session tokens). Signing up needs the code the robot says out loud;
the first account is the owner, who can list and remove the others
(`/api/account/users`, `/api/account/remove`). Wrong passwords are
rate-limited. Note: everyone on one robot still shares one conversation.

**Ready-made MCPs** (desktop app → Tools): Claude Code (built in: the robot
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

## Your assistant: name, character, notes, calendar, TV, camera

Everything here works by just talking to the robot. The app uses the same data
through `/api/profile`, `/api/voices`, `/api/camera`, `/api/notes`, `/api/calendar`,
`/api/memories` and `/api/tvs` (all need the app key or a login).

| Say, for example | What happens |
|---|---|
| "From now on your name is Jarvis" | New name, and the microphone listens for it. "Robot" always works too. If speech recognition doesn't know the name, the robot tells you and asks for a similar word. |
| "Be funnier", "speak slower and deeper" | Character presets (friendly, calm, funny, professional, motivator) plus your own words; voice, speed, pitch and volume. |
| "I drink my coffee without sugar" | It remembers lasting facts about you. Ask it to forget any of them. |
| "Take a note: buy M3x10 screws" | Notes, searchable. |
| "I have the dentist tomorrow at 3" | It proposes a calendar event, reads it back, and adds it only after you say yes. It reminds you out loud 30 minutes before (or whenever you like). |
| "Find my TV" | Pairs with an Android TV / Google TV, Samsung or LG TV on your Wi-Fi (once). |
| "Turn on the TV and play lofi on YouTube", "pause" | YouTube videos start directly. |
| "Open Netflix" | Opens the app. A specific film starts directly only on Android TV and only if the robot knows its exact link; otherwise it helps you search. |
| "Turn your camera off" | Off at once, and photos leave the conversation. Stays off after a restart. |
| "Look around every 30 minutes" | Off by default. It takes a photo now and then (9:00 to 22:00) and comments only if there is something to say. |

* The camera switch is enforced by the robot server and is not an AI tool. The
  AI can turn the camera off, but turning it on needs your yes in a later
  message or a tap in the app.
* Memories, notes and calendar are in `~/.config/robothead/assistant.json` on
  the robot. TV pairing keys are in `tvs.json` next to it. Everyone with an
  account on the robot sees the same notes and calendar.
* TV control was tested against simulated TVs only. If a TV doesn't wake up over
  Wi-Fi, turn on its "wake on LAN" / "turn on via Wi-Fi" setting.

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
python tests/test_assistant.py    # name, memory, notes, calendar, camera switch, TV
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

Servo ids (v0.3, InMoov head + Stewart neck, two PCA9685 boards):

| id | servo | PCA / channel |
|---|---|---|
| 0 | jaw MG996R | 0x41 ch 7 |
| 1, 2 | right / left eye left-right | 0x40 ch 0, 1 |
| 3 | both eyes up-down | 0x40 ch 2 |
| 4, 5 | right upper / lower lid | 0x40 ch 3, 4 |
| 6, 7 | left upper / lower lid | 0x40 ch 5, 6 |
| 8, 9 | right brow inner / outer | 0x40 ch 7, 8 |
| 10, 11 | left brow inner / outer | 0x40 ch 9, 10 |
| 12, 13 | right / left mouth corner | 0x40 ch 11, 12 |
| 14 | upper lip | 0x40 ch 13 |
| 15–20 | neck S1–S6 MG996R | 0x41 ch 0–5 |
| 21 | head yaw S7 MG996R | 0x41 ch 6 |
| fan | head fan (AO3400), `FAN 0/1` | 0x40 ch 15 |
| relay | servo power relay IN (jumper L), GPIO 4 | released at boot, closes after the first move, `RELAX` releases it |

`NECK 0|1` turns the neck off/on. The neck ids are refused while it is off,
and `HOME` never moves the neck: the Stewart neck must only get poses from its
inverse kinematics (`robot_head/neck.py`, ported from `stewart_ik_sw.py`). The
Pi sends `NECK 1` only when `neck.enabled` is true in `calibration.json`, and it
moves the neck in small pose steps that each pass the IK check (servo ±60°,
rod ends 18°).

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
