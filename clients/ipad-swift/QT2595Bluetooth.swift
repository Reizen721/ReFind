import Foundation
import CoreBluetooth
import UIKit

/// One local BLE owner, one outstanding firmware operation, no command replay.
/// The web page acquires/releases the server lease; this class performs no HTTP.
@MainActor
final class QT2595Bluetooth: NSObject, CBCentralManagerDelegate, CBPeripheralDelegate {
    var onEvent: (([String: Any]) -> Void)?
    private let service = CBUUID(string: "FFE0")
    private let uart = CBUUID(string: "FFE1")
    private var central: CBCentralManager!
    private var peripheral: CBPeripheral?
    private var characteristic: CBCharacteristic?
    private var connectID: Any?
    private var handshakeTimer: Timer?
    private var heartbeat: Timer?
    private var pending: Operation?
    private var lineBuffer = BLELineBuffer()
    private var lastTelemetry: BLETelemetry?
    private var lastTelemetryAt: TimeInterval?
    private var readyLine = false
    private var startupStopDone = false
    private var handshaken = false
    private var disconnecting = false
    private var desiredConnection = false
    private var pendingWrites: [Character] = []
    private var backgroundTask = UIBackgroundTaskIdentifier.invalid
    private var lastDone = ""
    private var lastStepSequence: UInt32?
    private var lastError = ""
    private var session = UUID()
    private let freshness: TimeInterval = 3.5

    private enum Purpose {
        case external(Any)
        case startup
        case recovery
        case disconnect(Any?)
    }
    private final class Operation {
        let command: Character
        let purpose: Purpose
        var acknowledged = false
        var sent = false
        var queryReady = false
        var step: BLEStep?
        var timer: Timer?
        init(_ command: Character, _ purpose: Purpose) { self.command = command; self.purpose = purpose }
    }

    private var now: TimeInterval { ProcessInfo.processInfo.systemUptime }
    private var link: Bool { peripheral?.state == .connected && characteristic?.isNotifying == true }
    private var age: TimeInterval? { lastTelemetryAt.map { max(0, now - $0) } }
    private var ready: Bool { handshaken && link && (age.map { $0 <= freshness } ?? false) && !disconnecting }

    func handle(id: Any, action: String, command: String?) {
        switch action {
        case "state": reply(id, ok: true)
        case "connect": connect(id)
        case "disconnect": stopAndDisconnect(id: id)
        case "command":
            guard let command, let char = BLEWireProtocol.command(command) else {
                reply(id, ok: false, error: "不支持的单字符指令；小写 f/b/l/r 与大写灯控制不同。")
                return
            }
            guard !disconnecting else {
                reply(id, ok: false, error: "正在停车并断开连接，请等待当前操作。")
                return
            }
            guard char == "0" ? link : ready else {
                reply(id, ok: false, error: "QT2595 尚未连接、固件不匹配或状态已过期。")
                return
            }
            if char == "0" {
                cancelOperation("已被停车指令取消。")
            } else if pending != nil {
                reply(id, ok: false, error: "上一条指令尚未结束，请等待回执。")
                return
            }
            begin(char, purpose: .external(id))
        default: reply(id, ok: false, error: "不支持的蓝牙操作。")
        }
    }

    private func connect(_ id: Any) {
        if ready { reply(id, ok: true); return }
        guard connectID == nil, peripheral == nil, !disconnecting else {
            reply(id, ok: false, error: "正在连接或断开 QT2595，请等待当前操作。")
            return
        }
        connectID = id
        session = UUID()
        let attempt = session
        desiredConnection = true
        lastError = ""
        handshakeTimer = Timer.scheduledTimer(withTimeInterval: 12, repeats: false) { [weak self] _ in
            Task { @MainActor in
                guard let self, self.session == attempt, self.connectID != nil else { return }
                self.failConnection("连接或固件握手超时，请检查控制权和 QT2595 电源。")
            }
        }
        if central == nil { central = CBCentralManager(delegate: self, queue: .main) }
        else if central.state == .poweredOn { scan() }
        else if central.state != .unknown && central.state != .resetting {
            failConnection("请允许蓝牙访问并打开 iPad 蓝牙。")
        }
    }

    private func scan() {
        guard desiredConnection, peripheral == nil else { return }
        // Some UART modules omit the service UUID from advertisements. Match
        // the exact local name first, then verify FFE0/FFE1 after connecting.
        central.scanForPeripherals(withServices: nil, options: [CBCentralManagerScanOptionAllowDuplicatesKey: false])
    }

