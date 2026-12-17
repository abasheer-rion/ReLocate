import AppKit
import Foundation
import SwiftUI

struct LocationPin {
    let latitude: Double
    let longitude: Double

    init?(_ input: String) {
        let text = input.trimmingCharacters(in: .whitespacesAndNewlines)
        let candidates = Self.mapCoordinates(text) + [text]
        for candidate in candidates {
            let parts = candidate.replacingOccurrences(of: "−", with: "-")
                .split(whereSeparator: { $0.isWhitespace || $0 == "," })
            guard parts.count == 2,
                  let latitude = Double(parts[0]), (-90...90).contains(latitude),
                  let longitude = Double(parts[1]), (-180...180).contains(longitude) else { continue }
            self.latitude = latitude
            self.longitude = longitude
            return
        }
        return nil
    }

    private static func mapCoordinates(_ text: String) -> [String] {
        guard let url = URLComponents(string: text) else { return [] }
        let host = url.host?.lowercased()
        if host == "maps.apple.com" {
            let query = url.queryItems ?? []
            return ["coordinate", "ll", "sll", "q"].compactMap { key in
                query.first(where: { $0.name == key })?.value
            }
        }
        if host == "www.google.com" || host == "maps.google.com" {
            guard url.path.hasPrefix("/maps") || host == "maps.google.com" else { return [] }
            let values = (url.queryItems ?? [])
                .filter { ["query", "q", "ll"].contains($0.name) }.compactMap(\.value)
            guard let center = url.path.split(separator: "@", maxSplits: 1).dropFirst().first else { return values }
            let place = center.split(separator: "/").first ?? ""
            return values + [place.split(separator: ",").prefix(2).joined(separator: ",")]
        }
        return []
    }

    var caption: String {
        String(format: "%.5f, %.5f", locale: Locale(identifier: "en_US_POSIX"), latitude, longitude)
    }

    var arguments: [String] {
        ["--", String(latitude), String(longitude)]
    }
}

enum DeviceConnection: String, CaseIterable, Identifiable {
    case usb = "USB"
    case macWireless = "Mac Wi-Fi"
    case pairedAddress = "Paired address"

    var id: Self { self }

    func arguments(address: String) -> [String]? {
        switch self {
        case .usb:
            return ["--userspace"]
        case .macWireless:
            return ["--native"]
        case .pairedAddress:
            let value = address.trimmingCharacters(in: .whitespacesAndNewlines)
            guard let url = URLComponents(string: "tcp://" + value),
                  let host = url.host, !host.isEmpty, !host.hasPrefix("-"),
                  host.utf8.allSatisfy({ (48...57).contains($0) || (65...90).contains($0) ||
                      (97...122).contains($0) || $0 == 45 || $0 == 46 }),
                  url.path.isEmpty, url.query == nil, url.fragment == nil,
                  url.user == nil, url.password == nil,
                  url.port.map({ (1...65535).contains($0) }) ?? true else { return nil }
            let destination = url.port.map { "\(host):\($0)" } ?? host
            return ["--remotepairing-host", destination]
        }
    }
}

@MainActor
final class LocationSession: ObservableObject {
    private enum Operation: Equatable {
        case probe, apply, restore
    }

    private static let needsRestoreKey = "needsRestore"
    @Published private(set) var status = UserDefaults.standard.bool(forKey: LocationSession.needsRestoreKey)
        ? "A test pin may still be set. Restore first." : "Ready"
    // Saved, so quitting or crashing doesn't hide a pin that still needs clearing.
    @Published private(set) var needsRestore = UserDefaults.standard.bool(forKey: LocationSession.needsRestoreKey) {
        didSet { UserDefaults.standard.set(needsRestore, forKey: Self.needsRestoreKey) }
    }
    private var awake: NSObjectProtocol?
    @Published private(set) var isBusy = false
    @Published private(set) var details = ""
    @Published private(set) var hasDeviceResponse = false
    private var process: Process?
    private var restoreRequested = false
    private var activeConnection: [String]?
    private var deadline: Task<Void, Never>?
    private var timedOut = false
    private var receivedServiceList = false
    private var currentOperation: Operation?

