/*
 * ╔══════════════════════════════════════════════════════════════╗
 * ║          NAVIS — ESP32 Robot Controller                     ║
 * ║          Robo Manthan Pvt. Ltd.                             ║
 * ╠══════════════════════════════════════════════════════════════╣
 * ║  Receives CSV commands from Python backend over USB Serial  ║
 * ║  Format:  eyes,right_hand,left_hand,speaking\n             ║
 * ║  Each value is 0 (closed/idle) or 1 (open/active)          ║
 * ╠══════════════════════════════════════════════════════════════╣
 * ║  WIRING (suggested GPIO pins):                              ║
 * ║    Mouth  servo  → GPIO 13                                  ║
 * ║    Eyes   servo  → GPIO 12  (controls both eyes together)   ║
 * ║    R-Hand servo  → GPIO 14                                  ║
 * ║    L-Hand servo  → GPIO 27                                  ║
 * ║                                                             ║
 * ║  All servo signal wires need 3.3V-to-5V level shifting      ║
 * ║  OR use servos that accept 3.3V logic directly.             ║
 * ║  Power the servo rail (5V) independently — NOT from ESP32!  ║
 * ╚══════════════════════════════════════════════════════════════╝
 */

#include <ESP32Servo.h> // Install via: Sketch → Include Library → "ESP32Servo"
#include <WiFi.h>
#include <WiFiUdp.h>

// ── Linker Fix for ESP32 Core 3.x ─────────────────────────────
// Some versions of the ESP32 core have a bug where 'btInUse' is
// undefined if Bluetooth is not used. This stub fixes it.
extern "C" bool btInUse() { return false; }

const char *ssid = "ACT_5G";
const char *password = "18001723";

unsigned int localUdpPort = 4210;
WiFiUDP udp;
char incomingPacket[255];

// ── Pin Definitions ───────────────────────────────────────────
#define PIN_MOUTH 18
#define PIN_EYES 12

// Status LED (built-in on most ESP32 boards)
#define PIN_LED 2

// ── Servo Angle Config ────────────────────────────────────────
// Tune these angles to match your robot's physical build.
#define MOUTH_OPEN 50  // degrees — jaw down
#define MOUTH_CLOSED 0 // degrees — jaw up / resting

#define EYES_OPEN 90   // degrees — eyelids raised
#define EYES_CLOSED 40 // degrees — eyelids lowered (blink/idle)

// ── Timeout Config ─────────────────────────────────────────────

// Timeout: if no valid packet received in this many ms,
// reset all servos to idle (safe fallback).
#define TIMEOUT_MS 2000

// ── Servo Objects ─────────────────────────────────────────────
Servo mouthServo;
Servo eyesServo;

// ── State Tracking ────────────────────────────────────────────
int lastEyes = -1; // -1 = uninitialized (force first write)
int lastSpeaking = -1;

unsigned long lastPacketTime = 0; // For connection timeout detection
bool connected = false;

// ── Animation Variables ───────────────────────────────────────
unsigned long talkStartTime = 0;
unsigned long lastMouthUpdate = 0;
bool mouthIsOpen = false;

// ──────────────────────────────────────────────────────────────
void setup() {
  Serial.begin(115200);

  // 1. Connect to WiFi
  WiFi.begin(ssid, password);
  Serial.print("Connecting to WiFi");
  while (WiFi.status() != WL_CONNECTED) {
    delay(500);
    Serial.print(".");
  }
  Serial.println();
  Serial.printf("Connected to %s\n", ssid);
  Serial.printf("IP address: %s\n", WiFi.localIP().toString().c_str());

  // 2. Start UDP Server
  udp.begin(localUdpPort);
  Serial.printf("Listening for Navis UDP on port %d\n", localUdpPort);

  pinMode(PIN_LED, OUTPUT);
  digitalWrite(PIN_LED, LOW);

  // Attach servos — ESP32Servo allocates hardware PWM timers
  mouthServo.attach(PIN_MOUTH, 500, 2400);
  eyesServo.attach(PIN_EYES, 500, 2400);

  // Start in safe idle position
  resetServos();

  Serial.println("NAVIS ESP32 Ready — waiting for commands...");
}

