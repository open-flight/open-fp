// Pass/fail test for assembled ADC boards (rev B). Plug a board onto the UNO Q and it tests
// itself; tools/bench/board_test.py judges the numbers and shows the result in a browser.
// Flash: tools/bench/flash.sh bench/board_test
//
// While waiting it probes the bus every 250 ms (write a pattern to each ADC, read it back) and
// leaves the chip-selects undriven in between, so a board can go on with the Q running. Three
// probes in a row that find any ADC start the test; two in a row that find none mean it came off.
//
// The test runs all 8 channels at once. Each ADC gets its own register pattern and must read it
// back (a crossed or bridged chip-select shows up as another channel's pattern). Then each one
// measures, against its internal 2.048 V reference or ratiometrically against REFP0/REFN0
// (wired to 3V3/GND, so a full-scale code means AVDD):
//   avdd   (AVDD-AVSS)/4, internal reference           the 3V3 rail at the chip (this monitor
//                                                      always uses the internal reference)
//   ain1i  AIN1-AVSS, internal reference               AIN1 in volts...
//   ain1   AIN1-AVSS, ratiometric                      ...and as a fraction of the reference:
//                                                      half scale from the 1.5k/1.5k divider, and
//                                                      ain1i / ain1 is the reference voltage
//   ain0   AIN0-AVSS, ratiometric                      floats with nothing in the JST
//   up     AIN0-AVSS with 50 uA from IDAC1 into AIN0    an open AIN0 charges up towards AVDD
//   sink   AIN1-AIN0, 10 uA burn-out sources on        ...and is pulled back down to AVSS
//   noise  inputs shorted inside the ADC, gain 128, 1000 SPS: its own noise and offset
// and counts L1's DRDY pulses (the only DRDY wired) for 200 ms.
//
// Output lines, read with `arduino-app-cli monitor`:
//   H,board_test,<version>                                  sketch started (power-up or reset)
//   W,<on>,<version>                                        every 2 s: 0 waiting, 1 board on
//   P,<mask>,<forced>                                       testing; mask (hex) = ADCs that answered
//   B,<ch>,<r0r1r2r3>                                       readback of the channel's own pattern
//   M,<what>,<ch>,<ok>,<n>,<mean>,<std>,<min>,<max>,<rep>   a measurement in ADC codes; ok = the
//                                                           ADC took the setup; rep = reads equal
//                                                           to the one before
//   D,<pulses>,<ms>                                         L1 DRDY falling edges in <ms>
//   F                                                       test done
//   G                                                       board removed
// Key: 't' tests now, even if no ADC answers (a board with no power shows up this way).
#include <Arduino_RouterBridge.h>
#include <SPI.h>
#include <string.h>
#include "ads1220.h"

#define VERSION "2"  // bump with SKETCH_VERSION in tools/bench/board_test.py

constexpr uint8_t NCH = 8;
const char *const NAMES[NCH] = {"L1", "L2", "L3", "L4", "R1", "R2", "R3", "R4"};
const uint8_t CS[NCH] = {3, 4, 5, 6, 7, 8, 9, A2};  // docs/harness.md; never D10 (SPI NSS)
constexpr uint8_t DRDY_PIN = 2;                      // L1's DRDY only
constexpr uint32_t PROBE_MS = 250, HEARTBEAT_MS = 2000, KEY_POLL_MS = 200;
constexpr uint8_t FOUND_PROBES = 3, GONE_PROBES = 2;
constexpr int SAMPLES = 40;
constexpr uint32_t SAMPLE_US = 1250;  // slower than the 1000 SPS conversions, so each read is new
constexpr uint32_t DRDY_MS = 200;

struct Mode {
  const char *what;
  uint8_t regs[4];
  uint16_t settleMs;  // after START; the test currents need time to charge the 11 nF input filter
};
const Mode MODES[] = {
    {"avdd", {0xD1, 0xC4, 0x00, 0x00}, 6},
    {"ain1i", {0x91, 0xC4, 0x00, 0x00}, 6},
    {"ain1", {0x91, 0xC4, 0x40, 0x00}, 6},
    {"ain0", {0x81, 0xC4, 0x40, 0x00}, 6},
    {"up", {0x81, 0xC4, 0x42, 0x20}, 20},  // IDAC 50 uA (reg 2), IDAC1 to AIN0 (reg 3)
    {"sink", {0x61, 0xC5, 0x40, 0x00}, 40},
    {"noise", {0xEE, 0xC4, 0x40, 0x00}, 6},
};
constexpr uint8_t NMODES = sizeof(MODES) / sizeof(MODES[0]);