    static var helper: URL? {
        let support = FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent("Library/Application Support/Location Bench/venv/bin/pymobiledevice3")
        let locations = [
            Bundle.main.bundleURL.deletingLastPathComponent()
                .appendingPathComponent("helper-venv/bin/pymobiledevice3").path,
            support.path,
            FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent(".local/bin/pymobiledevice3").path,
            "/opt/homebrew/bin/pymobiledevice3", "/usr/local/bin/pymobiledevice3"
        ]
        return locations.first(where: FileManager.default.isExecutableFile(atPath:))
            .map { URL(fileURLWithPath: $0) }
    }

    func check(_ connection: [String]) {
        guard process == nil, !needsRestore else { return }
        start(["remote", "rsd-info"] + connection, operation: .probe)
    }

    func apply(_ pin: LocationPin, connection: [String]) {
        guard process == nil, !needsRestore else { return }
        activeConnection = connection
        start(["developer", "dvt", "simulate-location", "set"] + connection + pin.arguments,
              operation: .apply)
    }

    func restore(connection: [String]) {
        guard !restoreRequested else { return }
        if let process, needsRestore {
            guard currentOperation == .apply else { return }
            restoreRequested = true
            deadline?.cancel()
            status = "Closing the simulation session…"
            if process.isRunning { process.interrupt() }
        } else if process == nil {
            start(["developer", "dvt", "simulate-location", "clear"] + connection,
                  operation: .restore)
        }
    }

    func interruptOnExit() {
        if let process, process.isRunning { process.interrupt() }
    }

    private func start(_ arguments: [String], operation: Operation) {
        guard let helper = Self.helper else {
            status = "Helper missing"
            details = "Run Install_Helper.command, then try again."
            return
        }
        let task = Process()
        let output = Pipe()
        task.executableURL = helper
        task.arguments = arguments
        var environment = ProcessInfo.processInfo.environment
        environment["PYTHONUNBUFFERED"] = "1"
        task.environment = environment
        task.standardOutput = output
        task.standardError = output
        task.standardInput = FileHandle.nullDevice
        output.fileHandleForReading.readabilityHandler = { [weak self] handle in
            let data = handle.availableData
            guard !data.isEmpty else { return }
            let message = String(decoding: data, as: UTF8.self)
            Task { @MainActor [weak self] in
                guard let self, self.process === task else { return }
                let combined = self.details + message
                if operation == .probe, combined.contains("\"Services\"") {
                    self.receivedServiceList = true
                }
                self.details = String(combined.suffix(4_000))
                // The helper prints this after the device's location command returns.
                if operation == .apply, !self.restoreRequested, !self.timedOut,
                   self.details.contains("Press Ctrl+C to send a SIGINT") {
                    self.deadline?.cancel()
                    self.hasDeviceResponse = true
                    self.status = "Device command returned. Verify the shared pin."
                }
            }
        }
        task.terminationHandler = { [weak self] completed in
            let code = completed.terminationStatus
            output.fileHandleForReading.readabilityHandler = nil
            Task { @MainActor [weak self] in
                self?.finished(code, operation: operation)
            }
        }
        details = ""
        timedOut = false
        receivedServiceList = false
        hasDeviceResponse = false
        switch operation {
        case .probe: status = "Checking developer connection…"
        case .apply: status = "Starting developer location session…"
        case .restore: status = "Restoring actual location…"
        }
        isBusy = true
        do {
            try task.run()
            process = task
            currentOperation = operation
            if operation == .apply {
                needsRestore = true
                // The pin lasts only as long as the helper's session; idle sleep would end it.
                awake = ProcessInfo.processInfo.beginActivity(
                    options: [.userInitiated, .idleSystemSleepDisabled],
                    reason: "Holding a test location on the iPhone")
            }
            deadline = Task { [weak self] in
                do { try await Task.sleep(for: .seconds(25)) } catch { return }
                guard let self, self.process === task, task.isRunning else { return }
                self.timedOut = true
                task.terminate()
            }
        } catch {
            output.fileHandleForReading.readabilityHandler = nil
            status = "Could not launch the helper"
            details = error.localizedDescription
            isBusy = false
        }
    }

