// Vision Robot Head - ESP32-S3 servo controller
//
// Receives simple text commands from the Raspberry Pi over UART and drives
// the two PCA9685 boards. Hard safety limits live HERE, so a bug on the Pi
// side can never push the jaw past 15 degrees.
//
// Wiring (from Robot_Kafa_Montaj_Kilavuzu.pdf, page 15):
//   I2C  : SDA GPIO8, SCL GPIO9  -> PCA9685 #1 (0x40) and #2 (0x41)
//   UART : TX GPIO5 -> Pi pin 10 (RX),  RX GPIO6 <- Pi pin 8 (TX)
//
// Servo ids used by the protocol:
//   0 = jaw MG996R            (PCA #1 ch 0)   0 deg = closed, max 15 deg
//   1 = left eye up/down      (PCA #2 ch 0)   S_GozL_S1
//   2 = left eye left/right   (PCA #2 ch 1)   S_GozL_S2
//   3 = left upper lid        (PCA #2 ch 2)   S_GozL_S3
//   4 = left lower lid        (PCA #2 ch 3)   S_GozL_S4
//   5 = right eye up/down     (PCA #2 ch 4)   S_GozR_S1
//   6 = right eye left/right  (PCA #2 ch 5)   S_GozR_S2
//   7 = right upper lid       (PCA #2 ch 6)   S_GozR_S3
//   8 = right lower lid       (PCA #2 ch 7)   S_GozR_S4
//
// Protocol: one ASCII command per line, 115200 baud, reply "OK ..." or "ERR ...".
//   PING                    -> OK PONG
//   S <id> <deg> [ms]       move one servo (eased over ms, default 0 = immediate)
//   M <ms> <id>:<deg> ...   move several servos together over ms
//   HOME [ms]               eyes/lids 90, jaw 0
//   RELAX                   stop sending pulses (servos go limp)
//   GET                     -> OK <deg0> <deg1> ... <deg8>
//   LIMITS                  -> OK id:min:max ...
//   IRLEARN [timeout_ms]    wait for a remote button press on the IR receiver
//                           -> OK IR <count> <mark,space,mark,...>  (microseconds)
//   IRSEND <khz> <mark,space,...>   transmit raw timings on the IR LED
//
// IR (optional, about $2 of parts) makes the head a universal remote for TVs
// and AC units of any brand by learning and replaying their remote's signals:
//   IR LED   : GPIO4 -> 220 ohm -> base of a 2N2222/S8050 NPN; LED from 5V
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
static const int PIN_IR_TX = 4;
static const int PIN_IR_RX = 7;
static const int IR_MAX_EDGES = 600;   // long AC frames need ~300-450

static const int NUM_SERVOS = 9;
static const uint16_t PULSE_MIN_US = 500;   // pulse at 0 deg
static const uint16_t PULSE_MAX_US = 2500;  // pulse at 180 deg

struct ServoDef {
  uint8_t board;     // 0 = PCA #1 (0x40), 1 = PCA #2 (0x41)
  uint8_t channel;
  float minDeg;      // hard limits, never exceeded
  float maxDeg;
  float homeDeg;
};

// Eye/lid limits are a conservative +-30 deg around 90 until you have
// checked your linkages. Widen them only after the mechanical test in the
// assembly guide (eye ~25 up, ~30 down, ~20 sideways without binding).
static const ServoDef SERVOS[NUM_SERVOS] = {
  {0, 0,  0.0f,  15.0f,  0.0f},  // 0 jaw  (guide: max 15 deg)
  {1, 0, 60.0f, 120.0f, 90.0f},  // 1 L eye up/down
  {1, 1, 60.0f, 120.0f, 90.0f},  // 2 L eye left/right
  {1, 2, 60.0f, 120.0f, 90.0f},  // 3 L upper lid
  {1, 3, 60.0f, 120.0f, 90.0f},  // 4 L lower lid
  {1, 4, 60.0f, 120.0f, 90.0f},  // 5 R eye up/down
  {1, 5, 60.0f, 120.0f, 90.0f},  // 6 R eye left/right
  {1, 6, 60.0f, 120.0f, 90.0f},  // 7 R upper lid
  {1, 7, 60.0f, 120.0f, 90.0f},  // 8 R lower lid
};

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
  if (!boardOk[s.board]) return;
  uint16_t us = PULSE_MIN_US + (uint16_t)((PULSE_MAX_US - PULSE_MIN_US) * (deg / 180.0f));
  pca[s.board].writeMicroseconds(s.channel, us);
}

static void startMove(int id, float deg, uint32_t ms) {
  deg = clampDeg(id, deg);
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
    for (int ch = 0; ch < 16; ch++) pca[b].setPWM(ch, 0, 4096);  // full off
  }
  relaxed = true;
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
  String tok[24];
  int n = 0;
  int start = 0;
  while (n < 24) {
    int sp = line.indexOf(' ', start);
    String t = (sp < 0) ? line.substring(start) : line.substring(start, sp);
    if (t.length()) tok[n++] = t;
    if (sp < 0) break;
    start = sp + 1;
  }
  String cmd = tok[0];
  cmd.toUpperCase();

  if (cmd == "PING") {
    reply(String("OK PONG pca1=") + (boardOk[0] ? "1" : "0") + " pca2=" + (boardOk[1] ? "1" : "0"));
  } else if (cmd == "S") {
    if (n < 3) { reply("ERR usage: S <id> <deg> [ms]"); return; }
    int id = tok[1].toInt();
    if (id < 0 || id >= NUM_SERVOS) { reply("ERR bad id"); return; }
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
    }
    for (int i = 2; i < n; i++) {
      int c = tok[i].indexOf(':');
      startMove(tok[i].substring(0, c).toInt(), tok[i].substring(c + 1).toFloat(), ms);
    }
    reply("OK M");
  } else if (cmd == "HOME") {
    uint32_t ms = (n >= 2) ? (uint32_t)tok[1].toInt() : 500;
    for (int id = 0; id < NUM_SERVOS; id++) startMove(id, SERVOS[id].homeDeg, ms);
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