// ──────────────────────────────────────────────────────────────
void loop() {
  // ── Read incoming UDP packet ─────────────────────────────────
  int packetSize = udp.parsePacket();
  if (packetSize) {
    int len = udp.read(incomingPacket, 255);
    if (len > 0) {
      incomingPacket[len] = 0;
    }
    String line = String(incomingPacket);
    line.trim();

    // Log the received data for debugging
    Serial.printf("📥 Received: %s\n", line.c_str());

    // Expect exactly 1 comma → 2 fields: "eyes,speaking"
    if (countCommas(line) == 1) {
      int eyes = parseField(line, 0);
      int speaking = parseField(line, 1);

      // Validate — each field must be 0 or 1
      if (isValid(eyes) && isValid(speaking)) {
        applyState(eyes, speaking);
        lastPacketTime = millis();

        if (!connected) {
          connected = true;
          digitalWrite(PIN_LED, HIGH); // LED on = connected
          Serial.println("✅ Data Flow Active: Connected to Python backend.");
        }
      }
    }
  }

  // ── Connection timeout: reset to idle if backend stops ───────
  if (connected && (millis() - lastPacketTime > TIMEOUT_MS)) {
    connected = false;
    digitalWrite(PIN_LED, LOW);
    resetServos();
    Serial.println(
        "📡 DISCONNECTED: No packets received from Python. Resetting to idle.");
  }

  // ── Periodic WiFi Status Heartbeat ───────────────────────────
  static unsigned long lastWiFiCheck = 0;
  if (millis() - lastWiFiCheck > 5000) {
    lastWiFiCheck = millis();
    if (WiFi.status() != WL_CONNECTED) {
      Serial.println("📶 WiFi LOST! The robot is now offline.");
      digitalWrite(PIN_LED, LOW);
    } else if (!connected) {
      Serial.printf("📶 WiFi OK (%d dBm) | Waiting for Navis Python data...\n",
                    WiFi.RSSI());
    }
  }

  // ── Mouth Animation Loop ─────────────────────────────────────
  if (lastSpeaking == 1) {
    if (millis() - lastMouthUpdate > 200) { // Toggle every 500ms (1 cycle/sec)
      lastMouthUpdate = millis();
      mouthIsOpen = !mouthIsOpen;
      mouthServo.write(mouthIsOpen ? MOUTH_OPEN : MOUTH_CLOSED);
    }
  }
}

// ──────────────────────────────────────────────────────────────
// applyState — moves servos only when their value changes.
// This prevents servo jitter from identical redundant writes.
// ──────────────────────────────────────────────────────────────
void applyState(int eyes, int speaking) {
  if (speaking != lastSpeaking) {
    if (speaking == 1) {
      talkStartTime = millis();
      // Animation loop handles smooth writing
    } else {
      mouthServo.write(MOUTH_CLOSED);
    }
    lastSpeaking = speaking;
  }

  if (eyes != lastEyes) {
    eyesServo.write(eyes ? EYES_OPEN : EYES_CLOSED);
    lastEyes = eyes;
  }
}

// ──────────────────────────────────────────────────────────────
// resetServos — safe idle position for all joints
// ──────────────────────────────────────────────────────────────
void resetServos() {
  mouthServo.write(MOUTH_CLOSED);
  eyesServo.write(EYES_OPEN); // Eyes open by default when idle

  lastEyes = 1; // Eyes start open
  lastSpeaking = 0;
}

// ──────────────────────────────────────────────────────────────
// parseField — extracts the Nth comma-separated integer from str
// ──────────────────────────────────────────────────────────────
int parseField(const String &str, int fieldIndex) {
  int commaCount = 0;
  int start = 0;

  for (int i = 0; i <= str.length(); i++) {
    if (i == str.length() || str[i] == ',') {
      if (commaCount == fieldIndex) {
        return str.substring(start, i).toInt();
      }
      commaCount++;
      start = i + 1;
    }
  }
  return -1; // Field not found
}

// ──────────────────────────────────────────────────────────────
// countCommas — counts commas in a string (used for validation)
// ──────────────────────────────────────────────────────────────
int countCommas(const String &str) {
  int count = 0;
  for (char c : str) {
    if (c == ',')
      count++;
  }
  return count;
}

// ──────────────────────────────────────────────────────────────
// isValid — ensures value is strictly 0 or 1
// ──────────────────────────────────────────────────────────────
bool isValid(int val) { return (val == 0 || val == 1); }
