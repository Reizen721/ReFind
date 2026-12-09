/*
 * QTSTEAM Ver 1.0 / ATmega328P, UART / Bluetooth: 9600 baud.
 * Wheel signals ONLY: left OUT1 / D5, right OUT3 / D19.
 * 1 forward, 2 backward, 3 left, 4 right, 0 stop (single ASCII chars).
 * Numeric 1/2: 65 drive cycles; 3/4: 33 (half, rounded up); then 3 neutral cycles.
 * Lowercase f/b: 30 drive cycles; l/r: 16; then 9 neutral cycles, no auto-repeat.
 * Completed short steps emit STEP <command> <sequence> <total_us> <drive_us> before DONE.
 * Forward 1/f require fresh sonar >=150 mm, checked before every drive cycle.
 * G = one continuous forward cruise (>150 mm); K renews its 3000ms lease.
 * Cruise never inserts periodic neutral cycles; 0 and the 20000ms limit stop it.
 * ? = READY + STATUS JSON; Y/W/F = standby/working/found LEDs;
 * T = short speaker test; M = mute. F also plays a short found beep.
 * FW8 view_ready is a nonblocking wheel-still window, not a camera trigger.
 * Sonar T=D3 E=D4; red OUT4=D9, yellow OUT5=D10, blue OUT6=D8;
 * SPEAKER=D7. Sonar reports measurements only; it never starts motors.
 */

#include <avr/interrupt.h>
#include <util/atomic.h>

constexpr uint8_t LEFT_PIN = 5;
constexpr uint8_t RIGHT_PIN = 19;
// Direction calibration for the currently connected wheels. Edit only these
// four values to reverse one wheel; numeric and lowercase commands share them.
// Confirmed 2026-11-28: the previous 1700/1300 "forward" drove the car backward.
constexpr uint16_t LEFT_FORWARD_US = 1300;
constexpr uint16_t LEFT_BACKWARD_US = 1700;
constexpr uint16_t RIGHT_FORWARD_US = 1700;
constexpr uint16_t RIGHT_BACKWARD_US = 1300;
constexpr uint8_t TRIGGER_PIN = 3;
constexpr uint8_t ECHO_PIN = 4;  // PD4 / PCINT20
constexpr uint8_t RED_PIN = 9;
constexpr uint8_t YELLOW_PIN = 10;
constexpr uint8_t BLUE_PIN = 8;
constexpr uint8_t SPEAKER_PIN = 7;
constexpr uint8_t MOVE_CYCLES = 65;
constexpr uint8_t TURN_CYCLES = (MOVE_CYCLES + 1) / 2;
constexpr uint8_t STOP_CYCLES = 3;
constexpr uint8_t SLOW_MOVE_CYCLES = 30;
// Single edit point for short-turn duration; user requested 16 cycles.
// Physical yaw still needs measurement; this controls drive time only.
constexpr uint8_t SLOW_TURN_CYCLES = 16;
constexpr uint8_t SLOW_STOP_CYCLES = 9;
constexpr uint16_t FORWARD_MIN_MM = 150;
constexpr uint16_t FORWARD_MAX_AGE_MS = 350;
constexpr uint32_t SONAR_INTERVAL_US = 100000UL;
constexpr uint32_t SONAR_TIMEOUT_US = 25000UL;
constexpr uint16_t BEEP_MS = 140;
constexpr uint16_t SETTLE_MS = 1000;
constexpr uint16_t CRUISE_LEASE_MS = 3000;
constexpr uint16_t CRUISE_LIMIT_MS = 20000;

enum : uint8_t { STANDBY, WORKING, FOUND };
enum : uint8_t { WAITING, RANGE_OK, NO_ECHO, OUT_OF_RANGE };
enum : uint8_t { ECHO_IDLE, ECHO_RISE, ECHO_FALL, ECHO_CAPTURED };
enum : uint8_t { REPLY_ACK, REPLY_DONE, REPLY_NO_RANGE, REPLY_TOO_CLOSE, REPLY_BUSY, REPLY_STEP,
                REPLY_CRUISE, REPLY_CRUISE_INACTIVE };
enum : uint8_t { CRUISE_IDLE, CRUISE_RUNNING, CRUISE_NEAR, CRUISE_NO_RANGE,
                CRUISE_LEASE_EXPIRED, CRUISE_TIME_LIMIT, CRUISE_STOPPED };

