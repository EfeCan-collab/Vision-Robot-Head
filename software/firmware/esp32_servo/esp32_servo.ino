// Vision Robot Head - ESP32-S3 servo controller (v0.3: InMoov head + Stewart neck)
//
// Receives simple text commands from the Raspberry Pi over UART and drives
// the two PCA9685 boards. Hard safety limits live HERE, so a bug on the Pi
// side can never push a joint past its mechanical range.
//
// Wiring (ana kart, 21 Aralik 2026):
//   I2C  : SDA GPIO8, SCL GPIO9  -> PCA9685 0x40 (MG90S face) and 0x41 (MG996R jaw + neck)
//   UART : TX GPIO5 -> Pi pin 10 (RX),  RX GPIO6 <- Pi pin 8 (TX)
//
// Servo ids used by the protocol (board / channel):
//    0 = jaw MG996R              (0x41 ch 7)
//    1 = right eye left/right    (0x40 ch 0)
//    2 = left eye left/right     (0x40 ch 1)
//    3 = both eyes up/down       (0x40 ch 2)
//    4 = right upper lid         (0x40 ch 3)
//    5 = right lower lid         (0x40 ch 4)
//    6 = left upper lid          (0x40 ch 5)
//    7 = left lower lid          (0x40 ch 6)
//    8 = right brow inner        (0x40 ch 7)
//    9 = right brow outer        (0x40 ch 8)
//   10 = left brow inner         (0x40 ch 9)
//   11 = left brow outer         (0x40 ch 10)
//   12 = right mouth corner      (0x40 ch 11)
//   13 = left mouth corner       (0x40 ch 12)
//   14 = upper lip               (0x40 ch 13)
//   15..20 = neck S1..S6 MG996R  (0x41 ch 0..5)   only after NECK 1
//   21 = head yaw S7 MG996R      (0x41 ch 6)      only after NECK 1
//   fan (AO3400 gate)            (0x40 ch 15)     FAN 0|1, on/off only
//
// Face limits come from the head simulation (servo horn range around the
// 90 deg neutral, both directions, because left and right are mirrored).
// They are an outer safety envelope: the real open/closed/min/max values are
// set per servo with `python -m robot_head calibrate` before closing the head.
//
// Protocol: one ASCII command per line, 115200 baud, reply "OK ..." or "ERR ...".
//   PING                    -> OK PONG pca1=<0x40 ok> pca2=<0x41 ok> neck=<0|1>
//   S <id> <deg> [ms]       move one servo (eased over ms, default 0 = immediate)
//   M <ms> <id>:<deg> ...   move several servos together over ms
//   HOME [ms]               face servos to their home angle (90); never the neck
//   NECK 0|1                neck off (limp, ids 15..21 refused) / on. The Pi
//                           turns it on only when its calibration allows it
//   RELAX                   stop sending pulses (servos go limp, fan stays)
//   GET                     -> OK <deg0> <deg1> ... <deg21>
//   FAN 0|1                 head fan off / on
//   RELAY                   -> OK RELAY 0|1 (servo power relay, closes by itself after the first move)
//   LIMITS                  -> OK id:min:max ...
//   IRLEARN [timeout_ms]    wait for a remote button press on the IR receiver
//                           -> OK IR <count> <mark,space,mark,...>  (microseconds)
//   IRSEND <khz> <mark,space,...>   transmit raw timings on the IR LED
//
// IR (optional, about $2 of parts) makes the head a universal remote for TVs
// and AC units of any brand by learning and replaying their remote's signals:
//   IR LED   : GPIO16 -> 220 ohm -> base of a 2N2222/S8050 NPN; LED from 5V
//              through 33 ohm to the collector; emitter to GND.
//   Receiver : VS1838B / TSOP38238 OUT -> GPIO7, VCC 3.3V, GND.
//
// Libraries: "Adafruit PWM Servo Driver Library" (Arduino Library Manager).
// Board: ESP32S3 Dev Module (arduino-esp32 core 3.x).

#include <Wire.h>
#include <Adafruit_PWMServoDriver.h>