struct Stat {
  bool ok;
  uint32_t n, rep;
  int64_t sum;
  double sumsq;
  int32_t vmin, vmax, last;
};
Stat stats[NMODES][NCH];
uint8_t readback[NCH][4];
volatile uint32_t drdyCount = 0;
void onDrdy() { drdyCount++; }  // ISR: count only

enum State { WAITING, ON_BOARD };
State state = WAITING;
uint8_t streak = 0;
uint32_t lastProbe = 0, lastBeat = 0, lastKey = 0;

// A register value only channel i gets: MUX = i (every value 0-7 is a valid input pair).
void pattern(uint8_t i, uint8_t r[4]) {
  r[0] = (uint8_t)((i << 4) | 0x0E);
  r[1] = 0xC4;
  r[2] = 0x40;
  r[3] = 0x00;
}

void writeRegs(uint8_t cs, const uint8_t r[4]) {
  SPI.beginTransaction(ads1220::SPI_CFG);
  digitalWrite(cs, LOW);
  SPI.transfer(ads1220::CMD_WREG_ALL);
  for (int k = 0; k < 4; k++) SPI.transfer(r[k]);
  digitalWrite(cs, HIGH);
  SPI.endTransaction();
}

void readRegs(uint8_t cs, uint8_t r[4]) {
  SPI.beginTransaction(ads1220::SPI_CFG);
  digitalWrite(cs, LOW);
  SPI.transfer(ads1220::CMD_RREG_ALL);
  for (int k = 0; k < 4; k++) r[k] = SPI.transfer(0x00);
  digitalWrite(cs, HIGH);
  SPI.endTransaction();
}

// Drive the chip-selects high for a transaction, or leave them undriven so a board going on or
// coming off isn't fed through its CS pins before its 3V3 pin connects.
void drive(bool on) {
  for (uint8_t cs : CS) {
    if (on) {
      pinMode(cs, OUTPUT);
      digitalWrite(cs, HIGH);
    } else {
      pinMode(cs, INPUT);
    }
  }
}

// Bitmask of the channels whose ADC reads back its pattern.
uint8_t probe() {
  drive(true);
  uint8_t mask = 0;
  for (uint8_t i = 0; i < NCH; i++) {
    uint8_t p[4], r[4];
    pattern(i, p);
    writeRegs(CS[i], p);
    readRegs(CS[i], r);
    if (memcmp(p, r, 4) == 0) mask |= (uint8_t)(1 << i);
  }
  drive(false);
  return mask;
}

void measureAll(uint8_t m) {
  const Mode &mode = MODES[m];
  for (uint8_t i = 0; i < NCH; i++) {
    Stat &s = stats[m][i];
    uint8_t rb[4];
    s = Stat{};
    s.vmin = INT32_MAX;
    s.vmax = INT32_MIN;
    s.last = INT32_MIN;
    s.ok = ads1220::configure(CS[i], mode.regs, rb);
  }
  for (uint8_t i = 0; i < NCH; i++)
    if (stats[m][i].ok) ads1220::command(CS[i], ads1220::CMD_START);
  delay(mode.settleMs);
  uint32_t t = micros();
  for (int k = 0; k < SAMPLES; k++) {
    while (micros() - t < SAMPLE_US) {
    }
    t += SAMPLE_US;
    for (uint8_t i = 0; i < NCH; i++) {
      Stat &s = stats[m][i];
      if (!s.ok) continue;
      int32_t v = ads1220::read(CS[i]);
      s.sum += v;
      s.sumsq += (double)v * v;
      if (v < s.vmin) s.vmin = v;
      if (v > s.vmax) s.vmax = v;
      if (v == s.last) s.rep++;
      s.last = v;
      s.n++;
    }
  }
}