    func centralManagerDidUpdateState(_ central: CBCentralManager) {
        if central.state == .poweredOn { scan() }
        else if central.state != .unknown && central.state != .resetting {
            failConnection("蓝牙已关闭或访问被拒绝，请在 iPad 设置中检查。")
        }
    }

    func centralManager(_ central: CBCentralManager, didDiscover candidate: CBPeripheral,
                        advertisementData: [String: Any], rssi RSSI: NSNumber) {
        guard desiredConnection, peripheral == nil,
              (advertisementData[CBAdvertisementDataLocalNameKey] as? String ?? candidate.name) == "QT2595" else { return }
        central.stopScan()
        peripheral = candidate
        candidate.delegate = self
        central.connect(candidate, options: nil)
    }

    func centralManager(_ central: CBCentralManager, didConnect candidate: CBPeripheral) {
        guard desiredConnection, candidate === peripheral else { central.cancelPeripheralConnection(candidate); return }
        candidate.discoverServices([service])
    }

    func centralManager(_ central: CBCentralManager, didFailToConnect candidate: CBPeripheral, error: Error?) {
        guard candidate === peripheral else { return }
        failConnection("无法连接 QT2595，请先释放 Windows 上的蓝牙连接。")
    }

    func centralManager(_ central: CBCentralManager, didDisconnectPeripheral candidate: CBPeripheral, error: Error?) {
        guard candidate === peripheral else { return }
        failConnection(error == nil ? "QT2595 已断开。" : "QT2595 蓝牙连接中断；未重发任何运动指令。")
    }

    func peripheral(_ candidate: CBPeripheral, didDiscoverServices error: Error?) {
        guard candidate === peripheral, error == nil,
              let found = candidate.services?.first(where: { $0.uuid == service }) else {
            failConnection("QT2595 未提供 FFE0 串口服务。")
            return
        }
        candidate.discoverCharacteristics([uart], for: found)
    }

    func peripheral(_ candidate: CBPeripheral, didDiscoverCharacteristicsFor service: CBService, error: Error?) {
        guard candidate === peripheral, error == nil,
              let found = service.characteristics?.first(where: { $0.uuid == uart }),
              found.properties.contains(.write) || found.properties.contains(.writeWithoutResponse),
              found.properties.contains(.notify) || found.properties.contains(.indicate) else {
            failConnection("FFE1 必须同时支持写入和通知。")
            return
        }
        characteristic = found
        candidate.setNotifyValue(true, for: found)
    }

    func peripheral(_ candidate: CBPeripheral, didUpdateNotificationStateFor characteristic: CBCharacteristic, error: Error?) {
        guard candidate === peripheral, characteristic.uuid == uart else { return }
        guard error == nil, characteristic.isNotifying else { failConnection("FFE1 通知订阅失败。"); return }
        // Every new connection proves stop before it becomes controllable.
        begin("0", purpose: .startup)
    }

    private func begin(_ char: Character, purpose: Purpose) {
        let operation = Operation(char, purpose)
        pending = operation
        let timeout: TimeInterval
        switch purpose { case .disconnect: timeout = 1.5; default: timeout = BLEWireProtocol.motion.contains(char) ? 5 : 3.5 }
        operation.timer = Timer.scheduledTimer(withTimeInterval: timeout, repeats: false) { [weak self, weak operation] _ in
            Task { @MainActor in
                guard let self, let operation, self.pending === operation else { return }
                self.operationFailed("固件指令回执超时；未自动重试。")
            }
        }
        flush()
    }

    private func flush() {
        guard let operation = pending, !operation.sent, let peripheral, let characteristic, link else { return }
        let response = characteristic.properties.contains(.write)
        guard response || peripheral.canSendWriteWithoutResponse else { return }
        operation.sent = true
        write(operation.command)
    }

    private func write(_ char: Character) {
        guard let peripheral, let characteristic, link else { return }
        let response = characteristic.properties.contains(.write)
        guard response || peripheral.canSendWriteWithoutResponse else { return }
        if response { pendingWrites.append(char) }
        peripheral.writeValue(Data(String(char).utf8), for: characteristic,
                              type: response ? .withResponse : .withoutResponse)
    }

    func peripheralIsReady(toSendWriteWithoutResponse peripheral: CBPeripheral) { flush() }

    func peripheral(_ peripheral: CBPeripheral, didWriteValueFor characteristic: CBCharacteristic, error: Error?) {
        guard characteristic.uuid == uart, !pendingWrites.isEmpty else { return }
        let char = pendingWrites.removeFirst()
        if let error, pending?.command == char { operationFailed("蓝牙写入失败：\(error.localizedDescription)") }
    }

