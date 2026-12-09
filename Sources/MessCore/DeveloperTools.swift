import Darwin
import Dispatch
import Foundation

public struct Command: Sendable {
    public let executable: String
    public let arguments: [String]

    public init(executable: String, arguments: [String] = []) {
        self.executable = executable
        self.arguments = arguments
    }

    public func run(_ arguments: [String] = [], timeout: TimeInterval = 5) throws -> CommandResult {
        try run(arguments, environment: nil, timeout: timeout)
    }

    func run(
        _ arguments: [String], environment: [String: String]?, timeout: TimeInterval = 5
    ) throws -> CommandResult {
        precondition(timeout.isFinite && timeout > 0)
        try Task.checkCancellation()
        let deadline = ContinuousClock.now + .seconds(timeout)
        let pipes = [Pipe(), Pipe()]
        defer { withExtendedLifetime(pipes) {} }
        var descriptors = try pipes.map { pipe in
            let descriptor = pipe.fileHandleForReading.fileDescriptor
            if fcntl(descriptor, F_SETFL, O_NONBLOCK) == -1 {
                throw POSIXError(POSIXErrorCode(rawValue: errno) ?? .EIO)
            }
            return pollfd(fd: descriptor, events: Int16(POLLIN), revents: 0)
        }
        let pid = try spawn(arguments, environment: environment, pipes: pipes)
        var reaped = false
        defer { if !reaped { stopChild(pid) } }
        for pipe in pipes { try pipe.fileHandleForWriting.close() }

        var buffers = [Data(), Data()]
        var bytes = [UInt8](repeating: 0, count: 16_384)
        var childHasExited = false
        while true {
            try Task.checkCancellation()
            guard ContinuousClock.now < deadline else {
                throw CommandTimeout(pid: pid, seconds: timeout)
            }
            if !childHasExited {
                var exitInfo = siginfo_t()
                let result = waitid(P_PID, id_t(pid), &exitInfo, WEXITED | WNOHANG | WNOWAIT)
                if result == 0 {
                    childHasExited = exitInfo.si_pid == pid
                } else if result == -1, errno != EINTR {
                    let code = errno
                    reaped = code == ECHILD
                    throw POSIXError(POSIXErrorCode(rawValue: code) ?? .EIO)
                }
            }
            let ready = poll(&descriptors, nfds_t(descriptors.count), childHasExited ? 0 : 10)
            if ready == -1 {
                if errno == EINTR { continue }
                throw POSIXError(POSIXErrorCode(rawValue: errno) ?? .EIO)
            }
            if childHasExited, ready == 0 {
                var status: Int32 = 0
                var result: pid_t
                repeat {
                    result = waitpid(pid, &status, 0)
                } while result == -1 && errno == EINTR
                if result == -1 {
                    let code = errno
                    reaped = code == ECHILD
                    throw POSIXError(POSIXErrorCode(rawValue: code) ?? .EIO)
                }
                reaped = true
                let signal = status & 0x7f
                return CommandResult(
                    status: signal == 0 ? (status >> 8) & 0xff : signal,
                    output: buffers[0], error: buffers[1]
                )
            }
            for index in descriptors.indices where descriptors[index].revents != 0 {
                let count = read(descriptors[index].fd, &bytes, bytes.count)
                if count > 0 {
                    buffers[index].append(contentsOf: bytes.prefix(count))
                } else if count == 0 {
                    descriptors[index].fd = -1
                } else if errno != EAGAIN, errno != EINTR {
                    throw POSIXError(POSIXErrorCode(rawValue: errno) ?? .EIO)
                }
            }
        }
    }

    private func spawn(
        _ arguments: [String], environment: [String: String]?, pipes: [Pipe]
    ) throws -> Int32 {
        func check(_ result: Int32) throws {
            if result != 0 { throw POSIXError(POSIXErrorCode(rawValue: result) ?? .EIO) }
        }

        var actions: posix_spawn_file_actions_t?
        try check(posix_spawn_file_actions_init(&actions))
        defer { posix_spawn_file_actions_destroy(&actions) }
        var attributes: posix_spawnattr_t?
        try check(posix_spawnattr_init(&attributes))
        defer { posix_spawnattr_destroy(&attributes) }
        try check(posix_spawnattr_setflags(&attributes, Int16(POSIX_SPAWN_CLOEXEC_DEFAULT | POSIX_SPAWN_SETPGROUP)))
        try check(posix_spawnattr_setpgroup(&attributes, 0))
        try check(posix_spawn_file_actions_addopen(&actions, STDIN_FILENO, "/dev/null", O_RDONLY, 0))
        for (pipe, target) in zip(pipes, [STDOUT_FILENO, STDERR_FILENO]) {
            try check(posix_spawn_file_actions_adddup2(&actions, pipe.fileHandleForWriting.fileDescriptor, target))
        }

        let argv = ([executable] + self.arguments + arguments).map { strdup($0) }
        let env = (environment ?? ProcessInfo.processInfo.environment).map { strdup("\($0.key)=\($0.value)") }
        defer {
            argv.forEach { free($0) }
            env.forEach { free($0) }
        }
        guard !argv.contains(nil), !env.contains(nil) else { throw POSIXError(.ENOMEM) }
        var pid: Int32 = 0
        try check(posix_spawn(&pid, executable, &actions, &attributes, argv + [nil], env + [nil]))
        return pid
    }