uint16_t leftPulse = 1500;
uint16_t rightPulse = 1500;
uint8_t movementCycles = 0;
uint8_t stoppingCycles = 0;
uint8_t neutralCycles = STOP_CYCLES;
char currentCommand = '0';
uint8_t lightMode = STANDBY;
uint8_t requestedLightMode = STANDBY;
bool speakerActive = false;
bool beepPending = false;
uint32_t beepStartedMs = 0;
uint32_t motionEpoch = 0;
uint32_t settleStartedMs = 0;
bool settlePending = true;
uint8_t rangeState = WAITING;
int16_t distanceMm = -1;
uint32_t sonarSequence = 0;
uint32_t proximityEvent = 0;
int16_t eventDistanceMm = -1;
uint32_t sampleAtMs = 0;
uint32_t lastTriggerUs = 0;
uint32_t triggerAtUs = 0;
volatile uint8_t echoPhase = ECHO_IDLE;
volatile uint32_t echoTimeUs = 0;
bool stepTimingActive = false;
bool stepTimingStarted = false;
uint8_t stepDriveCycles = 0;
uint8_t stepExpectedDriveCycles = 0;
uint32_t stepStartedUs = 0;
uint32_t stepDriveUs = 0;
uint32_t stepSequence = 0;
uint8_t cruiseState = CRUISE_IDLE;
uint32_t cruiseId = 0;
uint32_t cruiseStartedMs = 0;
uint32_t cruiseRenewedMs = 0;
bool cruisePendingEvent = false;

// A status report is built once in fixed RAM, then drained without waiting for UART.
// Keep complete lines together: a pending ACK can wait for the in-flight report,
// but it is sent before a new report. Repeated '?' requests are coalesced.
class StatusBuffer : public Print
{
public:
  char bytes[608];
  uint16_t length = 0;
  bool overflow = false;
  size_t write(uint8_t value) override
  {
    if (length == sizeof(bytes)) { overflow = true; return 0; }
    bytes[length++] = static_cast<char>(value);
    return 1;
  }
};

StatusBuffer statusOutput;
uint16_t statusOffset = 0;
bool statusPending = false;
constexpr uint8_t CONTROL_QUEUE_SIZE = 16;
struct ControlReply {
  char command;
  uint8_t kind;
  uint32_t sequence;
  uint32_t totalUs;
  uint32_t driveUs;
};
ControlReply controlQueue[CONTROL_QUEUE_SIZE];
uint8_t controlHead = 0;
uint8_t controlCount = 0;

class ReplyBuffer : public Print
{
public:
  char bytes[48];
  uint8_t length = 0;
  uint8_t offset = 0;
  bool overflow = false;
  size_t write(uint8_t value) override
  {
    if (length == sizeof(bytes)) { overflow = true; return 0; }
    bytes[length++] = static_cast<char>(value);
    return 1;
  }
};
ReplyBuffer replyOutput;

void queueReply(char command, uint8_t kind)
{
  // An abusive input flood cannot block command processing or hide a new stop.
  // Only the oldest queued reply is dropped if its fixed-size queue is full.
  if (controlCount == CONTROL_QUEUE_SIZE)
  {
    controlHead = (controlHead + 1) % CONTROL_QUEUE_SIZE;
    --controlCount;
  }
  controlQueue[(controlHead + controlCount) % CONTROL_QUEUE_SIZE] = {command, kind, 0, 0, 0};
  ++controlCount;
}

void queueControl(char command, bool done = false)
{
  queueReply(command, done ? REPLY_DONE : REPLY_ACK);
}

void queueStep(char command, uint32_t sequence, uint32_t totalUs, uint32_t driveUs)
{
  queueReply(command, REPLY_STEP);
  // Snapshot the completed step now, never when UART capacity later becomes available.
  ControlReply &reply = controlQueue[(controlHead + controlCount - 1) % CONTROL_QUEUE_SIZE];
  reply.sequence = sequence;
  reply.totalUs = totalUs;
  reply.driveUs = driveUs;
}

void printCruiseState(Print &output, uint8_t state)
{
  switch (state)
  {
    case CRUISE_RUNNING: output.print(F("RUNNING")); break;
    case CRUISE_NEAR: output.print(F("NEAR")); break;
    case CRUISE_NO_RANGE: output.print(F("NO_RANGE")); break;
    case CRUISE_LEASE_EXPIRED: output.print(F("LEASE_EXPIRED")); break;
    case CRUISE_TIME_LIMIT: output.print(F("TIME_LIMIT")); break;
    case CRUISE_STOPPED: output.print(F("STOPPED")); break;
    default: output.print(F("IDLE")); break;
  }
}

void queueCruise()
{
  queueReply(static_cast<char>(cruiseState), REPLY_CRUISE);
  ControlReply &reply = controlQueue[(controlHead + controlCount - 1) % CONTROL_QUEUE_SIZE];
  reply.sequence = cruiseId;
}