    func peripheral(_ candidate: CBPeripheral, didUpdateValueFor characteristic: CBCharacteristic, error: Error?) {
        guard candidate === peripheral, characteristic.uuid == uart else { return }
        guard error == nil, let data = characteristic.value else { failConnection("蓝牙通知读取失败。"); return }
        for line in lineBuffer.consume(data) { consume(line) }
    }

    private func consume(_ line: String) {
        switch BLEWireProtocol.parse(line) {
        case .ready:
            readyLine = true
            if let operation = pending, operation.command == "?", operation.sent { operation.queryReady = true }
        case .status(let value):
            lastTelemetry = value
            lastTelemetryAt = now
            if let operation = pending, operation.command == "?", operation.sent, operation.queryReady { complete(operation) }
            completeHandshakeIfPossible()
            emit(kind: "telemetry")
        case .ack(let char):
            guard let operation = pending, operation.command == char, operation.sent else { return }
            operation.acknowledged = true
            if !BLEWireProtocol.motion.contains(char) { complete(operation) }
        case .done(let char):
            lastDone = "DONE \(char)"
            guard let operation = pending, operation.command == char, operation.sent, operation.acknowledged else { return }
            guard !BLEWireProtocol.slow.contains(char) || operation.step != nil else {
                operationFailed("短步缺少匹配的 STEP 固件计时记录；不报告成功。")
                return
            }
            complete(operation)
        case .step(let char, let step):
            guard let operation = pending, operation.command == char, operation.sent,
                  operation.acknowledged, BLEWireProtocol.slow.contains(char) else { return }
            let advance = lastStepSequence.map { step.sequence &- $0 }
            guard operation.step == nil, advance.map({ $0 > 0 && $0 < 0x80000000 }) ?? true else {
                operationFailed("短步 STEP 序号重复或倒退；不报告成功。")
                return
            }
            operation.step = step
            lastStepSequence = step.sequence
        case .rejection(let char, let message):
            guard let operation = pending, char == nil || operation.command == char else { return }
            // An ERR after ACK remains failure. The later DONE cannot reverse it.
            operationFailed(message)
        case .ignored:
            if line.hasPrefix("STATUS ") { failConnection("STATUS 不符合 OUT13_PERIPHERALS_11 / protocol_version=3 / slow_step / step_timing / view_ready / continuous_forward 协议。") }
        }
        completeHandshakeIfPossible()
    }

    private func complete(_ operation: Operation) {
        guard pending === operation else { return }
        operation.timer?.invalidate()
        pending = nil
        let ack = operation.command == "?" ? "READY OUT13_DIGITS_1" : "ACK \(operation.command)"
        let done = BLEWireProtocol.motion.contains(operation.command) ? "DONE \(operation.command)" : nil
        switch operation.purpose {
        case .external(let id): reply(id, ok: true, ack: ack, done: done, step: operation.step)
        case .startup:
            startupStopDone = true
            write("?")
        case .recovery: break
        case .disconnect(let id): finishDisconnect(id: id, stopped: true)
        }
    }

    private func completeHandshakeIfPossible() {
        guard !handshaken, startupStopDone, readyLine, lastTelemetry != nil,
              age.map({ $0 <= freshness }) == true, link, !disconnecting else { return }
        handshaken = true
        handshakeTimer?.invalidate(); handshakeTimer = nil
        if let id = connectID { connectID = nil; reply(id, ok: true, ack: "READY OUT13_DIGITS_1") }
        emit(kind: "connection")
        heartbeat?.invalidate()
        let attempt = session
        heartbeat = Timer.scheduledTimer(withTimeInterval: 1.25, repeats: true) { [weak self] _ in
            Task { @MainActor in
                guard let self, self.session == attempt, self.handshaken, !self.disconnecting else { return }
                guard self.age.map({ $0 <= self.freshness }) == true else {
                    self.stopAndDisconnect(id: nil)
                    return
                }
                if self.pending == nil { self.write("?") }
            }
        }
    }

    private func cancelOperation(_ message: String) {
        guard let operation = pending else { return }
        operation.timer?.invalidate(); pending = nil
        if case .external(let id) = operation.purpose {
            reply(id, ok: false, ack: message.hasPrefix("ERR ") ? message : nil, error: message)
        }
    }

    private func operationFailed(_ message: String) {
        guard let operation = pending else { return }
        let purpose = operation.purpose
        cancelOperation(message)
        lastError = message
        switch purpose {
        case .startup: failConnection(message)
        case .disconnect(let id): finishDisconnect(id: id, stopped: false)
        case .recovery: failConnection(message)
        case .external:
            if BLEWireProtocol.motion.contains(operation.command), link {
                begin("0", purpose: .recovery)
            }
        }
    }

