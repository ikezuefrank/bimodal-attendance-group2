/* =====================================================================
   Bimodal Biometric Attendance — Group 2  (PC-orchestrated terminal)
   ESP32-S3 · Fingerprint (R503) + Voice (INMP441) + OLED + active buzzer

   Works over USB **and** WiFi. The board runs its own WiFi hotspot
   (SoftAP) + a TCP server; it ALSO keeps the USB serial link. All I/O is
   routed to the "active link": whichever side (USB or the WiFi client)
   last sent a command — so if you're plugged in it talks over USB, and if
   a WiFi client is connected it talks over WiFi. The PC is still the
   orchestrator/single source of truth (keeps the OLED + web UI in sync).

   WiFi hotspot:  SSID "Attendance-G2"  pass "attend1234"  ->  192.168.4.1:3333

   Wiring (3.3V only):
     OLED SSD1306 I2C : SDA=GPIO41, SCL=GPIO42 (0x3C)
     INMP441 I2S mic  : SCK=GPIO15, WS=GPIO16, SD=GPIO17  (L/R -> GND)
     Fingerprint UART : sensorTX(yellow)->GPIO2(RX), sensorRX(WHITE)->GPIO18(TX),
                        wakeup(blue)->GPIO5, green=GND/shield (unused)
     Buzzer (active)  : + ->GPIO4 , - ->GND
   FQBN: esp32:esp32:esp32s3:USBMode=hwcdc,CDCOnBoot=cdc

   Protocol (newline-terminated text):
     PC->ESP: PING BEEP[n] TONE<name> SCREEN|l1|l2|l3 BIG<c> SCAN ON/OFF
              CAP<b> STORE<id> RECORD COUNT DELETE<id> EMPTY IDLE
     ESP->PC: READY  LOG|...  EVENT|finger=match|id|conf / nomatch
              EVENT|cap=<b>|ok/fail  EVENT|store|ok/fail  CAPTURE|...END
   ===================================================================== */

#include <Wire.h>
#include <Adafruit_GFX.h>
#include <Adafruit_SSD1306.h>
#include <Adafruit_Fingerprint.h>
#include <ESP_I2S.h>
#include <WiFi.h>

// ---------------- Pins ----------------
#define PIN_OLED_SDA 41
#define PIN_OLED_SCL 42
#define PIN_I2S_SCK  15
#define PIN_I2S_WS   16
#define PIN_I2S_SD   17
#define PIN_FP_RX     2
#define PIN_FP_TX    18
#define PIN_FP_WAKE   5
#define PIN_BUZZER    4

// ---------------- Audio / VAD ----------------
#define SAMPLE_RATE  16000
#define MAX_REC_MS   6000
#define MAX_AUDIO_BYTES ((SAMPLE_RATE / 1000) * MAX_REC_MS * 2)   // 192000
#define MIC_GAIN     6
#define CAP_TIMEOUT  15000
#define MIN_REC_MS       800
#define NOSPEECH_MS      4000
#define SILENCE_HANG_MS  800
#define VAD_LEVEL        300
#define CHUNK_BYTES      1024

// ---------------- WiFi ----------------
#define AP_SSID  "Attendance-G2"
#define AP_PASS  "attend1234"      // >= 8 chars
#define TCP_PORT 3333

// ---------------- Globals ----------------
Adafruit_SSD1306 oled(128, 64, &Wire, -1);
HardwareSerial   FPSerial(1);
Adafruit_Fingerprint finger(&FPSerial);
I2SClass         I2S;
bool             oledOK = false, i2sOK = false, fpOK = false;
uint8_t         *audioBuf = nullptr;
bool             scanOn = false, fingerDown = false;

WiFiServer  server(TCP_PORT);
WiFiClient  wclient;
Stream     *gLink =&Serial;          // active I/O link (USB by default)
String      usbBuf, wifiBuf;

// ===================================================================
//  OLED + buzzer
// ===================================================================
void oledMsg(const String &l1, const String &l2 = "", const String &l3 = "") {
  if (!oledOK) return;
  oled.clearDisplay(); oled.setTextColor(SSD1306_WHITE);
  oled.setTextSize(2); oled.setCursor(0, 0);  oled.println(l1);
  oled.setTextSize(1);
  oled.setCursor(0, 30); oled.println(l2);
  oled.setCursor(0, 46); oled.println(l3);
  oled.display();
}
void oledBig(const String &s) {
  if (!oledOK) return;
  oled.clearDisplay(); oled.setTextColor(SSD1306_WHITE);
  oled.setTextSize(7); oled.setCursor(48, 6); oled.println(s);
  oled.display();
}
void idleScreen() {
  oledMsg("Ready", "AP " AP_SSID, WiFi.softAPIP().toString() + ":" + String(TCP_PORT));
}