// Survey packets use only high-bit bytes so fragments cannot become legacy motor commands.
// FE, type/nonce(3)/duration-ms(2) as six-bit chunks, FF. F/L/R/C = 1/2/3/4.
enum : uint8_t { TIMED_SAMPLE = 20, TIMED_END };
enum : uint8_t { TM_OK, TM_NEAR, TM_RANGE, TM_STOP, TM_BUSY };
uint8_t packet[6], packetLength = 0;
bool receivingPacket = false, timedActive = false, timedArmed = false, timedFinishing = false;
uint8_t timedKind = 0, timedReason = TM_OK, nextSonarSlot = 0;
uint32_t timedId = 0, timedStart = 0, timedDriveMs = 0, lastTimedId = 0;
uint16_t timedDuration = 0;
int16_t timedEndRange = -1;

void timedReply(uint8_t kind, uint8_t reason, uint32_t id, uint16_t elapsed, int16_t mm) {
  queueReply(reason, kind);
  ControlReply &reply = controlQueue[(controlHead + controlCount - 1) % CONTROL_QUEUE_SIZE];
  reply.sequence = id;
  reply.totalUs = elapsed;
  reply.driveUs = mm < 0 ? 0 : mm;
}

void buildControlReply()
{
  const ControlReply reply = controlQueue[controlHead];
  controlHead = (controlHead + 1) % CONTROL_QUEUE_SIZE;
  --controlCount;
  replyOutput.offset = replyOutput.length = 0;
  replyOutput.overflow = false;
  if (reply.kind == TIMED_SAMPLE || reply.kind == TIMED_END) {
    replyOutput.print(reply.kind == TIMED_SAMPLE ? F("S ") : F("D "));
    replyOutput.print(static_cast<unsigned long>(reply.sequence));
    replyOutput.print(' ');
    if (reply.kind == TIMED_END) {
      replyOutput.print(static_cast<unsigned>(reply.command));
      replyOutput.print(' ');
    }
    replyOutput.print(static_cast<unsigned long>(reply.totalUs));
    replyOutput.print(' ');
    replyOutput.println(static_cast<unsigned long>(reply.driveUs));
  }
  else if (reply.kind == REPLY_CRUISE)
  {
    replyOutput.print(F("CRUISE "));
    replyOutput.print(static_cast<unsigned long>(reply.sequence));
    replyOutput.print(' ');
    printCruiseState(replyOutput, static_cast<uint8_t>(reply.command));
    replyOutput.println();
  }
  else if (reply.kind == REPLY_CRUISE_INACTIVE)
    replyOutput.println(F("ERR K CRUISE_INACTIVE"));
  else if (reply.kind == REPLY_STEP)
  {
    replyOutput.print(F("STEP "));
    replyOutput.print(reply.command);
    replyOutput.print(' ');
    replyOutput.print(static_cast<unsigned long>(reply.sequence));
    replyOutput.print(' ');
    replyOutput.print(static_cast<unsigned long>(reply.totalUs));
    replyOutput.print(' ');
    replyOutput.println(static_cast<unsigned long>(reply.driveUs));
  }
  else if (reply.kind == REPLY_NO_RANGE || reply.kind == REPLY_TOO_CLOSE)
  {
    replyOutput.print(F("ERR "));
    replyOutput.print(reply.command);
    replyOutput.println(reply.kind == REPLY_NO_RANGE ? F(" SONAR_UNAVAILABLE") : F(" TOO_CLOSE"));
  }
  else
  {
    replyOutput.print(reply.kind == REPLY_DONE ? F("DONE ") : reply.kind == REPLY_BUSY ? F("ERR ") : F("ACK "));
    replyOutput.print(reply.command);
    if (reply.kind == REPLY_BUSY) replyOutput.print(F(" BUSY"));
    replyOutput.println();
  }
  if (replyOutput.overflow) replyOutput.length = 0;
}

// Keep the proven wheel waveform and ordering unchanged.
void pulseCycle(uint16_t leftUs, uint16_t rightUs)
{
  digitalWrite(LEFT_PIN, HIGH);
  delayMicroseconds(leftUs);
  digitalWrite(LEFT_PIN, LOW);

  digitalWrite(RIGHT_PIN, HIGH);
  delayMicroseconds(rightUs);
  digitalWrite(RIGHT_PIN, LOW);

  delay(20);
}

// One direction table for both long numeric moves and bounded lowercase steps.
// Direction mapping is unchanged from FW6; FW7 halves turn drive cycles only.
void setMotionPulses(char command)
{
  switch (command)
  {
    case '1': case 'f':
      leftPulse = LEFT_FORWARD_US; rightPulse = RIGHT_FORWARD_US; break;
    case '2': case 'b':
      leftPulse = LEFT_BACKWARD_US; rightPulse = RIGHT_BACKWARD_US; break;
    case '3': case 'l':
      leftPulse = LEFT_FORWARD_US; rightPulse = RIGHT_BACKWARD_US; break;
    case '4': case 'r':
      leftPulse = LEFT_BACKWARD_US; rightPulse = RIGHT_FORWARD_US; break;
  }
}

