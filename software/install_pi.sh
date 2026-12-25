#!/usr/bin/env bash
# Vision Robot Head: one-command setup for Raspberry Pi OS Lite (64-bit, Bookworm or newer).
#
#   curl -fsSL https://raw.githubusercontent.com/EfeCan-collab/Vision-Robot-Head/main/software/install_pi.sh | bash
#   (Turkish voice and speech recognition:  ... | ROBOT_LANG=tr bash)
#
# Installs the robot server (servos, camera, voice, microphone) and the AI brain
# as two services that start at boot. Safe to run again to update.
set -euo pipefail

LANG_CODE="${ROBOT_LANG:-en}"
REPO_URL="${ROBOT_REPO:-https://github.com/EfeCan-collab/Vision-Robot-Head.git}"
HOME_DIR="$HOME/robothead"
SRC="$HOME_DIR/Vision-Robot-Head"
VENV="$HOME_DIR/venv"
CONF="$HOME/.config/robothead"

case "$LANG_CODE" in
  tr) VOSK=vosk-model-small-tr-0.3;    PIPER=tr_TR-dfki-medium;  ESPEAK=tr ;;
  *)  VOSK=vosk-model-small-en-us-0.15; PIPER=en_US-lessac-low;   ESPEAK=en-us ;;
esac

echo "==> System packages"
sudo apt-get update -y
sudo apt-get install -y git python3-venv python3-dev espeak-ng alsa-utils rpicam-apps unzip curl

echo "==> Pi hardware settings (UART for the ESP32, I2S audio)"
sudo raspi-config nonint do_serial_hw 0 || true
sudo raspi-config nonint do_serial_cons 1 || true
BOOTCFG=/boot/firmware/config.txt
grep -q "googlevoicehat-soundcard" "$BOOTCFG" || echo "dtoverlay=googlevoicehat-soundcard" | sudo tee -a "$BOOTCFG" >/dev/null

echo "==> More swap (the Zero 2 W has 512 MB RAM)"
if [ -f /etc/dphys-swapfile ]; then
  sudo sed -i 's/^CONF_SWAPSIZE=.*/CONF_SWAPSIZE=1024/' /etc/dphys-swapfile
  sudo systemctl restart dphys-swapfile || true
fi

echo "==> Code"
mkdir -p "$HOME_DIR" "$CONF"
if [ -d "$SRC/.git" ]; then git -C "$SRC" pull --ff-only; else git clone --depth 1 "$REPO_URL" "$SRC"; fi

echo "==> Python packages (takes a while on a Pi Zero)"
[ -d "$VENV" ] || python3 -m venv "$VENV"
"$VENV/bin/pip" install --upgrade pip
"$VENV/bin/pip" install -e "$SRC/software/robot_head[voice]" -e "$SRC/software/robot_app[tv]"

echo "==> Speech recognition model ($VOSK)"
if [ ! -d "$HOME_DIR/$VOSK" ]; then
  curl -fL -o /tmp/vosk.zip "https://alphacephei.com/vosk/models/$VOSK.zip"
  unzip -q /tmp/vosk.zip -d "$HOME_DIR" && rm /tmp/vosk.zip
fi

echo "==> Natural voice ($PIPER)"
mkdir -p "$HOME_DIR/voices"
[ -f "$HOME_DIR/voices/$PIPER.onnx" ] || "$VENV/bin/python" -m piper_tts.download_voices "$PIPER" --download-dir "$HOME_DIR/voices"

echo "==> Keys and settings"
[ -f "$CONF/app_key.txt" ] || "$VENV/bin/python" -c "import secrets; print(secrets.token_urlsafe(16))" > "$CONF/app_key.txt"
[ -f "$CONF/robot_token.txt" ] || "$VENV/bin/python" -c "import secrets; print(secrets.token_urlsafe(24))" > "$CONF/robot_token.txt"
chmod 600 "$CONF"/*.txt
if [ ! -f "$CONF/config.json" ]; then
  cat > "$CONF/config.json" <<JSON
{
  "model": "claude-haiku-5-5",
  "effort": "low",
  "robot": {"url": "http://127.0.0.1:8765/mcp", "token": "$(cat "$CONF/robot_token.txt")"},
  "mcpServers": {}
}
JSON
  chmod 600 "$CONF/config.json"
fi

echo "==> Services"
sudo tee /etc/systemd/system/robot-brain.service >/dev/null <<UNIT
[Unit]
Description=Robot head AI brain
After=network-online.target
Wants=network-online.target

[Service]
User=$USER
WorkingDirectory=$HOME_DIR
ExecStart=$VENV/bin/python -m robot_app brain --config $CONF/config.json
Restart=on-failure

[Install]
WantedBy=multi-user.target
UNIT

sudo tee /etc/systemd/system/robot-head.service >/dev/null <<UNIT
[Unit]
Description=Robot head hardware server (servos, camera, voice, microphone)
After=robot-brain.service

[Service]
User=$USER
WorkingDirectory=$HOME_DIR
Environment=ROBOT_TOKEN=$(cat "$CONF/robot_token.txt")
ExecStart=$VENV/bin/python -m robot_head serve --host 127.0.0.1 --calibration $HOME_DIR/calibration.json --voice $ESPEAK --piper-model $HOME_DIR/voices/$PIPER.onnx --listen --vosk-model $HOME_DIR/$VOSK
Restart=on-failure
RestartSec=3

[Install]
WantedBy=multi-user.target
UNIT

sudo systemctl daemon-reload
sudo systemctl enable robot-brain robot-head
sudo systemctl restart robot-brain robot-head || true

IP=$(hostname -I | awk '{print $1}')
cat <<DONE

Done. Reboot once if this was the first install:  sudo reboot

  Chat page (phone or laptop on the same Wi-Fi):
      http://$IP:8790/?k=$(cat "$CONF/app_key.txt")
      Open it and add your Claude API key in Settings.
  App key for the laptop companion:  $(cat "$CONF/app_key.txt")

  Calibrate the servos before closing the head:
      sudo systemctl stop robot-head
      cd $HOME_DIR && $VENV/bin/python -m robot_head calibrate
      sudo systemctl start robot-head

  Logs:  journalctl -u robot-brain -u robot-head -f
DONE