    private func finished(_ code: Int32, operation: Operation) {
        deadline?.cancel()
        deadline = nil
        if let awake { ProcessInfo.processInfo.endActivity(awake) }
        awake = nil
        process = nil
        currentOperation = nil
        isBusy = false
        if restoreRequested, let activeConnection {
            restoreRequested = false
            restore(connection: activeConnection)
        } else if operation == .probe {
            if timedOut {
                status = "Connection check timed out"
            } else if code == 0, receivedServiceList {
                status = "Developer connection verified"
            } else {
                status = "Developer connection could not be verified"
            }
        } else if operation == .restore {
            needsRestore = code != 0 || timedOut
            if !needsRestore { activeConnection = nil }
            status = timedOut ? "Restore timed out" :
                (code == 0 ? "Restore command finished" : "Restore failed (exit \(code))")
        } else if timedOut {
            status = "No device response. Try Restore."
        } else {
            status = code == 0 ? "Session ended. Restore before applying again." :
                "Session ended (exit \(code)). Check details or try Restore."
        }
    }
}

@main
struct LocationBenchApp: App {
    @StateObject private var session = LocationSession()
    @State private var coordinates = ""
    @State private var showDetails = false
    @State private var helperReady = LocationSession.helper != nil
    @State private var pasteError = false
    @AppStorage("deviceConnection") private var selectedConnection = DeviceConnection.usb
    @AppStorage("lastTestPin") private var savedPin = ""
    @AppStorage("pairedAddress") private var address = ""

    private var connection: [String]? { selectedConnection.arguments(address: address) }

    init() {
        if CommandLine.arguments.contains("--check-helper") {
            guard let helper = LocationSession.helper else { exit(1) }
            print(helper.path)
            exit(0)
        }
        if CommandLine.arguments.contains("--self-test") {
            let valid = LocationPin(" 37.3349, -122.0090 ")
            precondition(valid?.arguments.suffix(2).joined(separator: ",") == "37.3349,-122.009")
            precondition(LocationPin("90,180") != nil)
            precondition(LocationPin("91,0") == nil)
            precondition(LocationPin("NaN,0") == nil)
            precondition(LocationPin("10,20,30") == nil)
            precondition(LocationPin("https://maps.apple.com/?ll=37.3349%2C-122.009")?.latitude == 37.3349)
            precondition(LocationPin("https://www.google.com/maps/@37.3349,-122.009,15z")?.longitude == -122.009)
            precondition(LocationPin("https://elsewhere.example/?ll=37.3349,-122.009") == nil)
            precondition(LocationPin("37.3349, −122.009")?.longitude == -122.009)
            precondition(DeviceConnection.usb.arguments(address: "") == ["--userspace"])
            precondition(DeviceConnection.macWireless.arguments(address: "") == ["--native"])
            precondition(DeviceConnection.pairedAddress.arguments(address: " 100.64.0.1:49152 ") ==
                         ["--remotepairing-host", "100.64.0.1:49152"])
            precondition(DeviceConnection.pairedAddress.arguments(address: "example.com/path") == nil)
            precondition(DeviceConnection.pairedAddress.arguments(address: "example.com:65536") == nil)
            print("Coordinate validation and command construction passed.")
            exit(0)
        }
    }