    private func stopChild(_ pid: Int32) {
        if Darwin.kill(-pid, SIGTERM) == 0 || errno != ESRCH {
            let graceDeadline = ContinuousClock.now + .milliseconds(100)
            while ContinuousClock.now < graceDeadline { usleep(5_000) }
            Darwin.kill(-pid, SIGKILL)
        }
        guard !reapChild(pid, until: .now + .milliseconds(100)) else { return }
        DispatchQueue.global(qos: .utility).async {
            while waitpid(pid, nil, 0) == -1, errno == EINTR {}
        }
    }

    private func reapChild(_ pid: Int32, until deadline: ContinuousClock.Instant) -> Bool {
        repeat {
            let result = waitpid(pid, nil, WNOHANG)
            if result == pid || (result == -1 && errno != EINTR) { return true }
            if ContinuousClock.now >= deadline { break }
            usleep(5_000)
        } while true
        return false
    }
}

struct CommandTimeout: LocalizedError {
    let pid: Int32
    let seconds: TimeInterval

    var errorDescription: String? { "輔助指令在 \(seconds) 秒內未完成。" }
}

public struct CommandResult: Sendable {
    public let status: Int32
    public let output: Data
    public let error: Data

    public func checkedOutput() throws -> Data {
        guard status == 0 else { throw CommandFailure(status: status, error: error) }
        return output
    }
}

struct CommandFailure: LocalizedError {
    let status: Int32
    let error: Data

    var errorDescription: String? { "輔助指令執行失敗（狀態碼 \(status)）。" }
}

public struct SimulatorDevice: Decodable, Sendable {
    public let name: String
    public let udid: String
}

public struct DeveloperTools: Sendable {
    public let adb: Command?
    public let simctl: Command?

    public init(adb: Command? = nil, simctl: Command? = nil) {
        self.adb = adb
        self.simctl = simctl
    }

    public static func resolve() -> DeveloperTools {
        let environment = ProcessInfo.processInfo.environment
        let files = FileManager.default
        let sdkHomes = [environment["ANDROID_HOME"], environment["ANDROID_SDK_ROOT"]].compactMap { $0 }
            + [files.homeDirectoryForCurrentUser.appendingPathComponent("Library/Android/sdk").path]
        let adbPaths = sdkHomes.filter { !$0.isEmpty }.map { $0 + "/platform-tools/adb" }
            + (environment["PATH"] ?? "").split(separator: ":").map { $0 + "/adb" }
        let xcodes = ((try? files.contentsOfDirectory(atPath: "/Applications")) ?? []).sorted()
            .filter { $0.hasPrefix("Xcode") && $0.hasSuffix(".app") }
        let developerDirectories = [environment["DEVELOPER_DIR"]].compactMap { $0 }.filter { !$0.isEmpty }
            + ["/Applications/Xcode.app/Contents/Developer"]
            + xcodes.map { "/Applications/\($0)/Contents/Developer" }
        let simctlPath = developerDirectories.map { $0 + "/usr/bin/simctl" }.first(where: files.isExecutableFile)
        return DeveloperTools(
            adb: adbPaths.first(where: files.isExecutableFile).map { Command(executable: $0) },
            simctl: simctlPath.map { Command(executable: $0) }
                ?? Command(executable: "/usr/bin/xcrun", arguments: ["simctl"])
        )
    }

    public func bootedSimulators() -> [SimulatorDevice] {
        struct DeviceList: Decodable {
            let devices: [String: [SimulatorDevice]]
        }

        guard let data = try? simctl?.run(["list", "devices", "booted", "-j"], timeout: 3).checkedOutput(),
              let list = try? JSONDecoder().decode(DeviceList.self, from: data) else { return [] }
        return list.devices.keys.sorted().flatMap { list.devices[$0] ?? [] }
    }
}
