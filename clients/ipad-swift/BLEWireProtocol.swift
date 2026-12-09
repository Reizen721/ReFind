import Foundation

/// Case matters: `F` is the found indicator, while `f` is a short forward step.
enum BLEWireProtocol {
    static let allowed = Set("01234YWFMT?fblr")
    static let motion = Set("01234fblr")
    static let slow = Set("fblr")
    static let firmware = "OUT13_PERIPHERALS_11"

    static func command(_ text: String) -> Character? {
        guard text.utf8.count == 1, let char = text.first, allowed.contains(char) else { return nil }
        return char
    }

    enum Line {
        case ready
        case ack(Character)
        case done(Character)
        case step(Character, BLEStep)
        case rejection(Character?, String)
        case status(BLETelemetry)
        case ignored
    }

    static func parse(_ line: String) -> Line {
        if line.hasPrefix("READY OUT13_DIGITS_1 ") { return .ready }
        if line.hasPrefix("ACK "), line.utf8.count == 5,
           let value = command(String(line.dropFirst(4))) { return .ack(value) }
        if line.hasPrefix("DONE "), line.utf8.count == 6,
           let value = command(String(line.dropFirst(5))), motion.contains(value) { return .done(value) }
        if line.hasPrefix("STEP ") {
            let fields = line.split(separator: " ").map(String.init)
            guard fields.count == 5, let char = command(fields[1]), slow.contains(char),
                  let sequence = decimal(fields[2]), let total = decimal(fields[3]), let drive = decimal(fields[4]),
                  total > 0, drive > 0, drive <= total else { return .ignored }
            return .step(char, BLEStep(sequence: sequence, total_us: total, drive_us: drive))
        }
        if line.hasPrefix("ERR ") {
            let fields = line.split(separator: " ", maxSplits: 2).map(String.init)
            return .rejection(fields.count > 1 ? command(fields[1]) : nil, line)
        }
        if line.hasPrefix("STATUS "), let data = String(line.dropFirst(7)).data(using: .utf8),
           let telemetry = try? JSONDecoder().decode(BLETelemetry.self, from: data), telemetry.isValid {
            return .status(telemetry)
        }
        return .ignored
    }

    private static func decimal(_ value: String) -> UInt32? {
        guard !value.isEmpty, value.utf8.allSatisfy({ (48...57).contains($0) }) else { return nil }
        return UInt32(value)
    }
}

struct BLEStep: Equatable {
    let sequence: UInt32
    let total_us: UInt32
    let drive_us: UInt32

    var dictionary: [String: Any] {
        ["sequence": Int(sequence), "total_us": Int(total_us), "drive_us": Int(drive_us)]
    }
}

struct BLETelemetry: Codable {
    let firmware: String
    let protocol_version: Int
    let slow_step: Bool
    let step_timing: Bool
    let mode: String
    let command: String
    let moving: Bool
    let ultrasonic_state: String
    let distance_mm: Int?
    let distance_cm: Double?
    let sonar_sequence: UInt32
    let proximity_event: UInt32
    let sample_age_ms: UInt32?
    let speaker: Bool
    let settle_ms: UInt32
    let view_ready: Bool
    let motion_epoch: UInt32
    let settle_remaining_ms: UInt32
    let continuous_forward: Bool
    let cruise_id: UInt32
    let cruise_state: String

    var isValid: Bool {
        guard firmware == BLEWireProtocol.firmware, protocol_version == 3, slow_step, step_timing,
              ["STANDBY", "WORKING", "FOUND"].contains(mode),
              command.utf8.count == 1, let char = command.first,
              BLEWireProtocol.motion.contains(char) || char == "G",
              ["WAITING", "OK", "NO_ECHO", "OUT_OF_RANGE"].contains(ultrasonic_state) else { return false }
        guard continuous_forward, ["IDLE", "RUNNING", "NEAR", "NO_RANGE", "LEASE_EXPIRED", "TIME_LIMIT", "STOPPED"].contains(cruise_state) else { return false }
        guard settle_ms == 1000, settle_remaining_ms <= settle_ms else { return false }
        if view_ready && (moving || speaker || settle_remaining_ms != 0) { return false }
        if ultrasonic_state == "OK" {
            guard let mm = distance_mm, (20...4000).contains(mm),
                  let cm = distance_cm, cm.isFinite, abs(cm - Double(mm) / 10) <= 0.11 else { return false }
        } else if distance_mm != nil || distance_cm != nil { return false }
        return true
    }

    var dictionary: [String: Any] {
        guard let encoded = try? JSONEncoder().encode(self),
              let result = try? JSONSerialization.jsonObject(with: encoded) as? [String: Any] else { return [:] }
        return result
    }
}

/// Notifications may split any line or combine several lines. Oversized lines
/// are discarded up to the next newline instead of growing memory indefinitely.
struct BLELineBuffer {
    private var bytes: [UInt8] = []
    private var discarding = false
    static let limit = 2048

    mutating func reset() { bytes.removeAll(keepingCapacity: true); discarding = false }

    mutating func consume(_ data: Data) -> [String] {
        var lines: [String] = []
        for byte in data {
            if byte == 10 {
                if !discarding {
                    if bytes.last == 13 { bytes.removeLast() }
                    lines.append(String(decoding: bytes, as: UTF8.self))
                }
                bytes.removeAll(keepingCapacity: true)
                discarding = false
            } else if !discarding {
                bytes.append(byte)
                if bytes.count > Self.limit {
                    bytes.removeAll(keepingCapacity: true)
                    discarding = true
                }
            }
        }
        return lines
    }
}
