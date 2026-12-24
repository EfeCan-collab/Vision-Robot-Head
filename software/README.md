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
  laptop companion ►│ /companion (Wi-Fi or Tailscale) ──► · laptop's MCP tools   by default)   │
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

## 5. Connect your laptop (lend it your MCP tools)

Download `RobotHeadCompanion.exe` from **Releases** and run it. The first
time, it asks for the robot address (`robothead.local` or the Pi's IP) and
the app key, then remembers them.

It uses the MCP servers from `%APPDATA%\RobotHead\companion.json`. If that
file doesn't exist, it falls back to Claude Desktop's list. The format is
the same as Claude Desktop's:

```json
{
  "mcpServers": {
    "filesystem": {"command": "npx", "args": ["-y", "@modelcontextprotocol/server-filesystem", "C:\\Users\\YOU\\Documents"]},
    "google-calendar": {"command": "npx", "args": ["@cocal/google-calendar-mcp"],
                        "env": {"GOOGLE_OAUTH_CREDENTIALS": "C:\\Users\\YOU\\gcp-oauth.keys.json"}}
  }
}
```

While it's open, the robot can use those tools. Each call shows up in the
companion window and waits for **y / n / a** (always). Close the window and
the robot loses those tools until next time. Running from source works too:
`python -m robot_app companion --robot robothead.local --key <app key>`.

**Away from home?** Install [Tailscale](https://tailscale.com) (free) on the
Pi (`curl -fsSL https://tailscale.com/install.sh | sh && sudo tailscale up`)
and on your laptop or phone. Then use the Pi's Tailscale name instead of
`robothead.local`. No port forwarding, and the traffic is encrypted.

### MCP servers on the robot itself

Servers that should work even when the laptop is off, such as remote MCP
servers with a URL, go in the chat page's **Settings → MCP servers**.
Laptop programs belong in the companion.

## Security notes

* Every page and connection needs the app key. Treat it like a password.
  Anyone with it can talk to your robot. Delete
  `~/.config/robothead/app_key.txt` and restart `robot-brain` to make a new one.
* On your home Wi-Fi the chat page is plain HTTP. Use Tailscale whenever
  you're on a network you don't trust.
* The robot server only listens on the Pi itself (`127.0.0.1`), and the
  brain talks to it with a separate token.
* Laptop tools always ask on the laptop unless you start the companion with
  `--yes`.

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
```

## Making a release

Push a tag (`git tag v0.2.0 && git push --tags`). GitHub Actions builds
`RobotHeadCompanion.exe` and the firmware `.bin` and attaches them to a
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