void beep(int n) { for (int i = 0; i < n; i++) { digitalWrite(PIN_BUZZER, HIGH); delay(110); digitalWrite(PIN_BUZZER, LOW); if (i < n - 1) delay(90); } }
void buzz(int on, int off) { digitalWrite(PIN_BUZZER, HIGH); delay(on); digitalWrite(PIN_BUZZER, LOW); if (off) delay(off); }
void playTone(const String &n) {
  if (n == "online")      { buzz(60, 60); buzz(60, 60); buzz(220, 0); }
  else if (n == "prompt") { buzz(70, 0); }
  else if (n == "record") { buzz(40, 55); buzz(40, 0); }
  else if (n == "ok")     { buzz(85, 80); buzz(85, 0); }
  else if (n == "done")   { buzz(90, 70); buzz(90, 70); buzz(90, 0); }
  else if (n == "error")  { buzz(600, 0); }
  else                    { buzz(90, 0); }
}

// ===================================================================
//  Fingerprint (PC-driven)
// ===================================================================
void capToBuffer(int buf) {
  unsigned long t0 = millis();
  while (finger.getImage() != FINGERPRINT_OK) {
    if (millis() - t0 > CAP_TIMEOUT) { gLink->printf("EVENT|cap=%d|fail|timeout\n", buf); return; }
    delay(50);
  }
  if (finger.image2Tz(buf) != FINGERPRINT_OK) { gLink->printf("EVENT|cap=%d|fail|feature\n", buf); return; }
  gLink->printf("EVENT|cap=%d|ok\n", buf);
}
void storeTemplate(int id) {
  if (finger.createModel()  != FINGERPRINT_OK) { gLink->println("EVENT|store|fail|merge"); return; }
  if (finger.storeModel(id) != FINGERPRINT_OK) { gLink->println("EVENT|store|fail|write"); return; }
  gLink->printf("EVENT|store|ok|%d\n", id);
}

// ===================================================================
//  Audio capture with VAD (auto-stop when the speaker is done)
// ===================================================================
void recordAndSend() {
  if (!audioBuf || !i2sOK) { gLink->println("LOG|record_fail_noaudio"); return; }
  size_t got = 0; bool started = false; int silenceMs = 0;
  unsigned long t0 = millis();
  while (got + CHUNK_BYTES <= MAX_AUDIO_BYTES) {
    size_t n = I2S.readBytes((char *)(audioBuf + got), CHUNK_BYTES);
    if (n == 0) break;
    int16_t *c = (int16_t *)(audioBuf + got); size_t ns = n / 2; long sum = 0;
    for (size_t i = 0; i < ns; i++) sum += abs((int)c[i]);
    long meanAbs = ns ? sum / (long)ns : 0;
    got += n;
    int chunkMs = (int)(ns * 1000 / SAMPLE_RATE);
    unsigned long elapsed = millis() - t0;
    if (meanAbs > VAD_LEVEL) { started = true; silenceMs = 0; }
    else if (started)        { silenceMs += chunkMs; }
    if (started && silenceMs >= SILENCE_HANG_MS && elapsed >= MIN_REC_MS) break;
    if (!started && elapsed >= NOSPEECH_MS) break;
  }
  int16_t *s = (int16_t *)audioBuf; size_t nSamp = got / 2;
  for (size_t i = 0; i < nSamp; i++) {
    int32_t v = (int32_t)s[i] * MIC_GAIN;
    if (v >  32767) v =  32767; if (v < -32768) v = -32768;
    s[i] = (int16_t)v;
  }
  uint32_t crc = 0;
  for (size_t i = 0; i < got; i++) crc = (crc + audioBuf[i]) & 0xFFFF;
  gLink->printf("CAPTURE|finger_id=0|finger_conf=0|sr=%d|bits=16|ch=1|audio_len=%d|crc=%u\n",
               SAMPLE_RATE, (int)got, crc);
  gLink->write(audioBuf, got);
  gLink->print("\nEND\n");
  gLink->flush();
}

// ===================================================================
//  Command handling
// ===================================================================
int argInt(const String &cmd, int from, int fallback) {
  String rest = cmd.substring(from); rest.trim();
  return rest.length() ? rest.toInt() : fallback;
}