// ---------------------------------------------------------------- config ---
static const int PIN_SDA = 8;
static const int PIN_SCL = 9;
static const int PIN_UART_TX = 5;
static const int PIN_UART_RX = 6;
static const uint32_t UART_BAUD = 115200;
static const int PIN_IR_TX = 16;    // GPIO4 is the servo power relay
// Servo power relay (module with jumper L: IN LOW = closed), same pin as the
// neck firmware StewartIkiz v1.2+. Released at boot; it closes only after the
// first servo pulses are out, and RELAX releases it. If the servo power comes
// straight from the buck, this pin is simply unused.
static const int PIN_RELAY = 4;
static const int RELAY_CLOSED = LOW;
static const int RELAY_OPEN = HIGH;
static const int PIN_IR_RX = 7;
static const int IR_MAX_EDGES = 600;   // long AC frames need ~300-450

static const int NUM_SERVOS = 22;
static const int FIRST_NECK_ID = 15;       // ids 15..21 are the neck
static const int FAN_BOARD = 0;
static const int FAN_CHANNEL = 15;
static const uint16_t PULSE_MIN_US = 500;   // pulse at 0 deg
static const uint16_t PULSE_MAX_US = 2500;  // pulse at 180 deg (90 deg = 1500 us)

// The Stewart neck must only move in poses that come from its inverse
// kinematics (rod joints bind otherwise). The Pi computes them (robot_head/
// neck.py) and sends "NECK 1" only when calibration.json says the neck trims
// are measured. Until then neck ids are refused and the neck gets no pulses.
// Set NECK_ALLOWED to false to lock the neck out completely.
static const bool NECK_ALLOWED = true;
static bool neckOn = false;

struct ServoDef {
  uint8_t board;     // 0 = PCA 0x40 (MG90S), 1 = PCA 0x41 (MG996R)
  uint8_t channel;
  float minDeg;      // hard limits, never exceeded
  float maxDeg;
  float homeDeg;
};

static const ServoDef SERVOS[NUM_SERVOS] = {
  {1,  7,  72.0f, 108.0f, 90.0f},  //  0 jaw (horn 0..18.5 deg)
  {0,  0,  66.0f, 114.0f, 90.0f},  //  1 R eye x   (-23..+24)
  {0,  1,  66.0f, 114.0f, 90.0f},  //  2 L eye x
  {0,  2,  70.0f, 110.0f, 90.0f},  //  3 eyes y    (+-20)
  {0,  3,  56.0f, 124.0f, 90.0f},  //  4 R upper lid (-34..+16)
  {0,  4,  74.0f, 106.0f, 90.0f},  //  5 R lower lid (-12..+16)
  {0,  5,  56.0f, 124.0f, 90.0f},  //  6 L upper lid
  {0,  6,  74.0f, 106.0f, 90.0f},  //  7 L lower lid
  {0,  7,  55.0f, 125.0f, 90.0f},  //  8 R brow inner (+-35)
  {0,  8,  58.0f, 122.0f, 90.0f},  //  9 R brow outer (+-32)
  {0,  9,  55.0f, 125.0f, 90.0f},  // 10 L brow inner
  {0, 10,  58.0f, 122.0f, 90.0f},  // 11 L brow outer
  {0, 11,  58.0f, 122.0f, 90.0f},  // 12 R mouth corner (+-32)
  {0, 12,  58.0f, 122.0f, 90.0f},  // 13 L mouth corner
  {0, 13,  78.0f, 102.0f, 90.0f},  // 14 upper lip (-6..+12)
  {1,  0,  30.0f, 150.0f, 90.0f},  // 15 neck S1 (SERVO_LIMIT 60)
  {1,  1,  30.0f, 150.0f, 90.0f},  // 16 neck S2
  {1,  2,  30.0f, 150.0f, 90.0f},  // 17 neck S3
  {1,  3,  30.0f, 150.0f, 90.0f},  // 18 neck S4
  {1,  4,  30.0f, 150.0f, 90.0f},  // 19 neck S5
  {1,  5,  30.0f, 150.0f, 90.0f},  // 20 neck S6
  {1,  6,  15.0f, 165.0f, 90.0f},  // 21 head yaw S7 (+-75)
};

static bool servoEnabled(int id) {
  return neckOn || id < FIRST_NECK_ID;
}

// ----------------------------------------------------------------- state ---
Adafruit_PWMServoDriver pca[2] = {
  Adafruit_PWMServoDriver(0x40, Wire),
  Adafruit_PWMServoDriver(0x41, Wire),
};
bool boardOk[2] = {false, false};