bool wheelsBusy()
{
  return timedArmed || timedActive || timedFinishing || cruiseState == CRUISE_RUNNING || movementCycles || stoppingCycles;
}

void applyLightMode(uint8_t requested)
{
  digitalWrite(RED_PIN, requested == FOUND ? HIGH : LOW);
  digitalWrite(YELLOW_PIN, requested == STANDBY ? HIGH : LOW);
  digitalWrite(BLUE_PIN, requested == WORKING ? HIGH : LOW);
  lightMode = requested;
}

void setLightMode(uint8_t requested)
{
  requestedLightMode = requested;
  applyLightMode(wheelsBusy() ? WORKING : requested);
}

void silenceSpeaker();
void beep();

void beginMotion(bool advanceEpoch)
{
  // Every new drive/stop execution invalidates an earlier stationary window.
  // A rejected command gets no epoch, but its neutral stop still resets settling.
  if (advanceEpoch) ++motionEpoch;
  settlePending = true;
  silenceSpeaker();
  requestedLightMode = STANDBY;
  applyLightMode(WORKING);
}

uint16_t settleRemainingMs()
{
  if (wheelsBusy()) return SETTLE_MS;
  if (!settlePending) return 0;
  const uint32_t elapsed = static_cast<uint32_t>(millis() - settleStartedMs);
  if (elapsed >= SETTLE_MS)
  {
    settlePending = false;
    return 0;
  }
  return SETTLE_MS - static_cast<uint16_t>(elapsed);
}

void finishMotion()
{
  settleStartedMs = millis();
  settlePending = true;
  applyLightMode(requestedLightMode);
  if (beepPending)
  {
    beepPending = false;
    beep();
  }
}

uint8_t forwardError()
{
  if (rangeState != RANGE_OK || !sonarSequence ||
      static_cast<uint32_t>(millis() - sampleAtMs) > FORWARD_MAX_AGE_MS)
    return REPLY_NO_RANGE;
  return distanceMm < static_cast<int16_t>(FORWARD_MIN_MM) ? REPLY_TOO_CLOSE : REPLY_ACK;
}

void rejectForward(char command, uint8_t reason)
{
  // Also cancel an earlier drive command: rejection never leaves old motion active.
  movementCycles = 0;
  stepTimingActive = false;
  neutralCycles = stoppingCycles = command == 'f' ? SLOW_STOP_CYCLES : STOP_CYCLES;
  currentCommand = command;
  beginMotion(false);
  queueReply(command, reason);
}

void silenceSpeaker()
{
  noTone(SPEAKER_PIN);
  digitalWrite(SPEAKER_PIN, LOW);
  speakerActive = false;
  beepPending = false;
}

void beep()
{
  if (wheelsBusy())
  {
    beepPending = true;
    return;
  }
  tone(SPEAKER_PIN, 1280, BEEP_MS);
  beepStartedMs = millis();
  speakerActive = true;
}

void stopCruise(uint8_t reason)
{
  if (!cruisePendingEvent) return;
  cruiseState = reason;
  movementCycles = 0;
  stepTimingActive = false;
  currentCommand = 'G';
  neutralCycles = stoppingCycles = STOP_CYCLES;
  beginMotion(false);
  if (reason == CRUISE_NEAR)
  {
    requestedLightMode = FOUND;
    beepPending = true;
  }
}

void checkCruise()
{
  if (cruiseState != CRUISE_RUNNING) return;
  const uint8_t range = forwardError();
  if (range == REPLY_NO_RANGE) stopCruise(CRUISE_NO_RANGE);
  else if (distanceMm <= static_cast<int16_t>(FORWARD_MIN_MM)) stopCruise(CRUISE_NEAR);
  else if (static_cast<uint32_t>(millis() - cruiseStartedMs) >= CRUISE_LIMIT_MS)
    stopCruise(CRUISE_TIME_LIMIT);
  else if (static_cast<uint32_t>(millis() - cruiseRenewedMs) >= CRUISE_LEASE_MS)
    stopCruise(CRUISE_LEASE_EXPIRED);
}

// D4 pin-change capture works during the existing motor delays. No pulseIn().
ISR(PCINT2_vect)
{
  const bool high = (PIND & _BV(PD4)) != 0;
  if (echoPhase == ECHO_RISE && high)
  {
    echoTimeUs = micros();
    echoPhase = ECHO_FALL;
  }
  else if (echoPhase == ECHO_FALL && !high)
  {
    echoTimeUs = micros() - echoTimeUs;
    echoPhase = ECHO_CAPTURED;
  }
}

