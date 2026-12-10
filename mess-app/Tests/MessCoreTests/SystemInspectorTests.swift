import Darwin
import Foundation
import XCTest
@testable import MessCore

final class SystemInspectorTests: XCTestCase, @unchecked Sendable {
    func testPSParsingKeepsSpacedArgumentsAndFiltersOwner() throws {
        let output = """
          101  1  501  0.7  3200  S  00:18 /Applications/Android Studio.app/Contents/MacOS/studio --project /tmp/Some Project
          102  1    0  0.0  1200  S  13:50 /usr/bin/java
          103  1  501  0.0  1200  S  00:02 /tmp/MessApp --scan
          104  1  501  0.0  invalid  S  00:02 /usr/bin/java
        """
        let processes = SystemInspector.parsePS(output, uid: 501, excludingPID: 103)
        XCTAssertEqual(processes.count, 1)
        let process = try XCTUnwrap(processes.first)
        XCTAssertEqual(process.pid, 101)
        XCTAssertEqual(process.ppid, 1)
        XCTAssertEqual(process.pcpu, 0.7)
        XCTAssertEqual(process.memoryBytes, 3_276_800)
        XCTAssertEqual(process.state, "S")
        XCTAssertEqual(process.elapsed, "00:18")
        XCTAssertEqual(process.arguments, "/Applications/Android Studio.app/Contents/MacOS/studio --project /tmp/Some Project")
    }

    func testProcArgsPreserveSpacesAndEmptyArgumentsWithoutReadingEnvironment() {
        let executable = Array("/bin/node".utf8) + [UInt8](repeating: 0, count: 7)
        let header = withUnsafeBytes(of: CInt(4), Array.init)
        let arguments = Array("node\0/work/My Project/node_modules/.bin/vite\0\0--watch\0".utf8)
        let data = header + executable + arguments + Array("TOKEN=placeholder\0".utf8)
        XCTAssertEqual(SystemInspector.parseProcArgs(data[...]), ["node", "/work/My Project/node_modules/.bin/vite", "", "--watch"])
        XCTAssertTrue(SystemInspector.parseProcArgs((header + executable + arguments.dropLast())[...]).isEmpty)

        let emptyTitleHeader = withUnsafeBytes(of: CInt(2), Array.init)
        let emptyTitle = emptyTitleHeader + executable + Array("\0--watch\0TOKEN=placeholder\0".utf8)
        XCTAssertEqual(SystemInspector.parseProcArgs(emptyTitle[...]), ["", "--watch"])
    }

    func testProcArgsFromCurrentProcessMatchCommandLine() {
        XCTAssertEqual(SystemInspector.arguments(for: getpid()), CommandLine.arguments)
    }

    func testCPUDeltaConvertsMachTimeAndRejectsReusedPID() {
        let initial = usage(start: 11, user: 50_000, system: 20_000, read: 10, written: 20, wall: 1_000_000_000)
        let next = usage(start: 11, user: 80_000, system: 50_000, read: 30_010, written: 35_556, wall: 1_250_000_000)
        let recycled = usage(start: 12, user: 80_000, system: 50_000, read: 30_010, written: 35_556, wall: 1_250_000_000)
        XCTAssertEqual(SystemInspector.cpuPercentDelta(from: initial, to: next, timebaseNumerator: 125, timebaseDenominator: 3), 1)
        XCTAssertEqual(SystemInspector.diskIOBytesDelta(from: initial, to: next), 65_536)
        XCTAssertNil(SystemInspector.cpuPercentDelta(from: initial, to: recycled, timebaseNumerator: 125, timebaseDenominator: 3))
        XCTAssertNil(SystemInspector.diskIOBytesDelta(from: initial, to: recycled))
        XCTAssertNil(SystemInspector.cpuPercentDelta(from: next, to: initial, timebaseNumerator: 125, timebaseDenominator: 3))
    }