    func stopAndDisconnect(id: Any?) {
        guard !disconnecting else {
            if let id { reply(id, ok: false, error: "正在停车并断开蓝牙。") }
            return
        }
        disconnecting = true
        desiredConnection = false
        central?.stopScan()
        handshakeTimer?.invalidate(); handshakeTimer = nil
        heartbeat?.invalidate(); heartbeat = nil
        if let pendingID = connectID {
            connectID = nil; reply(pendingID, ok: false, error: "连接已取消。")
        }
        cancelOperation("已被断开连接操作取消。")
        if link { begin("0", purpose: .disconnect(id)) }
        else { finishDisconnect(id: id, stopped: false, alreadyDisconnected: peripheral == nil) }
    }

    func enterBackground() {
        guard peripheral != nil || connectID != nil else { return }
        if backgroundTask == .invalid {
            let attempt = session
            backgroundTask = UIApplication.shared.beginBackgroundTask(withName: "ReFind BLE stop") { [weak self] in
                Task { @MainActor in
                    guard let self, self.session == attempt, self.backgroundTask != .invalid else { return }
                    self.finishDisconnect(id: nil, stopped: false)
                }
            }
        }
        stopAndDisconnect(id: nil)
    }

    private func finishDisconnect(id: Any?, stopped: Bool, alreadyDisconnected: Bool = false) {
        tearDown()
        if let id { reply(id, ok: stopped || alreadyDisconnected, ack: stopped ? "ACK 0" : nil, done: stopped ? "DONE 0" : nil,
                          error: stopped || alreadyDisconnected ? nil : "蓝牙已断开，但停车回执未确认。") }
        emit(kind: "connection", error: stopped || alreadyDisconnected ? nil : "蓝牙已断开；停车回执未确认。")
        if backgroundTask != .invalid { UIApplication.shared.endBackgroundTask(backgroundTask); backgroundTask = .invalid }
    }

    private func failConnection(_ message: String) {
        let id = connectID
        connectID = nil
        let disconnectID: Any?
        if let operation = pending, case .disconnect(let value) = operation.purpose { disconnectID = value }
        else { disconnectID = nil }
        cancelOperation(message)
        lastError = message
        if link { write("0") } // Best effort only; do not claim a parking ACK.
        tearDown()
        if let id { reply(id, ok: false, error: message) }
        if let disconnectID { reply(disconnectID, ok: false, error: message) }
        emit(kind: "connection", error: message)
        if backgroundTask != .invalid { UIApplication.shared.endBackgroundTask(backgroundTask); backgroundTask = .invalid }
    }

    private func tearDown() {
        session = UUID()
        desiredConnection = false
        handshaken = false
        handshakeTimer?.invalidate(); handshakeTimer = nil
        heartbeat?.invalidate(); heartbeat = nil
        pending?.timer?.invalidate(); pending = nil
        central?.stopScan()
        if let candidate = peripheral { candidate.delegate = nil; central?.cancelPeripheralConnection(candidate) }
        peripheral = nil; characteristic = nil
        pendingWrites.removeAll(); lineBuffer.reset()
        lastTelemetry = nil; lastTelemetryAt = nil
        lastStepSequence = nil
        readyLine = false; startupStopDone = false; disconnecting = false
    }

    private func state() -> [String: Any] {
        var value = lastTelemetry?.dictionary ?? [:]
        value["online"] = ready
        value["connected"] = ready
        value["transport"] = "ipad-native"
        value["telemetry_age_s"] = age.map { $0 as Any } ?? NSNull()
        value["busy"] = pending != nil
        value["last_done"] = lastDone
        value["last_error"] = lastError
        return value
    }

    private func reply(_ id: Any, ok: Bool, ack: String? = nil, done: String? = nil, step: BLEStep? = nil, error: String? = nil) {
        var value: [String: Any] = ["id": id, "ok": ok, "kind": "reply", "connected": ready, "state": state()]
        if let ack { value["ack"] = ack }
        if let done { value["done"] = done }
        if let step { value["step"] = step.dictionary }
        if let error { value["error"] = error }
        onEvent?(value)
    }

    private func emit(kind: String, error: String? = nil) {
        var value: [String: Any] = ["ok": error == nil, "kind": kind, "connected": ready, "state": state()]
        if let error { value["error"] = error }
        onEvent?(value)
    }
}