void completeRange(uint8_t state, int16_t mm)
{
  rangeState = state;
  distanceMm = mm;
  ++sonarSequence;
  sampleAtMs = millis();
  if (state == RANGE_OK)
  {
    // A monotonic event counter, not an automatic movement instruction.
    if (eventDistanceMm < 0 || mm - eventDistanceMm >= 120 || eventDistanceMm - mm >= 120)
    {
      ++proximityEvent;
      eventDistanceMm = mm;
    }
  }
}

void tickPeripherals()
{
  if (speakerActive && static_cast<uint32_t>(millis() - beepStartedMs) >= BEEP_MS)
    silenceSpeaker();

  bool captured = false;
  bool timedOut = false;
  uint32_t widthUs = 0;
  ATOMIC_BLOCK(ATOMIC_RESTORESTATE)
  {
    if (echoPhase == ECHO_CAPTURED)
    {
      widthUs = echoTimeUs;
      captured = true;
    }
    else if (echoPhase != ECHO_IDLE && static_cast<uint32_t>(micros() - triggerAtUs) >= SONAR_TIMEOUT_US)
    {
      timedOut = true;
    }
    if (captured || timedOut) echoPhase = ECHO_IDLE;
  }
  if (captured)
  {
    // HC-SR04-style echo: 58 us/cm, useful range 2..400 cm.
    const bool valid = widthUs >= 116UL && widthUs <= 23200UL;
    completeRange(valid ? RANGE_OK : OUT_OF_RANGE,
                  valid ? static_cast<int16_t>((widthUs * 10UL + 29UL) / 58UL) : -1);
  }
  else if (timedOut)
  {
    completeRange(NO_ECHO, -1);
  }

  const uint32_t now = micros();
  if (echoPhase != ECHO_IDLE) return;
  if (timedKind == 4 && (timedActive || timedFinishing) && nextSonarSlot <= 10) {
    if (static_cast<uint32_t>(millis() - timedStart) < nextSonarSlot * 200UL) return;
    ++nextSonarSlot;
  } else if (static_cast<uint32_t>(now - lastTriggerUs) < SONAR_INTERVAL_US) return;
  lastTriggerUs = now;
  if (digitalRead(ECHO_PIN) == HIGH)
  {
    // A stuck-high or unconnected echo is not a valid distance.
    completeRange(NO_ECHO, -1);
    return;
  }
  ATOMIC_BLOCK(ATOMIC_RESTORESTATE)
  {
    triggerAtUs = now;
    echoPhase = ECHO_RISE;
  }
  digitalWrite(TRIGGER_PIN, HIGH);
  delayMicroseconds(10);
  digitalWrite(TRIGGER_PIN, LOW);
}

void buildStatus()
{
  // Preserve the handshake consumed by the existing numeric BLE controller.
  statusOutput.print(F("READY OUT13_DIGITS_1 "));
  statusOutput.print(wheelsBusy() ? F("BUSY") : F("IDLE"));
  statusOutput.print(F(" CMD="));
  statusOutput.print(currentCommand);
  statusOutput.println(F(" LEFT=D5 RIGHT=D19 BAUD=9600"));
  statusOutput.print(F("STATUS {\"firmware\":\"OUT13_PERIPHERALS_11\",\"protocol_version\":3,\"slow_step\":true,\"step_timing\":true,\"forward_min_mm\":150,\"turn_scale\":0.533333,\"continuous_forward\":true,\"cruise_id\":"));
  statusOutput.print(static_cast<unsigned long>(cruiseId));
  statusOutput.print(F(",\"cruise_state\":\""));
  printCruiseState(statusOutput, cruiseState);
  statusOutput.print(F("\",\"motion_epoch\":"));
  statusOutput.print(static_cast<unsigned long>(motionEpoch));
  const uint16_t remaining = settleRemainingMs();
  statusOutput.print(F(",\"view_ready\":"));
  statusOutput.print(!wheelsBusy() && !remaining && !speakerActive ? F("true") : F("false"));
  statusOutput.print(F(",\"settle_ms\":1000,\"settle_remaining_ms\":"));
  statusOutput.print(remaining);
  statusOutput.print(F(",\"mode\":\""));
  statusOutput.print(lightMode == FOUND ? F("FOUND") : lightMode == WORKING ? F("WORKING") : F("STANDBY"));
  statusOutput.print(F("\",\"command\":\""));
  statusOutput.print(currentCommand);
  statusOutput.print(F("\",\"moving\":"));
  statusOutput.print(wheelsBusy() ? F("true") : F("false"));
  statusOutput.print(F(",\"ultrasonic_state\":\""));
  switch (rangeState)
  {
    case RANGE_OK: statusOutput.print(F("OK")); break;
    case NO_ECHO: statusOutput.print(F("NO_ECHO")); break;
    case OUT_OF_RANGE: statusOutput.print(F("OUT_OF_RANGE")); break;
    default: statusOutput.print(F("WAITING")); break;
  }
  statusOutput.print(F("\",\"distance_mm\":"));
  if (rangeState == RANGE_OK) statusOutput.print(distanceMm);
  else statusOutput.print(F("null"));
  statusOutput.print(F(",\"distance_cm\":"));
  if (rangeState == RANGE_OK)
  {
    statusOutput.print(distanceMm / 10);
    statusOutput.print('.');
    statusOutput.print(distanceMm % 10);
  }
  else statusOutput.print(F("null"));
  statusOutput.print(F(",\"sonar_sequence\":"));
  statusOutput.print(static_cast<unsigned long>(sonarSequence));
  statusOutput.print(F(",\"proximity_event\":"));
  statusOutput.print(static_cast<unsigned long>(proximityEvent));
  statusOutput.print(F(",\"sample_age_ms\":"));
  if (sonarSequence) statusOutput.print(static_cast<unsigned long>(millis() - sampleAtMs));
  else statusOutput.print(F("null"));
  statusOutput.print(F(",\"speaker\":"));
  statusOutput.print(speakerActive ? F("true") : F("false"));
  statusOutput.println(F(",\"timed\":1}"));
}

