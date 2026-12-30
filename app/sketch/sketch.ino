// open-fp production firmware: 8 x ADS1220 -> 200 Hz frames -> Bridge "fp_frames" (§8).
//
// Sampling and sending run on different Zephyr threads, so a slow Bridge write never costs a
// conversion (the bench sketches lost ~30 % of them to blocking Monitor calls, VERIFIED.md):
//   DRDY ISR (L1, ~1 kHz)  -> semaphore
//   loop() (main thread, high priority): wait for DRDY, read all present boards, average the reads
//          into 5 ms frames on the MCU clock (as bench/ads1220_stream does), queue 10 frames
//   sender thread (low priority): pack each queued batch (protocol.py binary form) and
//          Bridge.notify("fp_frames", bin)
// A frame with no fresh read repeats the previous one. If the queue is full the batch is dropped
// and the Linux side sees the gap in `seq`.
//
// Linux can call: fp_status -> JSON string, fp_reconfigure -> re-check every board.
#include <Arduino_RouterBridge.h>
#include <SPI.h>
#include <zephyr/kernel.h>
#include <string.h>
#include "ads1220.h"

constexpr uint8_t N_CH = 8;
const uint8_t CS_PINS[N_CH] = {3, 4, 5, 6, 7, 8, 9, A2};  // L1..L4, R1..R4; never D10 (SPI2 NSS)
constexpr uint8_t DRDY_PIN = 2;                            // L1's DRDY only
constexpr uint32_t PERIOD_US = 5000;                       // 200 Hz frames
constexpr uint8_t FRAMES_PER_MSG = 10;                     // 20 msgs/s
constexpr uint8_t STALE_FRAMES = 10;                       // 50 ms with no read sets FLAG_DRDY_MISSED
constexpr int32_t SATURATED = 8388000;
constexpr uint16_t MAGIC = 0xF01A;
constexpr uint8_t VERSION = 1;
constexpr uint8_t FLAG_DRDY_MISSED = 0x01, FLAG_SATURATION = 0x02;
constexpr size_t HEADER_SIZE = 16;
constexpr size_t PAYLOAD_SIZE = HEADER_SIZE + FRAMES_PER_MSG * N_CH * 4;  // 336 B

// Thread priorities: lower number runs first. Bridge's own thread is 5 (bridge.h).
constexpr int SAMPLER_PRIO = 2;
constexpr int SENDER_PRIO = 7;
constexpr size_t SENDER_STACK = 4096;
constexpr size_t QUEUE_DEPTH = 8;  // 400 ms of batches

struct BatchMsg {
  uint32_t seq, tFirstUs;
  uint8_t n, flags;
  int32_t counts[FRAMES_PER_MSG][N_CH];
};

K_MSGQ_DEFINE(batchQ, sizeof(BatchMsg), QUEUE_DEPTH, 4);
K_SEM_DEFINE(drdySem, 0, 1);

volatile uint32_t drdyCount = 0, drdyMissed = 0;  // ISR counters
atomic_t reconfigureReq = ATOMIC_INIT(0);
volatile uint32_t batchesSent = 0, batchesDropped = 0, timeouts = 0;
volatile uint8_t cfgMask = 0;  // bit i = board i read back the right config

bool present[N_CH];
int64_t sum[N_CH];
int32_t held[N_CH];
uint16_t reads = 0;
uint8_t staleFrames = 0;
uint32_t frameStart = 0, seq = 0;
BatchMsg cur;

void onDrdy() {
  drdyCount++;
  if (k_sem_count_get(&drdySem) > 0) drdyMissed++;  // the previous conversion was never read
  k_sem_give(&drdySem);
}

void resetStream() {
  memset(sum, 0, sizeof sum);
  memset(held, 0, sizeof held);
  reads = 0;
  staleFrames = 0;
  cur.n = 0;
  cur.flags = 0;
  frameStart = micros();
}

void configureAll() {
  uint8_t mask = 0;
  for (uint8_t i = 0; i < N_CH; i++) {
    uint8_t rb[4];
    present[i] = ads1220::configure(CS_PINS[i], ads1220::CFG, rb);
    if (present[i]) mask |= 1 << i;
  }
  cfgMask = mask;
  // L1 last, so its DRDY paces reads of boards that are already converting (§8.2).
  for (int i = N_CH - 1; i >= 0; --i)
    if (present[i]) ads1220::command(CS_PINS[i], ads1220::CMD_START);
  k_sem_reset(&drdySem);
  resetStream();
}

void queueBatch() {
  cur.seq = seq++;
  if (k_msgq_put(&batchQ, &cur, K_NO_WAIT) != 0) batchesDropped++;
  cur.n = 0;
  cur.flags = 0;
}