struct Motion {
  float startDeg;
  float targetDeg;
  uint32_t startMs;
  uint32_t durationMs;
};
float currentDeg[NUM_SERVOS];
Motion motion[NUM_SERVOS];
bool relaxed = true;

HardwareSerial &PiSerial = Serial1;
String lineBuf;

// --------------------------------------------------------------- helpers ---
static float clampDeg(int id, float deg) {
  if (deg < SERVOS[id].minDeg) return SERVOS[id].minDeg;
  if (deg > SERVOS[id].maxDeg) return SERVOS[id].maxDeg;
  return deg;
}

static void writeServo(int id, float deg) {
  const ServoDef &s = SERVOS[id];
  if (!boardOk[s.board] || !servoEnabled(id)) return;
  uint16_t us = PULSE_MIN_US + (uint16_t)((PULSE_MAX_US - PULSE_MIN_US) * (deg / 180.0f));
  pca[s.board].writeMicroseconds(s.channel, us);
}

bool driven[NUM_SERVOS];  // pulses are being sent to this servo
bool relayOn = false;

static void setRelay(bool on) {
  relayOn = on;
  digitalWrite(PIN_RELAY, on ? RELAY_CLOSED : RELAY_OPEN);
}

static void startMove(int id, float deg, uint32_t ms) {
  deg = clampDeg(id, deg);
  if (!driven[id] && servoEnabled(id)) {
    // first pulse after a relax: start from the last known angle, then ease
    writeServo(id, currentDeg[id]);
    driven[id] = true;
  }
  if (!relayOn) setRelay(true);  // only now, with pulses already on the servos
  motion[id].startDeg = currentDeg[id];
  motion[id].targetDeg = deg;
  motion[id].startMs = millis();
  motion[id].durationMs = ms;
  relaxed = false;
  if (ms == 0) {
    currentDeg[id] = deg;
    writeServo(id, deg);
  }
}

static void relaxAll() {
  for (int b = 0; b < 2; b++) {
    if (!boardOk[b]) continue;
    for (int ch = 0; ch < 16; ch++) {
      if (b == FAN_BOARD && ch == FAN_CHANNEL) continue;  // the fan keeps running
      pca[b].setPWM(ch, 0, 4096);  // full off
    }
  }
  for (int id = 0; id < NUM_SERVOS; id++) driven[id] = false;
  setRelay(false);
  relaxed = true;
}

static void neckOff() {
  for (int id = FIRST_NECK_ID; id < NUM_SERVOS; id++) {
    motion[id].durationMs = 0;
    motion[id].targetDeg = currentDeg[id];
    driven[id] = false;
    if (boardOk[SERVOS[id].board]) pca[SERVOS[id].board].setPWM(SERVOS[id].channel, 0, 4096);
  }
}

static bool fanOn = false;

static void setFan(bool on) {
  fanOn = on;
  if (!boardOk[FAN_BOARD]) return;
  if (on) pca[FAN_BOARD].setPWM(FAN_CHANNEL, 4096, 0);  // full on
  else pca[FAN_BOARD].setPWM(FAN_CHANNEL, 0, 4096);     // full off
}

static void reply(const String &s) {
  PiSerial.println(s);
  Serial.println(String("> ") + s);  // mirror on USB for debugging
}

// ------------------------------------------------------------------- IR ----
static uint16_t irBuf[IR_MAX_EDGES];

// Records one remote button press. Receiver output is LOW while IR is seen.
static int irLearn(uint32_t timeoutMs) {
  uint32_t start = millis();
  while (digitalRead(PIN_IR_RX) == HIGH) {
    if (millis() - start > timeoutMs) return -1;
  }
  int n = 0;
  int level = LOW;
  uint32_t edge = micros();
  while (n < IR_MAX_EDGES) {
    uint32_t now = micros();
    if (digitalRead(PIN_IR_RX) != level) {
      irBuf[n++] = (uint16_t)min<uint32_t>(now - edge, 65000);
      edge = now;
      level = !level;
    } else if (now - edge > 100000) {  // 100 ms of silence = end of signal
      break;
    }
  }
  if (n % 2 == 0 && n > 0) n--;  // end on a mark
  return n;
}