    var body: some Scene {
        WindowGroup("Location Bench") {
            VStack(alignment: .leading, spacing: 22) {
                VStack(alignment: .leading, spacing: 8) {
                    Text("Location Bench").font(.system(size: 40, weight: .semibold, design: .rounded))
                    Text("Test a fixed pin on your paired iPhone.")
                        .foregroundStyle(.secondary)
                }
                VStack(alignment: .leading, spacing: 8) {
                    HStack(spacing: 12) {
                        Picker("Connection", selection: $selectedConnection) {
                            ForEach(DeviceConnection.allCases) { Text($0.rawValue).tag($0) }
                        }
                        .disabled(session.isBusy)
                        Button("Check connection") {
                            if let connection { session.check(connection) }
                        }
                        .disabled(!helperReady || connection == nil || session.isBusy || session.needsRestore)
                    }
                    if selectedConnection == .pairedAddress {
                        TextField("Paired iPhone IP or hostname", text: $address)
                            .textFieldStyle(.roundedBorder)
                            .disabled(session.isBusy)
                    }
                }
                VStack(alignment: .leading, spacing: 10) {
                    Text("Test pin").fontWeight(.semibold)
                    HStack(spacing: 8) {
                        TextField("Coordinates or Maps link", text: $coordinates)
                            .textFieldStyle(.roundedBorder)
                            .accessibilityLabel("Coordinates or Maps link")
                            .onChange(of: coordinates) { _, _ in pasteError = false }
                        Button("Paste pin") {
                            let pasted = NSPasteboard.general.string(forType: .string) ?? ""
                            if LocationPin(pasted) != nil {
                                coordinates = pasted
                                pasteError = false
                            } else {
                                pasteError = true
                            }
                        }
                    }
                    .disabled(session.isBusy)
                    if let pin = LocationPin(coordinates) {
                        Text(pin.caption).font(.callout.monospacedDigit()).foregroundStyle(.secondary)
                    } else if pasteError || !coordinates.isEmpty {
                        Text("Use decimal coordinates or a Maps link containing a coordinate.")
                            .font(.callout).foregroundStyle(.secondary)
                    }
                    HStack(spacing: 12) {
                        Button("Apply test pin") {
                            if let pin = LocationPin(coordinates), let connection {
                                session.apply(pin, connection: connection)
                            }
                        }
                        .buttonStyle(.borderedProminent)
                        .disabled(!helperReady || connection == nil || LocationPin(coordinates) == nil || session.isBusy || session.needsRestore)
                        Button("Restore actual location") {
                            if let connection { session.restore(connection: connection) }
                        }
                        .disabled(!helperReady || connection == nil || (session.isBusy && !session.needsRestore))
                    }
                    .controlSize(.large)
                }
                Divider()
                VStack(alignment: .leading, spacing: 8) {
                    Label(helperReady ? session.status : "Device helper required",
                          systemImage: helperReady ? "cable.connector" : "exclamationmark.circle")
                        .fontWeight(.medium)
                    if !helperReady {
                        Text("Install the helper with the included setup file, then return to this window.")
                            .font(.callout).foregroundStyle(.secondary)
                    }
                    Text("Verify the result from a consenting contact’s Find My People view. Restore before disconnecting.")
                        .font(.callout).foregroundStyle(.secondary)
                    if !session.details.isEmpty {
                        DisclosureGroup("Connection details", isExpanded: $showDetails) {
                            ScrollView {
                                Text(session.details).font(.system(.caption, design: .monospaced))
                                    .textSelection(.enabled).frame(maxWidth: .infinity, alignment: .leading)
                            }
                            .frame(maxHeight: 110)
                        }
                    }
                }
            }
            .padding(32)
            .frame(minWidth: 490, idealWidth: 520, minHeight: 340)
            .tint(Color(red: 0.16, green: 0.38, blue: 0.50))
            .onAppear {
                if coordinates.isEmpty { coordinates = savedPin }
            }
            .onChange(of: session.hasDeviceResponse) { _, received in
                if received { savedPin = coordinates }
            }
            .onReceive(NotificationCenter.default.publisher(for: NSApplication.didBecomeActiveNotification)) { _ in
                helperReady = LocationSession.helper != nil
            }
            .onReceive(NotificationCenter.default.publisher(for: NSApplication.willTerminateNotification)) { _ in
                session.interruptOnExit()
            }
        }
        .windowResizability(.contentSize)
    }
}
