import Darwin
import Foundation

public struct TerminationFailure: Sendable {
    public let name: String
    public let message: String
}

public struct WasteScanner: Sendable {
    struct ExitTimeouts: Sendable {
        var afterGracefulShutdown: Duration = .seconds(5)
        var afterSIGTERM: Duration = .seconds(3)
        var afterSIGKILL: Duration = .seconds(2)
    }

    private let registry: DetectorRegistry
    private let tools: DeveloperTools
    private let inspect: @Sendable () async throws -> [ProcessSample]
    private let identityStatus: @Sendable (ProcessIdentity) -> ProcessIdentityStatus
    private let signalProcess: @Sendable (Int32, Int32) -> Int32
    private let exitTimeouts: ExitTimeouts

    public init(registry: DetectorRegistry = DetectorRegistry(), tools: DeveloperTools = .resolve()) {
        self.init(registry: registry, tools: tools, inspect: SystemInspector().inspect)
    }

    init(
        registry: DetectorRegistry, tools: DeveloperTools,
        identityStatus: @escaping @Sendable (ProcessIdentity) -> ProcessIdentityStatus = SystemInspector.status(of:),
        signalProcess: @escaping @Sendable (Int32, Int32) -> Int32 = { pid, signal in
            Darwin.kill(pid, signal) == 0 ? 0 : errno
        },
        exitTimeouts: ExitTimeouts = .init(),
        inspect: @escaping @Sendable () async throws -> [ProcessSample] = SystemInspector().inspect
    ) {
        self.registry = registry
        self.tools = tools
        self.identityStatus = identityStatus
        self.signalProcess = signalProcess
        self.exitTimeouts = exitTimeouts
        self.inspect = inspect
    }

    public func scan() async throws -> [WasteItem] {
        let processes = try await inspect()
        try Task.checkCancellation()
        let scan = Task.detached(priority: .utility) {
            let items = registry.detect(in: ProcessSnapshot(processes: processes), using: tools)
            try Task.checkCancellation()
            return items.sorted {
                if $0.memoryBytes != $1.memoryBytes { return $0.memoryBytes > $1.memoryBytes }
                if $0.name != $1.name { return $0.name < $1.name }
                return $0.members[0].pid < $1.members[0].pid
            }
        }
        return try await withTaskCancellationHandler {
            try await scan.value
        } onCancel: {
            scan.cancel()
        }
    }

    public func terminate(_ items: [WasteItem]) async -> [TerminationFailure] {
        await Task.detached(priority: .utility) {
            var failures: [TerminationFailure] = []
            for item in items {
                if let message = await terminate(item) {
                    failures.append(TerminationFailure(name: item.name, message: message))
                }
            }
            return failures
        }.value
    }

    private func terminate(_ item: WasteItem) async -> String? {
        let members = item.members
        guard members.allSatisfy({ !ProcessProtection.excludes($0) && $0.identity.pid == $0.pid }) else {
            return "選取的項目包含受保護的程序。"
        }
        let identities = members.map(\.identity)

        if item.shutdown != .signals,
           identities.dropFirst().allSatisfy({ identityStatus($0) != .unverified }),
           identityStatus(identities[0]) == .matched, requestShutdown(item.shutdown) {
            if await waitForExit(identities, timeout: exitTimeouts.afterGracefulShutdown).isEmpty { return nil }
        }

        var signalResults = send(SIGTERM, to: identities)
        let suspended = members.filter { $0.state.hasPrefix("T") && signalResults[$0.pid] == 0 }
        signalResults.merge(send(SIGCONT, to: suspended.map(\.identity))) { _, latest in latest }
        var running = await waitForExit(identities, timeout: exitTimeouts.afterSIGTERM)
        if case .androidEmulator = item.shutdown {
            let verified = running.filter {
                $0.status == .matched && signalResults[$0.identity.pid] != nil
            }.map(\.identity)
            if !verified.isEmpty {
                signalResults.merge(send(SIGKILL, to: verified)) { _, latest in latest }
                running = await waitForExit(running.map(\.identity), timeout: exitTimeouts.afterSIGKILL)
            }
        }
        guard !running.isEmpty else { return nil }
        return running.map { target in
            let pid = target.identity.pid
            let detail = target.status == .unverified
                ? "無法驗證程序狀態"
                : Self.signalError(signalResults[pid])
            return "PID \(pid) \(detail)"
        }.joined(separator: "、")
    }

    private func requestShutdown(_ strategy: ShutdownStrategy) -> Bool {
        switch strategy {
        case let .iosSimulator(udid):
            return (try? tools.simctl?.run(["shutdown", udid]).status) == 0
        case let .androidEmulator(port?):
            return runADB(["-s", "emulator-\(port)", "emu", "kill"])
        case let .adbServer(endpoint):
            return runADB(["kill-server"], endpoint: endpoint)
        case .androidEmulator(nil), .signals:
            return false
        }
    }

    private func runADB(_ arguments: [String], endpoint: String = "tcp:localhost:5037") -> Bool {
        var environment = ProcessInfo.processInfo.environment
        environment["ADB_SERVER_SOCKET"] = endpoint
        environment.removeValue(forKey: "ANDROID_ADB_SERVER_ADDRESS")
        environment.removeValue(forKey: "ANDROID_ADB_SERVER_PORT")
        return (try? tools.adb?.run(arguments, environment: environment).status) == 0
    }

    private func send(_ signal: Int32, to identities: [ProcessIdentity]) -> [Int32: Int32] {
        var results: [Int32: Int32] = [:]
        for identity in identities where identityStatus(identity) == .matched {
            results[identity.pid] = signalProcess(identity.pid, signal)
        }
        return results
    }

    private static func signalError(_ code: Int32?) -> String {
        guard let code, code != 0, code != ESRCH else { return "仍在執行" }
        switch code {
        case EPERM: return "權限不足"
        case EINVAL: return "無效訊號"
        default: return "訊號錯誤（errno \(code)）"
        }
    }

    private func waitForExit(
        _ identities: [ProcessIdentity], timeout: Duration
    ) async -> [(identity: ProcessIdentity, status: ProcessIdentityStatus)] {
        let deadline = ContinuousClock.now + timeout
        var pending = identities
        while true {
            let running = pending.map { (identity: $0, status: identityStatus($0)) }
                .filter { $0.status != .exitedOrReplaced }
            if running.isEmpty || ContinuousClock.now >= deadline { return running }
            pending = running.map(\.identity)
            try? await Task.sleep(for: .milliseconds(50))
        }
    }
}