static void irSend(uint32_t khz, const uint16_t *t, int n) {
  ledcAttach(PIN_IR_TX, khz * 1000, 8);
  for (int i = 0; i < n; i++) {
    ledcWrite(PIN_IR_TX, (i % 2 == 0) ? 85 : 0);  // ~33% duty carrier on marks
    uint32_t until = micros() + t[i];
    while ((int32_t)(micros() - until) < 0) {}
  }
  ledcWrite(PIN_IR_TX, 0);
  ledcDetach(PIN_IR_TX);
  digitalWrite(PIN_IR_TX, LOW);
}

static bool probe(uint8_t addr) {
  Wire.beginTransmission(addr);
  return Wire.endTransmission() == 0;
}

// --------------------------------------------------------------- commands --
static void handleLine(String line) {
  line.trim();
  if (line.length() == 0) return;
  Serial.println(String("< ") + line);

  // split into tokens
  String tok[32];
  int n = 0;
  int start = 0;
  while (n < 32) {
    int sp = line.indexOf(' ', start);
    String t = (sp < 0) ? line.substring(start) : line.substring(start, sp);
    if (t.length()) tok[n++] = t;
    if (sp < 0) break;
    start = sp + 1;
  }
  String cmd = tok[0];
  cmd.toUpperCase();

  if (cmd == "PING") {
    reply(String("OK PONG pca1=") + (boardOk[0] ? "1" : "0") + " pca2=" + (boardOk[1] ? "1" : "0") +
          " neck=" + (neckOn ? "1" : "0"));
  } else if (cmd == "S") {
    if (n < 3) { reply("ERR usage: S <id> <deg> [ms]"); return; }
    int id = tok[1].toInt();
    if (id < 0 || id >= NUM_SERVOS) { reply("ERR bad id"); return; }
    if (!servoEnabled(id)) { reply("ERR neck disabled (send NECK 1)"); return; }
    float deg = tok[2].toFloat();
    uint32_t ms = (n >= 4) ? (uint32_t)tok[3].toInt() : 0;
    startMove(id, deg, ms);
    reply(String("OK ") + id + " " + String(clampDeg(id, deg), 1));
  } else if (cmd == "M") {
    if (n < 3) { reply("ERR usage: M <ms> <id>:<deg> ..."); return; }
    uint32_t ms = (uint32_t)tok[1].toInt();
    for (int i = 2; i < n; i++) {
      int c = tok[i].indexOf(':');
      if (c < 0) { reply("ERR bad pair " + tok[i]); return; }
      int id = tok[i].substring(0, c).toInt();
      if (id < 0 || id >= NUM_SERVOS) { reply("ERR bad id " + tok[i]); return; }
      if (!servoEnabled(id)) { reply("ERR neck disabled (send NECK 1)"); return; }
    }
    for (int i = 2; i < n; i++) {
      int c = tok[i].indexOf(':');
      startMove(tok[i].substring(0, c).toInt(), tok[i].substring(c + 1).toFloat(), ms);
    }
    reply("OK M");
  } else if (cmd == "HOME") {
    uint32_t ms = (n >= 2) ? (uint32_t)tok[1].toInt() : 500;
    // The neck is left alone: a joint-space move to 90 is not an IK pose.
    for (int id = 0; id < FIRST_NECK_ID; id++) startMove(id, SERVOS[id].homeDeg, ms);
    reply("OK HOME");
  } else if (cmd == "RELAX") {
    relaxAll();
    reply("OK RELAX");
  } else if (cmd == "GET") {
    String s = "OK";
    for (int id = 0; id < NUM_SERVOS; id++) s += " " + String(currentDeg[id], 1);
    reply(s);
  } else if (cmd == "LIMITS") {
    String s = "OK";
    for (int id = 0; id < NUM_SERVOS; id++)
      s += " " + String(id) + ":" + String(SERVOS[id].minDeg, 0) + ":" + String(SERVOS[id].maxDeg, 0);
    reply(s);
  } else if (cmd == "RELAY") {
    reply(String("OK RELAY ") + (relayOn ? "1" : "0"));
  } else if (cmd == "NECK") {
    if (n >= 2) {
      bool on = tok[1].toInt() != 0;
      if (on && !NECK_ALLOWED) { reply("ERR neck locked out in firmware (NECK_ALLOWED)"); return; }
      if (!on && neckOn) neckOff();
      neckOn = on;
    }
    reply(String("OK NECK ") + (neckOn ? "1" : "0"));
  } else if (cmd == "FAN") {
    if (n < 2) { reply(String("OK FAN ") + (fanOn ? "1" : "0")); return; }
    setFan(tok[1].toInt() != 0);
    reply(String("OK FAN ") + (fanOn ? "1" : "0"));
  } else if (cmd == "IRLEARN") {
    uint32_t timeoutMs = (n >= 2) ? (uint32_t)tok[1].toInt() : 10000;
    int count = irLearn(timeoutMs);
    if (count < 0) { reply("ERR IR timeout: no remote signal received"); return; }
    if (count < 8) { reply("ERR IR signal too short, try again closer to the receiver"); return; }
    String s = "OK IR " + String(count) + " ";
    for (int i = 0; i < count; i++) { if (i) s += ","; s += String(irBuf[i]); }
    reply(s);
  } else if (cmd == "IRSEND") {
    if (n < 3) { reply("ERR usage: IRSEND <khz> <t1,t2,...>"); return; }
    uint32_t khz = (uint32_t)tok[1].toInt();
    if (khz < 30 || khz > 60) { reply("ERR khz must be 30-60"); return; }
    int count = 0;
    int from = 0;
    String &list = tok[2];
    while (count < IR_MAX_EDGES && from < (int)list.length()) {
      int comma = list.indexOf(',', from);
      String v = (comma < 0) ? list.substring(from) : list.substring(from, comma);
      irBuf[count++] = (uint16_t)v.toInt();
      if (comma < 0) break;
      from = comma + 1;
    }
    irSend(khz, irBuf, count);
    reply("OK IRSEND " + String(count));
  } else {
    reply("ERR unknown command " + cmd);
  }
}