// L1's DRDY falling edges while it converts at 1000 SPS, reading each result as ads1220_all does.
uint32_t drdyPulses() {
  uint8_t rb[4];
  ads1220::configure(CS[0], ads1220::CFG, rb);
  ads1220::command(CS[0], ads1220::CMD_START);
  delay(5);
  noInterrupts();
  uint32_t before = drdyCount;
  interrupts();
  uint32_t start = millis();
  while (millis() - start < DRDY_MS) {
    if (digitalRead(DRDY_PIN) == LOW) ads1220::read(CS[0]);
  }
  noInterrupts();
  uint32_t pulses = drdyCount - before;
  interrupts();
  return pulses;
}

void report(uint8_t m, uint8_t i) {
  const Stat &s = stats[m][i];
  double mean = s.n ? (double)s.sum / s.n : 0;
  double var = s.n ? s.sumsq / s.n - mean * mean : 0;
  char buf[112];
  // Integers only: the Zephyr libc used here may not format floats.
  snprintf(buf, sizeof buf, "M,%s,%s,%d,%lu,%ld,%ld,%ld,%ld,%lu", MODES[m].what, NAMES[i], s.ok ? 1 : 0,
           (unsigned long)s.n, (long)(mean >= 0 ? mean + 0.5 : mean - 0.5),
           (long)(var > 0 ? sqrt(var) + 0.5 : 0), (long)(s.n ? s.vmin : 0), (long)(s.n ? s.vmax : 0),
           (unsigned long)s.rep);
  Monitor.println(buf);
}

void runTest(uint8_t mask, bool forced) {
  char buf[48];
  snprintf(buf, sizeof buf, "P,%02X,%d", mask, forced ? 1 : 0);
  Monitor.println(buf);
  // Measure everything first and report afterwards: each Monitor call blocks for ~13 ms.
  drive(true);
  for (uint8_t i = 0; i < NCH; i++) ads1220::command(CS[i], ads1220::CMD_RESET);
  delay(2);
  for (uint8_t i = 0; i < NCH; i++) {
    uint8_t p[4];
    pattern(i, p);
    writeRegs(CS[i], p);
  }
  for (uint8_t i = 0; i < NCH; i++) readRegs(CS[i], readback[i]);
  for (uint8_t m = 0; m < NMODES; m++) measureAll(m);
  uint32_t pulses = drdyPulses();
  for (uint8_t i = 0; i < NCH; i++) ads1220::command(CS[i], ads1220::CMD_RESET);  // idle
  drive(false);

  for (uint8_t i = 0; i < NCH; i++) {
    snprintf(buf, sizeof buf, "B,%s,%02X%02X%02X%02X", NAMES[i], readback[i][0], readback[i][1],
             readback[i][2], readback[i][3]);
    Monitor.println(buf);
  }
  for (uint8_t m = 0; m < NMODES; m++)
    for (uint8_t i = 0; i < NCH; i++) report(m, i);
  snprintf(buf, sizeof buf, "D,%lu,%lu", (unsigned long)pulses, (unsigned long)DRDY_MS);
  Monitor.println(buf);
  Monitor.println("F");
}

void setup() {
  drive(false);
  pinMode(DRDY_PIN, INPUT_PULLUP);  // reads high (no pulses) if DRDY isn't connected
  attachInterrupt(digitalPinToInterrupt(DRDY_PIN), onDrdy, FALLING);
  Monitor.begin();
  SPI.begin();
  delay(50);
  Monitor.println("H,board_test," VERSION);
}

void loop() {
  uint32_t now = millis();
  if (now - lastKey >= KEY_POLL_MS) {
    lastKey = now;
    if (Monitor.available() && Monitor.read() == 't') {
      runTest(probe(), true);
      state = ON_BOARD;
      streak = 0;
      lastBeat = millis();
      return;
    }
  }
  if (now - lastProbe < PROBE_MS) return;
  lastProbe = now;
  uint8_t mask = probe();
  if (state == WAITING) {
    streak = mask ? streak + 1 : 0;
    if (streak >= FOUND_PROBES) {
      runTest(mask, false);
      state = ON_BOARD;
      streak = 0;
      lastBeat = millis();
      return;
    }
  } else {
    streak = mask ? 0 : streak + 1;
    if (streak >= GONE_PROBES) {
      Monitor.println("G");
      state = WAITING;
      streak = 0;
      lastBeat = millis();
      return;
    }
  }
  if (now - lastBeat >= HEARTBEAT_MS) {  // tells the host the sketch is alive and in which state
    lastBeat = now;
    Monitor.println(state == ON_BOARD ? "W,1," VERSION : "W,0," VERSION);
  }
}