void reportStatus()
{
  statusPending = true;
}

void serviceSerial()
{
  // At most 32 bytes per call, and never more than the UART's free capacity.
  uint8_t budget = 32;
  while (budget)
  {
    const int available = Serial.availableForWrite();
    if (available <= 0) return;
    if (!statusOutput.length && !replyOutput.length && controlCount) buildControlReply();
    if (replyOutput.length)
    {
      uint8_t count = replyOutput.length - replyOutput.offset;
      if (count > budget) count = budget;
      if (count > available) count = available;
      Serial.write(reinterpret_cast<const uint8_t *>(replyOutput.bytes + replyOutput.offset), count);
      replyOutput.offset += count;
      budget -= count;
      if (replyOutput.offset == replyOutput.length) replyOutput.offset = replyOutput.length = 0;
      continue;
    }
    if (!statusOutput.length)
    {
      if (!statusPending) return;
      statusPending = false;
      statusOutput.overflow = false;
      statusOffset = 0;
      buildStatus();
      // Never transmit a truncated JSON line if future additions exceed RAM.
      if (statusOutput.overflow) { statusOutput.length = 0; return; }
    }
    uint16_t count = statusOutput.length - statusOffset;
    if (count > budget) count = budget;
    if (count > static_cast<uint16_t>(available)) count = static_cast<uint16_t>(available);
    Serial.write(reinterpret_cast<const uint8_t *>(statusOutput.bytes + statusOffset), count);
    statusOffset += count;
    budget -= count;
    if (statusOffset == statusOutput.length)
    {
      statusOutput.length = 0;
      statusOffset = 0;
    }
  }
}

void finishTimed(uint8_t reason) {
  timedDriveMs = timedActive ? static_cast<uint32_t>(millis() - timedStart) : 0;
  timedEndRange = rangeState == RANGE_OK ? distanceMm : -1;
  timedArmed = timedActive = false;
  timedFinishing = true;
  timedReason = reason;
  neutralCycles = stoppingCycles = STOP_CYCLES;
  beginMotion(false);
}

void timedPacketByte(uint8_t byte) {
  if (byte == 0xFE) { receivingPacket = true; packetLength = 0; return; }
  if (!receivingPacket) return;
  if (byte >= 0x80 && byte <= 0xBF && packetLength < sizeof(packet)) {
    packet[packetLength++] = byte & 63;
    return;
  }
  receivingPacket = false;
  if (byte != 0xFF || packetLength != sizeof(packet)) return;
  const uint8_t kind = packet[0];
  const uint32_t id = (static_cast<uint32_t>(packet[1]) << 12) | (packet[2] << 6) | packet[3];
  const uint16_t duration = (packet[4] << 6) | packet[5];
  if (!id || kind < 1 || kind > 4 || duration < 50 || duration > 2000 || (kind == 4 && duration != 2000)) return;
  if (wheelsBusy() || cruisePendingEvent || id == lastTimedId) {
    timedReply(TIMED_END, TM_BUSY, id, 0, -1); return;
  }
  lastTimedId = timedId = id; timedKind = kind; timedDuration = duration; timedDriveMs = 0;
  if (kind == 1 || kind == 4) {
    const uint8_t err = forwardError();
    if (err != REPLY_ACK || distanceMm <= FORWARD_MIN_MM) {
      timedReply(TIMED_END, err == REPLY_NO_RANGE ? TM_RANGE : TM_NEAR, id, 0, distanceMm); return;
    }
  }
  currentCommand = kind == 2 ? 'l' : kind == 3 ? 'r' : 'f';
  setMotionPulses(currentCommand);
  stepTimingActive = false;
  beginMotion(true);
  timedStart = millis();
  // Start C on a *new* zero-time echo, then trigger at absolute 200 ms slots.
  timedArmed = kind == 4;
  timedActive = !timedArmed;
}