    func testActivityUsesGroupThresholdsAndWorkerActivity() {
        XCTAssertEqual(ActivityState(members: [sample(2, state: "T", cpu: 4), sample(3, state: "Z+")]), .stopped)
        XCTAssertEqual(ActivityState(members: [sample(2, state: "R+")]), .active)
        XCTAssertEqual(ActivityState(members: [sample(2, cpu: 0.5), sample(3, cpu: 0.5)]), .active)
        XCTAssertEqual(ActivityState(members: [sample(2, disk: 32_768), sample(3, disk: 32_768)]), .active)
        XCTAssertEqual(ActivityState(members: [sample(2, pcpu: 1), sample(3, pcpu: 1)]), .active)
        XCTAssertEqual(ActivityState(members: [sample(2, pcpu: 7, cpu: 0.99, disk: 65_535)]), .idle)
        XCTAssertEqual(ActivityState(members: [sample(2, state: "T"), sample(3)]), .idle)
        XCTAssertEqual(ActivityState(members: [sample(2)], hasActiveWorker: true), .active)
        XCTAssertEqual([ActivityState.active.rawValue, ActivityState.idle.rawValue, ActivityState.stopped.rawValue], ["運作中", "待機", "停止"])
    }

    func testExitTeardownConfirmsExitWithoutPathOrUsage() {
        let identity = ProcessIdentity(pid: 1234, startTime: 42, executablePath: "/bin/java")
        var info = proc_bsdinfo()
        info.pbi_uid = getuid()
        info.pbi_status = UInt32(SRUN)
        info.pbi_flags = UInt32(PROC_FLAG_INEXIT)

        XCTAssertEqual(
            SystemInspector.status(of: identity, info: info, executablePath: "", startTime: 0), .exitedOrReplaced
        )
        info.pbi_flags = 0
        XCTAssertEqual(
            SystemInspector.status(of: identity, info: info, executablePath: "", startTime: 0), .unverified
        )
        XCTAssertEqual(
            SystemInspector.status(of: identity, info: nil, executablePath: "", startTime: 0), .unverified
        )
    }

    func testTerminationOnlySignalsTheMatchingChild() async throws {
        try await checkChildTermination(stopped: false)
    }

    func testTerminationContinuesSuspendedChild() async throws {
        try await checkChildTermination(stopped: true)
    }

