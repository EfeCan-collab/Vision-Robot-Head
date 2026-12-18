# Vision Robot Head: software baseline

Three parts work together. Claude runs on your Windows PC with your API key,
the Raspberry Pi exposes the robot as an MCP server, and the ESP32 moves the
servos.

```
 Windows PC                                   Robot head
 ┌──────────────────────────────┐   Wi-Fi    ┌──────────────────────────┐  UART   ┌──────────────────────┐
 │ robot_app                    │  MCP/HTTP  │ Pi Zero 2 W  robot_head  │ 115200  │ ESP32-S3  firmware   │
 │  · Claude API (your key)     │◄──────────►│  · MCP server :8765      │◄───────►│  · hard servo limits │
 │  · your MCP servers (stdio,  │            │  · camera (rpicam-still) │ pins    │  · smooth motion     │
 │    run on this PC) + remote  │            │  · voice + jaw sync      │ 8/10 →  │  · PCA9685 0x40/0x41 │
 │  · asks before PC tools run  │            │  · idle blinking         │ GPIO6/5 │    9 servos          │
 └──────────────────────────────┘            └──────────────────────────┘         └──────────────────────┘
```

**Why this design.** The robot is just another MCP server. The PC app
connects to it the same way it connects to your other MCP servers (filesystem,
browser, home automation and so on), so Claude can mix them freely. Your MCP
servers run on the PC, where your files and programs are. The Pi Zero 2 W
stays light: it doesn't run the AI, it only drives hardware. Any MCP client,
such as Claude Desktop or Claude Code, can also control the robot directly.

| Folder | Runs on | What it does |
|---|---|---|
| `firmware/esp32_servo/` | ESP32-S3 | Text protocol over UART, drives both PCA9685s, enforces limits (jaw 0 to 15°) |
| `robot_head/` | Raspberry Pi | MCP server with tools: `look`, `set_eyelids`, `blink`, `set_jaw`, `set_expression`, `speak`, `capture_image`, `set_idle_motion`, `head_status`, `go_home`. Also has a calibration tool. |
| `robot_app/` | Windows PC | Terminal chat with Claude. Loads MCP servers from `config.json` (same format as Claude Desktop). |

You can run everything on your PC with no hardware at all (simulator mode,
step 0 below).

---

## 0. Try it on your PC first (no hardware)

You need Python 3.10 or newer (python.org, tick "Add to PATH"). In PowerShell:

```powershell
cd software
py -m venv .venv
.venv\Scripts\activate
pip install -e .\robot_head -e .\robot_app

# terminal 1: fake robot
python -m robot_head serve --sim --host 127.0.0.1 --no-auth

# terminal 2: the app
cd robot_app
copy config.example.json config.json   # then set robot.url to http://127.0.0.1:8765/mcp
$env:ANTHROPIC_API_KEY = "sk-ant-..."  # from console.anthropic.com → API keys
python -m robot_app chat
```

Ask something like *"look to your left, blink twice and tell me what you
see"*. You'll see each tool call printed. In simulator mode the camera returns
a test image and speech is only timed, not played.

`python -m robot_app tools` lists every connected server and its tools
without calling Claude. `python tests/test_sim_e2e.py` runs an automatic
end-to-end check (simulated robot, mocked Claude replies, no API key needed).

## 1. ESP32-S3 firmware

1. Install the Arduino IDE 2, then add the ESP32 boards (Boards Manager:
   *esp32 by Espressif*, version 3.x).
2. Library Manager: install **Adafruit PWM Servo Driver Library**.
3. Open `firmware/esp32_servo/esp32_servo.ino`, select **ESP32S3 Dev Module**
   and upload.
4. Open the Serial Monitor at 115200. You should see `PCA9685 0x40: found` and
   `0x41: found`. If one is MISSING, check SDA GPIO8 / SCL GPIO9 and the A0
   jumper on board #2.

The servos stay limp after boot until the Pi sends `HOME` or a move. Eye and
lid angles are limited to 60 to 120° and the jaw to 0 to 15°. Only widen
`SERVOS[]` in the sketch after the mechanical test in the assembly guide.
If you do, also update `FIRMWARE_LIMITS` in `robot_head/robot_head/link.py`.

## 2. Raspberry Pi Zero 2 W

Use **Raspberry Pi OS Lite (64-bit, Bookworm)**. In Raspberry Pi Imager, set
the hostname to `robothead`, turn on SSH and enter your Wi-Fi.

```bash
# UART on pins 8/10 for the ESP32, without the login console on it
sudo raspi-config nonint do_serial_hw 0
sudo raspi-config nonint do_serial_cons 1
# I2S audio: MAX98357A amps + INMP441 mic (see the assembly guide, page 17)
echo "dtoverlay=googlevoicehat-soundcard" | sudo tee -a /boot/firmware/config.txt
sudo apt install -y python3-venv espeak-ng alsa-utils rpicam-apps git
sudo reboot
```