void receiveCommands()
{
  for (uint8_t count = 0; count < 16 && Serial.available(); ++count)
  {
    const uint8_t byte = static_cast<uint8_t>(Serial.read());
    if (byte & 0x80) { timedPacketByte(byte); continue; }
    receivingPacket = false;
    const char command = static_cast<char>(byte);
    if (timedActive || timedArmed || timedFinishing) {
      if (command == '0' && !timedFinishing) finishTimed(TM_STOP);
      else if ((command >= '1' && command <= '4') || command == 'f' || command == 'l' ||
               command == 'r' || command == 'b' || command == 'G') {
        queueReply(command, REPLY_BUSY); continue;
      }
    }
    if (command == '?')
    {
      reportStatus();
      continue;
    }
    if (command == 'G')
    {
      if (wheelsBusy() || cruisePendingEvent)
      {
        queueReply(command, REPLY_BUSY);
        continue;
      }
      const uint8_t reason = forwardError();
      if (reason != REPLY_ACK || distanceMm <= static_cast<int16_t>(FORWARD_MIN_MM))
      {
        queueReply(command, reason == REPLY_NO_RANGE ? REPLY_NO_RANGE : REPLY_TOO_CLOSE);
        continue;
      }
      ++cruiseId;
      cruiseState = CRUISE_RUNNING;
      cruisePendingEvent = true;
      cruiseStartedMs = cruiseRenewedMs = millis();
      currentCommand = command;
      stepTimingActive = false;
      movementCycles = stoppingCycles = 0;
      beginMotion(true);
      queueControl(command);
      continue;
    }
    if (command == 'K')
    {
      // An already expired lease cannot be revived by a late keepalive.
      checkCruise();
      if (cruiseState == CRUISE_RUNNING)
      {
        cruiseRenewedMs = millis();
        queueControl(command);
      }
      else queueReply(command, REPLY_CRUISE_INACTIVE);
      continue;
    }
    if (cruisePendingEvent && ((command >= '1' && command <= '4') ||
        command == 'f' || command == 'b' || command == 'l' || command == 'r'))
    {
      queueReply(command, REPLY_BUSY);
      continue;
    }
    if (command >= '0' && command <= '4')
    {
      if (command == '0' && cruisePendingEvent) stopCruise(CRUISE_STOPPED);
      if (command == '1')
      {
        const uint8_t reason = forwardError();
        if (reason != REPLY_ACK) { rejectForward(command, reason); continue; }
      }
      stepTimingActive = false;
      currentCommand = command;
      if (command == '0')
      {
        movementCycles = 0;
        neutralCycles = STOP_CYCLES;
        stoppingCycles = STOP_CYCLES;
        beginMotion(true);
      }
      else
      {
        setMotionPulses(command);
        movementCycles = command == '3' || command == '4' ? TURN_CYCLES : MOVE_CYCLES;
        neutralCycles = STOP_CYCLES;
        stoppingCycles = 0;
        beginMotion(true);
      }
    }
    else if (command == 'f' || command == 'b' || command == 'l' || command == 'r')
    {
      if ((currentCommand == 'f' || currentCommand == 'b' || currentCommand == 'l' || currentCommand == 'r') &&
          (movementCycles || stoppingCycles))
      {
        // A repeated short step must not renew the drive lease into continuous motion.
        queueReply(command, REPLY_BUSY);
        continue;
      }
      if (command == 'f')
      {
        const uint8_t reason = forwardError();
        if (reason != REPLY_ACK) { rejectForward(command, reason); continue; }
      }
      currentCommand = command;
      stepTimingActive = true;
      stepTimingStarted = false;
      stepDriveCycles = 0;
      stepDriveUs = 0;
      setMotionPulses(command);
      stepExpectedDriveCycles = command == 'l' || command == 'r' ? SLOW_TURN_CYCLES : SLOW_MOVE_CYCLES;
      movementCycles = stepExpectedDriveCycles;
      neutralCycles = SLOW_STOP_CYCLES;
      stoppingCycles = 0;
      beginMotion(true);
    }
    else if (command == 'Y') setLightMode(STANDBY);
    else if (command == 'W') setLightMode(WORKING);
    else if (command == 'F') { setLightMode(FOUND); beep(); }
    else if (command == 'M') silenceSpeaker();
    else if (command == 'T') beep();
    else continue;
    queueControl(command);
  }
}