void closeFrame() {
  if (reads == 0) {
    if (staleFrames < 255) staleFrames++;
  } else {
    staleFrames = 0;
  }
  for (uint8_t i = 0; i < N_CH; i++) {
    if (reads > 0) {
      int64_t s = sum[i];
      held[i] = present[i] ? (int32_t)((s >= 0 ? s + reads / 2 : s - reads / 2) / reads) : 0;
    }
    if (held[i] >= SATURATED || held[i] <= -SATURATED) cur.flags |= FLAG_SATURATION;
    cur.counts[cur.n][i] = held[i];
    sum[i] = 0;
  }
  if (staleFrames >= STALE_FRAMES) cur.flags |= FLAG_DRDY_MISSED;
  if (cur.n == 0) cur.tFirstUs = frameStart;
  cur.n++;
  reads = 0;
  frameStart += PERIOD_US;
  if (cur.n == FRAMES_PER_MSG) queueBatch();
}

static void put16(uint8_t *p, uint16_t v) { memcpy(p, &v, 2); }  // STM32 is little-endian
static void put32(uint8_t *p, uint32_t v) { memcpy(p, &v, 4); }

void senderMain(void *, void *, void *) {
  static BatchMsg b;
  MsgPack::bin_t<uint8_t> buf;
  buf.reserve(PAYLOAD_SIZE);
  while (true) {
    k_msgq_get(&batchQ, &b, K_FOREVER);
    buf.resize(HEADER_SIZE + b.n * N_CH * 4);
    uint8_t *p = buf.data();
    put16(p, MAGIC);
    p[2] = VERSION;
    p[3] = b.n;
    put32(p + 4, b.seq);
    put32(p + 8, b.tFirstUs);
    put16(p + 12, (uint16_t)PERIOD_US);
    p[14] = b.flags;
    p[15] = 0;
    memcpy(p + HEADER_SIZE, b.counts, b.n * N_CH * 4);
    Bridge.notify("fp_frames", buf);  // MessagePack bin (MsgPack Packer::pack(bin_t))
    batchesSent++;
  }
}

K_THREAD_STACK_DEFINE(senderStack, SENDER_STACK);
struct k_thread senderThread;

MsgPack::str_t fpStatus() {
  String s = "{\"cfg\":[";
  for (uint8_t i = 0; i < N_CH; i++) {
    s += ((cfgMask >> i) & 1) ? "1" : "0";
    if (i < N_CH - 1) s += ",";
  }
  s += "],\"seq\":" + String(seq) + ",\"sent\":" + String(batchesSent) +
       ",\"dropped\":" + String(batchesDropped) + ",\"drdy\":" + String(drdyCount) +
       ",\"missed\":" + String(drdyMissed) + ",\"timeouts\":" + String(timeouts) +
       ",\"uptime_ms\":" + String(millis()) + "}";
  return s;
}

bool fpReconfigure() {
  atomic_set(&reconfigureReq, 1);  // done on the sampling thread, which owns SPI
  return true;
}

void setup() {
  for (uint8_t cs : CS_PINS) {
    pinMode(cs, OUTPUT);
    digitalWrite(cs, HIGH);  // deselect everything before SPI starts (§7.3)
  }
  pinMode(DRDY_PIN, INPUT_PULLUP);
  SPI.begin();
  delay(50);
  k_thread_priority_set(k_current_get(), SAMPLER_PRIO);
  Bridge.begin();
  Bridge.provide("fp_status", fpStatus);
  Bridge.provide("fp_reconfigure", fpReconfigure);
  k_tid_t tid = k_thread_create(&senderThread, senderStack, K_THREAD_STACK_SIZEOF(senderStack),
                                senderMain, NULL, NULL, NULL, SENDER_PRIO, 0, K_NO_WAIT);
  k_thread_name_set(tid, "fp_sender");
  configureAll();
  attachInterrupt(digitalPinToInterrupt(DRDY_PIN), onDrdy, FALLING);
}

void loop() {
  if (atomic_cas(&reconfigureReq, 1, 0)) configureAll();
  // Block until L1's conversion is ready: this is what lets the Bridge and sender threads run.
  // With no L1 (or no DRDY) it ticks every 2 ms anyway, so the other boards still stream.
  if (k_sem_take(&drdySem, K_MSEC(2)) != 0) timeouts++;
  for (uint8_t i = 0; i < N_CH; i++)
    if (present[i]) sum[i] += ads1220::read(CS_PINS[i]);
  reads++;
  while ((uint32_t)(micros() - frameStart) >= PERIOD_US) closeFrame();
}