    private func checkChildTermination(stopped: Bool) async throws {
        func checkSpawn(_ code: Int32) throws {
            if code != 0 { throw POSIXError(POSIXErrorCode(rawValue: code) ?? .EIO) }
        }

        var attributes: posix_spawnattr_t?
        try checkSpawn(posix_spawnattr_init(&attributes))
        defer { posix_spawnattr_destroy(&attributes) }
        var mask: sigset_t = 0
        var defaults: sigset_t = 0
        sigaddset(&defaults, SIGTERM)
        try checkSpawn(posix_spawnattr_setsigmask(&attributes, &mask))
        try checkSpawn(posix_spawnattr_setsigdefault(&attributes, &defaults))
        try checkSpawn(posix_spawnattr_setflags(&attributes, Int16(POSIX_SPAWN_SETSIGMASK | POSIX_SPAWN_SETSIGDEF)))

        var pid: pid_t = 0
        try checkSpawn("/bin/sleep".withCString { executable in
            "30".withCString { duration in
                let arguments = [UnsafeMutablePointer(mutating: executable), UnsafeMutablePointer(mutating: duration), nil]
                return posix_spawn(&pid, executable, nil, &attributes, arguments, [nil])
            }
        })
        var reaped = false
        defer {
            if !reaped {
                Darwin.kill(pid, SIGKILL)
                do {
                    _ = try Self.waitForChild(pid, reaped: &reaped)
                } catch {
                    XCTFail("Could not reap the owned test child: \(error)")
                }
            }
        }
        let identity = try XCTUnwrap(SystemInspector.identity(for: pid))
        XCTAssertNotEqual(identity.startTime, 0)
        XCTAssertEqual(SystemInspector.status(of: identity), .matched)
        XCTAssertTrue(SystemInspector.matches(ProcessIdentity(pid: pid, startTime: identity.startTime)))
        let wrongPath = ProcessIdentity(pid: pid, startTime: identity.startTime, executablePath: "/wrong/path")
        XCTAssertEqual(SystemInspector.status(of: wrongPath), .exitedOrReplaced)
        XCTAssertFalse(SystemInspector.matches(ProcessIdentity(pid: getpid(), executablePath: identity.executablePath)))

        let scanner = WasteScanner(tools: DeveloperTools())
        let pathOnly = ProcessIdentity(pid: pid, startTime: 0, executablePath: identity.executablePath)
        XCTAssertEqual(SystemInspector.status(of: pathOnly), .unverified)
        XCTAssertFalse(SystemInspector.matches(pathOnly))
        let pathOnlyItem = WasteItem(name: "Test child", detail: "", members: [sample(pid, identity: pathOnly)])
        let pathOnlyScanner = WasteScanner(
            registry: DetectorRegistry(), tools: DeveloperTools(), exitTimeouts: .init(afterSIGTERM: .milliseconds(50))
        )
        let pathOnlyFailures = await pathOnlyScanner.terminate([pathOnlyItem])
        XCTAssertEqual(pathOnlyFailures.count, 1)
        XCTAssertEqual(pathOnlyFailures.first?.name, pathOnlyItem.name)
        guard SystemInspector.matches(identity) else {
            XCTFail("The owned test child exited after an unverified identity was submitted")
            return
        }

        let stale = ProcessIdentity(pid: pid, startTime: identity.startTime + 1, executablePath: identity.executablePath)
        XCTAssertEqual(SystemInspector.status(of: stale), .exitedOrReplaced)
        let staleItem = WasteItem(name: "Test child", detail: "", members: [sample(pid, identity: stale)])
        _ = await scanner.terminate([staleItem])
        XCTAssertTrue(SystemInspector.matches(identity))

        if stopped {
            guard SystemInspector.matches(identity), Darwin.kill(pid, SIGSTOP) == 0 else {
                XCTFail("Could not suspend the owned test child")
                return
            }
            let status = try Self.waitForChild(pid, reaped: &reaped, options: WUNTRACED)
            XCTAssertEqual(status, (SIGSTOP << 8) | 0x7f)
            guard !reaped else { return }
        }
        let item = WasteItem(
            name: "Test child", detail: "", members: [sample(pid, state: stopped ? "T" : "S", identity: identity)]
        )
        async let failures = scanner.terminate([item])
        let childPID = pid
        let exit: (status: Result<Int32, any Error>, reaped: Bool) = await withCheckedContinuation { continuation in
            DispatchQueue.global(qos: .utility).async {
                var reaped = false
                let status = Result { try Self.waitForChild(childPID, reaped: &reaped) }
                continuation.resume(returning: (status, reaped))
            }
        }
        reaped = exit.reaped
        let terminationFailures = await failures
        XCTAssertTrue(terminationFailures.isEmpty, terminationFailures.map(\.message).joined(separator: ", "))
        let status = try exit.status.get()
        XCTAssertEqual(status & 0x7f, SIGTERM)
        XCTAssertEqual(SystemInspector.status(of: identity), .exitedOrReplaced)
    }

    private static func waitForChild(_ pid: pid_t, reaped: inout Bool, options: Int32 = 0) throws -> Int32 {
        let deadline = ContinuousClock.now + .seconds(2)
        repeat {
            var status: Int32 = 0
            let result = waitpid(pid, &status, WNOHANG | options)
            if result == pid {
                reaped = status & 0x7f != 0x7f
                return status
            }
            if result == -1, errno != EINTR {
                let code = errno
                reaped = code == ECHILD
                throw POSIXError(POSIXErrorCode(rawValue: code) ?? .EIO)
            }
            usleep(5_000)
        } while ContinuousClock.now < deadline
        throw POSIXError(.ETIMEDOUT)
    }

    private func usage(
        start: UInt64, user: UInt64, system: UInt64, read: UInt64, written: UInt64, wall: UInt64
    ) -> SystemInspector.UsageSnapshot {
        SystemInspector.UsageSnapshot(
            startTime: start, memoryBytes: 1024, userTime: user, systemTime: system,
            diskBytesRead: read, diskBytesWritten: written, wallNanoseconds: wall
        )
    }

    private func sample(
        _ pid: Int32, state: String = "S", pcpu: Double = 0, cpu: Double? = nil, disk: UInt64? = nil,
        identity: ProcessIdentity? = nil
    ) -> ProcessSample {
        ProcessSample(
            pid: pid, ppid: 1, uid: getuid(), pcpu: pcpu, rssKiB: 1, state: state, elapsed: "00:03",
            arguments: "/bin/sleep 30", identity: identity, cpuPercentDelta: cpu, diskIOBytesDelta: disk
        )
    }
}