void setup()
{
  // No wheel pulses at boot. D19 is never reused as an LED output.
  const uint8_t outputs[] = {LEFT_PIN, RIGHT_PIN, TRIGGER_PIN, RED_PIN, YELLOW_PIN, BLUE_PIN, SPEAKER_PIN};
  for (uint8_t pin : outputs)
  {
    digitalWrite(pin, LOW);
    pinMode(pin, OUTPUT);
  }
  pinMode(ECHO_PIN, INPUT);
  PCIFR = _BV(PCIF2);
  PCMSK2 |= _BV(PCINT20);
  PCICR |= _BV(PCIE2);
  setLightMode(STANDBY);
  settleStartedMs = millis();
  Serial.begin(9600);
  reportStatus();
}

void loop()
{
  const uint32_t previousSonar = sonarSequence;
  tickPeripherals();
  if (sonarSequence != previousSonar && timedKind == 4 && (timedArmed || timedActive || timedFinishing)) {
    if (timedArmed && rangeState == RANGE_OK && distanceMm > FORWARD_MIN_MM) {
      timedArmed = false; timedActive = true; timedStart = millis(); nextSonarSlot = 1;
    }
    if (timedActive || (timedFinishing && timedReason == TM_OK && nextSonarSlot == 11)) {
      timedReply(TIMED_SAMPLE, 0, timedId, static_cast<uint16_t>(millis() - timedStart),
                 rangeState == RANGE_OK ? distanceMm : -1);
      if (timedFinishing) nextSonarSlot = 12;
    }
  }
  checkCruise();
  receiveCommands();
  checkCruise();
  if (movementCycles && (currentCommand == 'f' || currentCommand == '1'))
  {
    const uint8_t reason = forwardError();
    if (reason != REPLY_ACK) rejectForward(currentCommand, reason);
  }
  if (timedActive || timedArmed) {
    if ((timedKind == 1 || timedKind == 4) && (forwardError() != REPLY_ACK || distanceMm <= FORWARD_MIN_MM))
      finishTimed(forwardError() == REPLY_NO_RANGE ? TM_RANGE : TM_NEAR);
    else if (timedActive && static_cast<uint32_t>(millis() - timedStart) >= timedDuration) finishTimed(TM_OK);
    else if (timedArmed && static_cast<uint32_t>(millis() - timedStart) > 350) finishTimed(TM_RANGE);
  }
  if (timedActive) pulseCycle(leftPulse, rightPulse);
  else if (cruiseState == CRUISE_RUNNING)
  {
    pulseCycle(LEFT_FORWARD_US, RIGHT_FORWARD_US);
  }
  else if (movementCycles)
  {
    const bool firstDrive = stepTimingActive && !stepTimingStarted;
    const uint32_t driveStart = micros();
    pulseCycle(leftPulse, rightPulse);
    const uint32_t driveEnd = micros();
    if (stepTimingActive)
    {
      if (firstDrive) { stepStartedUs = driveStart; stepTimingStarted = true; }
      stepDriveUs += static_cast<uint32_t>(driveEnd - driveStart);
      ++stepDriveCycles;
    }
    if (--movementCycles == 0) stoppingCycles = neutralCycles;
  }
  else if (stoppingCycles)
  {
    pulseCycle(1500, 1500);
    const uint32_t stopEnd = micros();
    if (--stoppingCycles == 0)
    {
      if (stepTimingActive && stepTimingStarted && stepDriveCycles == stepExpectedDriveCycles)
      {
        ++stepSequence;
        queueStep(currentCommand, stepSequence, static_cast<uint32_t>(stopEnd - stepStartedUs), stepDriveUs);
      }
      stepTimingActive = false;
      if (cruisePendingEvent)
      {
        queueCruise();
        cruisePendingEvent = false;
      }
      if (timedFinishing) {
        timedReply(TIMED_END, timedReason, timedId, timedDriveMs, timedEndRange);
        timedFinishing = false;
        if (currentCommand == '0') queueControl('0', true);
      } else if (currentCommand != 'G') queueControl(currentCommand, true);
      currentCommand = '0';
      finishMotion();
    }
  }
  else
  {
    delay(1);
  }
  serviceSerial();
}