// ------------------------------------------------------------ setup/loop ---
void setup() {
  Serial.begin(115200);
  PiSerial.begin(UART_BAUD, SERIAL_8N1, PIN_UART_RX, PIN_UART_TX);
  lineBuf.reserve(4096);
  pinMode(PIN_RELAY, OUTPUT);
  digitalWrite(PIN_RELAY, RELAY_OPEN);  // first thing: servo power off
  pinMode(PIN_IR_RX, INPUT_PULLUP);
  pinMode(PIN_IR_TX, OUTPUT);
  digitalWrite(PIN_IR_TX, LOW);
  Wire.begin(PIN_SDA, PIN_SCL);
  Wire.setClock(400000);

  const uint8_t addrs[2] = {0x40, 0x41};
  for (int b = 0; b < 2; b++) {
    boardOk[b] = probe(addrs[b]);
    if (boardOk[b]) {
      pca[b].begin();
      pca[b].setOscillatorFrequency(27000000);
      pca[b].setPWMFreq(50);
    }
    Serial.printf("PCA9685 0x%02X: %s\n", addrs[b], boardOk[b] ? "found" : "MISSING");
  }

  for (int id = 0; id < NUM_SERVOS; id++) {
    currentDeg[id] = SERVOS[id].homeDeg;
    motion[id] = {currentDeg[id], currentDeg[id], 0, 0};
  }
  // Servos stay relaxed until the Pi sends HOME or a move. This avoids a
  // violent jump to home on every ESP32 reset.
  relaxAll();
  setFan(true);  // cool the Pi and the servos inside the closed head
  reply("OK READY");
}

void loop() {
  while (PiSerial.available()) {
    char c = (char)PiSerial.read();
    if (c == '\n') { handleLine(lineBuf); lineBuf = ""; }
    else if (c != '\r' && lineBuf.length() < 4096) lineBuf += c;
  }

  // eased motion, ~100 Hz
  static uint32_t lastStep = 0;
  uint32_t now = millis();
  if (relaxed || now - lastStep < 10) return;
  lastStep = now;
  for (int id = 0; id < NUM_SERVOS; id++) {
    Motion &m = motion[id];
    if (m.durationMs == 0 || currentDeg[id] == m.targetDeg) continue;
    float t = (float)(now - m.startMs) / (float)m.durationMs;
    if (t >= 1.0f) t = 1.0f;
    float e = t * t * (3.0f - 2.0f * t);  // smoothstep
    currentDeg[id] = m.startDeg + (m.targetDeg - m.startDeg) * e;
    if (t >= 1.0f) currentDeg[id] = m.targetDeg;
    writeServo(id, currentDeg[id]);
  }
}