void handleCommand(const String &cmd) {
  if (cmd == "PING") {
    gLink->println("LOG|pong");
  } else if (cmd == "IDLE") {
    scanOn = false; fingerDown = false; idleScreen();
  } else if (cmd.startsWith("BEEP")) {
    beep(argInt(cmd, 4, 1));
  } else if (cmd.startsWith("TONE ")) {
    playTone(cmd.substring(5));
  } else if (cmd.startsWith("BIG ")) {
    oledBig(cmd.substring(4));
  } else if (cmd.startsWith("SCREEN|")) {
    String body = cmd.substring(7);
    String l[3] = {"", "", ""}; int idx = 0, start = 0;
    for (int i = 0; i <= (int)body.length() && idx < 3; i++)
      if (i == (int)body.length() || body[i] == '|') { l[idx++] = body.substring(start, i); start = i + 1; }
    oledMsg(l[0], l[1], l[2]);
  } else if (cmd == "SCAN ON") {
    scanOn = true; fingerDown = false; gLink->println("LOG|scan_on");
  } else if (cmd == "SCAN OFF") {
    scanOn = false; gLink->println("LOG|scan_off");
  } else if (cmd.startsWith("CAP ")) {
    capToBuffer(argInt(cmd, 4, 1));
  } else if (cmd.startsWith("STORE ")) {
    storeTemplate(argInt(cmd, 6, 1));
  } else if (cmd == "RECORD") {
    recordAndSend();
  } else if (cmd == "COUNT") {
    finger.getTemplateCount();
    gLink->printf("LOG|templates=%d\n", finger.templateCount);
  } else if (cmd.startsWith("DELETE ")) {
    int id = argInt(cmd, 7, -1);
    gLink->printf("LOG|delete=%d|%s\n", id, finger.deleteModel(id) == FINGERPRINT_OK ? "ok" : "fail");
  } else if (cmd == "EMPTY") {
    gLink->printf("LOG|empty=%s\n", finger.emptyDatabase() == FINGERPRINT_OK ? "ok" : "fail");
  } else if (cmd == "WIFI") {
    gLink->printf("LOG|wifi|ip=%s|sta=%d\n", WiFi.softAPIP().toString().c_str(), WiFi.softAPgetStationNum());
  }
}

// Read available bytes from one transport; dispatch full lines (and mark it active).
void pumpLink(Stream *s, String &buf) {
  while (s->available()) {
    char c = (char)s->read();
    if (c == '\n' || c == '\r') { if (buf.length()) { gLink =s; handleCommand(buf); buf = ""; } }
    else buf += c;
  }
}

// ===================================================================
//  Setup / loop
// ===================================================================
void setup() {
  Serial.begin(921600);
  delay(300);

  pinMode(PIN_BUZZER, OUTPUT); digitalWrite(PIN_BUZZER, LOW);
  pinMode(PIN_FP_WAKE, INPUT_PULLDOWN);

  Wire.begin(PIN_OLED_SDA, PIN_OLED_SCL);
  oledOK = oled.begin(SSD1306_SWITCHCAPVCC, 0x3C);
  Serial.printf("LOG|oled=%s\n", oledOK ? "ok" : "FAIL");

  FPSerial.begin(57600, SERIAL_8N1, PIN_FP_RX, PIN_FP_TX);
  finger.begin(57600); delay(50);
  fpOK = finger.verifyPassword();
  Serial.printf("LOG|fingerprint=%s\n", fpOK ? "ok" : "FAIL");

  I2S.setPins(PIN_I2S_SCK, PIN_I2S_WS, -1, PIN_I2S_SD, -1);
  i2sOK = I2S.begin(I2S_MODE_STD, SAMPLE_RATE, I2S_DATA_BIT_WIDTH_16BIT, I2S_SLOT_MODE_MONO, I2S_STD_SLOT_LEFT);
  Serial.printf("LOG|i2s=%s\n", i2sOK ? "ok" : "FAIL");

  audioBuf = (uint8_t *)ps_malloc(MAX_AUDIO_BYTES);
  if (!audioBuf) audioBuf = (uint8_t *)malloc(MAX_AUDIO_BYTES);
  Serial.printf("LOG|audiobuf=%s\n", audioBuf ? "ok" : "FAIL");

  WiFi.mode(WIFI_AP);
  bool ap = WiFi.softAP(AP_SSID, AP_PASS);
  WiFi.setSleep(false);                 // keep the SoftAP responsive (no modem sleep)
  server.begin();
  Serial.printf("LOG|softap=%s|ssid=%s|ip=%s|port=%d\n",
                ap ? "ok" : "FAIL", AP_SSID, WiFi.softAPIP().toString().c_str(), TCP_PORT);

  idleScreen();
  playTone("online");
  Serial.println("READY");
}

void loop() {
  // Accept a WiFi client (single client). New connection becomes the active link.
  if (!wclient.connected()) {
    WiFiClient nc = server.accept();
    if (nc) { wclient = nc; wclient.setNoDelay(true); wifiBuf = ""; gLink =&wclient; wclient.println("READY"); }
  }
  if (gLink == &wclient && !wclient.connected()) gLink = &Serial;

  pumpLink(&Serial, usbBuf);
  if (wclient.connected()) pumpLink(&wclient, wifiBuf);

  if (scanOn) {
    if (!fingerDown) {
      if (finger.getImage() == FINGERPRINT_OK) {
        fingerDown = true;
        if (finger.image2Tz() == FINGERPRINT_OK && finger.fingerSearch() == FINGERPRINT_OK)
          gLink->printf("EVENT|finger=match|id=%d|conf=%u\n", finger.fingerID, finger.confidence);
        else
          gLink->println("EVENT|finger=nomatch");
      }
    } else if (finger.getImage() == FINGERPRINT_NOFINGER) {
      fingerDown = false;
    }
  }
  delay(20);
}
