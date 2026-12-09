import Darwin
import os
import XCTest
@testable import MessCore

final class WasteScannerTests: XCTestCase {
    func testScanSortsByDescendingMemoryThenNameAndPID() async throws {
        let processes = [
            process(6_020, "watchman", bytes: 3_000),
            process(6_030, "adb", arguments: "adb -L tcp:5037 fork-server server", bytes: 500),
            process(6_010, "watchman", bytes: 3_000),
            process(6_040, "adb", arguments: "adb -L tcp:5038 fork-server server", bytes: 3_000)
        ]
        let scanner = WasteScanner(registry: DetectorRegistry(), tools: DeveloperTools(), inspect: { processes })
        let items = try await scanner.scan()
        XCTAssertEqual(items.map(\.memoryBytes), [3_000, 3_000, 3_000, 500])
        XCTAssertEqual(items.map { $0.members[0].pid }, [6_040, 6_010, 6_020, 6_030])
    }

    func testUninterruptibleIOWaitIsActive() {
        let waiting = process(6_001, "java", bytes: 100, state: "U+")
        XCTAssertEqual(ActivityState(members: [waiting]), .active)
        XCTAssertEqual(ActivityState(members: [waiting]).rawValue, "運作中")
    }

    func testBusyJVMCanExitMoreThanOneSecondAfterSIGTERM() async {
        let state = OSAllocatedUnfairLock(initialState: (exitTime: nil as ContinuousClock.Instant?, signals: [Int32]()))
        let scanner = WasteScanner(
            registry: DetectorRegistry(), tools: DeveloperTools(),
            identityStatus: { _ in
                state.withLock { $0.exitTime.map { $0 <= .now } == true ? .exitedOrReplaced : .matched }
            },
            signalProcess: { _, signal in
                state.withLock {
                    $0.signals.append(signal)
                    $0.exitTime = .now + .milliseconds(1_250)
                }
                return 0
            }
        )
        let member = process(6_021, "java", bytes: 100)
        let failures = await scanner.terminate([WasteItem(name: "Java · Demo", detail: "", members: [member])])

        XCTAssertTrue(failures.isEmpty, failures.map(\.message).joined(separator: ", "))
        XCTAssertEqual(state.withLock { $0.signals }, [SIGTERM])
    }

    func testGracefulEmulatorShutdownCanTakeMoreThanOneSecond() async {
        let state = OSAllocatedUnfairLock(initialState: (exitTime: nil as ContinuousClock.Instant?, signals: [Int32]()))
        let scanner = WasteScanner(
            registry: DetectorRegistry(), tools: DeveloperTools(adb: Command(executable: "/usr/bin/true")),
            identityStatus: { _ in
                state.withLock { state in
                    if let exitTime = state.exitTime {
                        return exitTime <= .now ? .exitedOrReplaced : .matched
                    }
                    state.exitTime = .now + .milliseconds(1_250)
                    return .matched
                }
            },
            signalProcess: { _, signal in
                state.withLock { $0.signals.append(signal) }
                return 0
            }
        )
        let member = process(6_022, "qemu-system-aarch64", bytes: 100)
        let item = WasteItem(name: "Android Emulator", detail: "", members: [member], shutdown: .androidEmulator(port: 5554))
        let failures = await scanner.terminate([item])

        XCTAssertTrue(failures.isEmpty, failures.map(\.message).joined(separator: ", "))
        XCTAssertTrue(state.withLock { $0.signals.isEmpty })
    }

    func testEmulatorCanFinishMoreThanOneSecondAfterSIGKILL() async {
        let state = OSAllocatedUnfairLock(initialState: (exitTime: nil as ContinuousClock.Instant?, signals: [Int32]()))
        let scanner = WasteScanner(
            registry: DetectorRegistry(), tools: DeveloperTools(),
            identityStatus: { _ in
                state.withLock { $0.exitTime.map { $0 <= .now } == true ? .exitedOrReplaced : .matched }
            },
            signalProcess: { _, signal in
                state.withLock {
                    $0.signals.append(signal)
                    if signal == SIGKILL { $0.exitTime = .now + .milliseconds(1_250) }
                }
                return 0
            },
            exitTimeouts: .init(afterSIGTERM: .zero)
        )
        let member = process(6_023, "qemu-system-aarch64", bytes: 100)
        let item = WasteItem(name: "Android Emulator", detail: "", members: [member], shutdown: .androidEmulator(port: nil))
        let failures = await scanner.terminate([item])

        XCTAssertTrue(failures.isEmpty, failures.map(\.message).joined(separator: ", "))
        XCTAssertEqual(state.withLock { $0.signals }, [SIGTERM, SIGKILL])
    }

    func testUnverifiedTargetsAreReportedAndNeverSignalled() async {
        let signals = OSAllocatedUnfairLock(initialState: [Int32]())
        let scanner = WasteScanner(
            registry: DetectorRegistry(), tools: DeveloperTools(),
            identityStatus: { _ in .unverified },
            signalProcess: { _, signal in
                signals.withLock { $0.append(signal) }
                return 0
            },
            exitTimeouts: .init(afterSIGTERM: .zero)
        )
        let target = process(6_001, "qemu-system-aarch64", bytes: 100)
        let item = WasteItem(name: "Android Emulator", detail: "", members: [target], shutdown: .androidEmulator(port: nil))
        let failures = await scanner.terminate([item])

        XCTAssertEqual(failures.map(\.message), ["PID 6001 無法驗證程序狀態"])
        XCTAssertTrue(signals.withLock { $0.isEmpty })
    }