Then:

```bash
git clone https://github.com/EfeCan-collab/Vision-Robot-Head.git
cd Vision-Robot-Head/software
python3 -m venv .venv && . .venv/bin/activate
pip install -e ./robot_head

rpicam-still -o test.jpg        # camera check
espeak-ng "hello"               # speaker check

python -m robot_head calibrate  # step 3
python -m robot_head serve      # prints the robot token on first start
```

Put the printed token in the PC's `config.json` (`robot.token`, or set the
`ROBOT_TOKEN` environment variable and leave `"${ROBOT_TOKEN}"` in the file).
It's also saved in `robot_token.txt`. Without the token, anyone on your Wi-Fi
could move the robot.

To start it at boot, use this unit (fix the paths if your user isn't `pi`):

```ini
# /etc/systemd/system/robot-head.service
[Unit]
Description=Robot head MCP server
After=network-online.target

[Service]
User=pi
WorkingDirectory=/home/pi/Vision-Robot-Head/software/robot_head
ExecStart=/home/pi/Vision-Robot-Head/software/.venv/bin/python -m robot_head serve
Restart=on-failure

[Install]
WantedBy=multi-user.target
```

`sudo systemctl enable --now robot-head`

## 3. Calibration (do this before the face shells go on)

`calibration.default.json` only has guesses for which way each servo turns.
Run `python -m robot_head calibrate` on the Pi and, for each joint:

```
sel left_eye_x      select a joint (list shows all of them)
++ / -- / + / -     nudge 5° or 1°
set center          store the current angle (center/min/max for eyes, open/closed for lids and jaw)
test                sweep between stored values
save                write calibration.json
```

For the eyes, set `min`/`max` at the point just before the linkage binds. If
"look right" moves an eye left, flip `invert` for that joint. The server
reads `calibration.json` from the folder it's started in.

## 4. PC app configuration

`robot_app/config.json`:

```jsonc
{
  "model": "claude-opus-5-5",       // any Claude model id
  "effort": "medium",               // low | medium | high | xhigh | max
  "robot": { "url": "http://robothead.local:8765/mcp", "token": "${ROBOT_TOKEN}" },
  "mcpServers": {                   // same format as Claude Desktop's config
    "filesystem": {
      "command": "npx",
      "args": ["-y", "@modelcontextprotocol/server-filesystem", "C:\\Users\\YOU\\Documents\\robot"],
      "require_approval": true      // default for PC servers: ask before each call
    }
  }
}
```

* **API key:** set `ANTHROPIC_API_KEY`. Putting `api_key` in the file also
  works, but don't commit that file.
* **Local MCP servers** (`command`) are started by the app on your PC. Remote
  ones use `url` plus optional `headers`. `${VAR}` is replaced from
  environment variables, and `"disabled": true` skips a server.
* **Approvals:** tools from PC servers ask `[y]es / [n]o / [a]lways` before
  they run. Robot tools run without asking. In chat, `/yolo` turns off asking
  until restart, `/reset` clears the conversation and `/tools` lists tools.
* If `robothead.local` doesn't resolve on Windows, use the Pi's IP address.

The app uses adaptive thinking, prompt caching (tools and system prompt are
cached between calls) and server-side model fallback if a request is declined.

## Serial protocol (Pi ↔ ESP32)

One line per command, reply `OK …` or `ERR …`:

| Command | Meaning |
|---|---|
| `PING` | `OK PONG pca1=1 pca2=1` |
| `S <id> <deg> [ms]` | move one servo |
| `M <ms> <id>:<deg> …` | move several together, eased over `ms` |
| `HOME [ms]` | eyes and lids 90°, jaw 0° |
| `RELAX` | pulses off (servos limp) |
| `GET` / `LIMITS` | current angles / hard limits |

Servo ids: 0 jaw (PCA#1 ch0), 1 to 8 = PCA#2 ch0 to 7 in the order of the
channel table in the assembly guide (L eye up/down, L eye left/right, L upper
lid, L lower lid, then the same for the right eye).

## Not in this baseline yet

* **Voice input.** Typing only for now. Next step: record on the INMP441 or a
  PC mic and transcribe locally (for example faster-whisper) before sending to
  Claude.
* **A desktop window.** The `Agent` class reports events through a small UI
  interface (`AgentUI`), so a GUI or web page can replace the terminal without
  touching the loop.
* **Stewart neck.** Its controller isn't wired in. It could be added as
  another set of tools on the robot server.
* **Long sessions.** Camera images stay in the conversation. Use `/reset`
  now and then. Trimming old images automatically is a good next step.