    func testExitedZeroStartMemberDoesNotBlockVerifiedSibling() async {
        let failures = await terminateGroupWithZeroStartMember(status: .exitedOrReplaced)
        XCTAssertTrue(failures.isEmpty)
    }

    func testLivingZeroStartMemberIsReportedWhileVerifiedSiblingExits() async {
        let failures = await terminateGroupWithZeroStartMember(status: .unverified)
        XCTAssertEqual(failures.map(\.message), ["PID 6004 無法驗證程序狀態"])
    }

    private func terminateGroupWithZeroStartMember(status: ProcessIdentityStatus) async -> [TerminationFailure] {
        let signals = OSAllocatedUnfairLock(initialState: [Int32: [Int32]]())
        let scanner = WasteScanner(
            registry: DetectorRegistry(), tools: DeveloperTools(),
            identityStatus: { identity in
                if identity.startTime == 0 { return status }
                return signals.withLock { $0[identity.pid]?.contains(SIGTERM) == true ? .exitedOrReplaced : .matched }
            },
            signalProcess: { pid, signal in
                signals.withLock { $0[pid, default: []].append(signal) }
                return 0
            },
            exitTimeouts: .init(afterSIGTERM: .zero)
        )
        let members = [
            process(6_004, "netsimd", bytes: 100, startTime: 0),
            process(6_005, "qemu-system-aarch64", bytes: 100)
        ]
        let failures = await scanner.terminate([WasteItem(name: "Android Emulator", detail: "", members: members)])
        XCTAssertEqual(signals.withLock { $0 }, [6_005: [SIGTERM]])
        return failures
    }

    func testLosingVerificationAfterSIGTERMDoesNotConfirmExit() async {
        let signals = OSAllocatedUnfairLock(initialState: [Int32]())
        let scanner = WasteScanner(
            registry: DetectorRegistry(), tools: DeveloperTools(),
            identityStatus: { _ in signals.withLock { $0.isEmpty ? .matched : .unverified } },
            signalProcess: { _, signal in
                signals.withLock { $0.append(signal) }
                return 0
            },
            exitTimeouts: .init(afterSIGTERM: .zero)
        )
        let target = process(6_002, "watchman", bytes: 100)
        let failures = await scanner.terminate([WasteItem(name: "Watchman", detail: "", members: [target])])

        XCTAssertEqual(failures.map(\.message), ["PID 6002 無法驗證程序狀態"])
        XCTAssertEqual(signals.withLock { $0 }, [SIGTERM])
    }

    func testSuspendedProcessIsNotResumedIfSIGTERMWasSkipped() async {
        let lookups = OSAllocatedUnfairLock(initialState: 0)
        let signals = OSAllocatedUnfairLock(initialState: [Int32]())
        let scanner = WasteScanner(
            registry: DetectorRegistry(), tools: DeveloperTools(),
            identityStatus: { _ in
                lookups.withLock { count in
                    count += 1
                    return count == 1 ? .unverified : .matched
                }
            },
            signalProcess: { _, signal in
                signals.withLock { $0.append(signal) }
                return 0
            },
            exitTimeouts: .init(afterSIGTERM: .zero)
        )
        let target = process(6_003, "watchman", bytes: 100, state: "T")
        let failures = await scanner.terminate([WasteItem(name: "Watchman", detail: "", members: [target])])

        XCTAssertEqual(failures.map(\.message), ["PID 6003 仍在執行"])
        XCTAssertTrue(signals.withLock { $0.isEmpty })
    }

    func testSignalFailuresUseTraditionalChinese() async {
        let codes: [Int32: Int32] = [6_011: EPERM, 6_012: EINVAL, 6_013: EIO]
        let scanner = WasteScanner(
            registry: DetectorRegistry(), tools: DeveloperTools(),
            identityStatus: { _ in .matched },
            signalProcess: { pid, _ in codes[pid]! },
            exitTimeouts: .init(afterSIGTERM: .zero)
        )
        let members = codes.keys.sorted().map { process($0, "watchman", bytes: 100) }
        let failures = await scanner.terminate([WasteItem(name: "Watchman", detail: "", members: members)])

        XCTAssertEqual(failures.map(\.message), ["PID 6011 權限不足、PID 6012 無效訊號、PID 6013 訊號錯誤（errno \(EIO)）"])
    }
}

private func process(
    _ pid: Int32, _ executable: String, arguments: String? = nil, bytes: UInt64, state: String = "S", startTime: UInt64 = 1
) -> ProcessSample {
    ProcessSample(
        pid: pid, ppid: 1, uid: getuid(), pcpu: 0, rssKiB: 1, state: state, elapsed: "00:30",
        arguments: arguments ?? executable,
        identity: ProcessIdentity(pid: pid, startTime: startTime, executablePath: "/usr/local/bin/\(executable)"),
        memoryBytes: bytes, cpuPercentDelta: 0, diskIOBytesDelta: 0
    )
}
