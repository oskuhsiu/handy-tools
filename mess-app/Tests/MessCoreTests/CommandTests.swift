import Darwin
import Foundation
import XCTest
@testable import MessCore

final class CommandTests: XCTestCase {
    func testTimedOutHelpersAreReaped() throws {
        let commands = [
            Command(executable: "/bin/sleep", arguments: ["10"]),
            Command(executable: "/bin/sh", arguments: ["-c", "trap '' TERM; exec /bin/sleep 10"])
        ]
        for command in commands {
            let start = ContinuousClock.now
            let timeout = try requireTimeout(command, after: 0.2)
            XCTAssertLessThan(start.duration(to: .now), .seconds(2))
            XCTAssertEqual(timeout.seconds, 0.2)
            let result = Darwin.kill(timeout.pid, 0)
            let code = errno
            XCTAssertEqual(result, -1)
            XCTAssertEqual(code, ESRCH)
        }
    }

    func testTimeoutReapsGroupAfterLeaderExitsOnTerm() throws {
        let files = FileManager.default
        let package = URL(fileURLWithPath: #filePath)
            .deletingLastPathComponent().deletingLastPathComponent().deletingLastPathComponent()
        let directory = package.appendingPathComponent(".build/command-test-\(UUID().uuidString)")
        try files.createDirectory(at: directory, withIntermediateDirectories: true)
        defer { try? files.removeItem(at: directory) }

        let started = directory.appendingPathComponent("started")
        let delayed = directory.appendingPathComponent("delayed")
        let writer = """
        trap '' TERM
        printf started > "$1"
        /bin/sleep 0.8
        printf survived > "$2"
        """
        let wrapper = """
        /bin/sh -c "$1" sh "$2" "$3" &
        wait
        """
        let leader = """
        trap 'exit 0' TERM
        /bin/sh -c "$1" sh "$2" "$3" "$4" &
        wait
        """
        let command = Command(
            executable: "/bin/sh",
            arguments: ["-c", leader, "sh", wrapper, writer, started.path, delayed.path]
        )

        let timeout = try requireTimeout(command, after: 0.3)
        let result = Darwin.kill(timeout.pid, 0)
        let code = errno
        XCTAssertEqual(result, -1)
        XCTAssertEqual(code, ESRCH)
        XCTAssertTrue(files.fileExists(atPath: started.path))
        Thread.sleep(forTimeInterval: 0.85)
        XCTAssertFalse(files.fileExists(atPath: delayed.path))
    }

    func testDrainsBothHelperStreamsAndPreservesExitStatus() throws {
        let command = Command(
            executable: "/bin/sh",
            arguments: ["-c", "/usr/bin/head -c 131072 /dev/zero >&2; /usr/bin/head -c 131072 /dev/zero; exit 7"]
        )
        let result = try command.run()
        XCTAssertEqual(result.status, 7)
        XCTAssertEqual(result.output.count, 131_072)
        XCTAssertEqual(result.error.count, 131_072)
    }

    func testFailedHelperReportsChineseSummaryWithoutDisplayingStderr() {
        let stderr = Data("helper failed\n".utf8)
        let result = CommandResult(status: 7, output: Data(), error: stderr)
        XCTAssertThrowsError(try result.checkedOutput()) { error in
            XCTAssertEqual(error.localizedDescription, "輔助指令執行失敗（狀態碼 7）。")
            XCTAssertEqual((error as? CommandFailure)?.error, stderr)
        }
    }

    private func requireTimeout(_ command: Command, after seconds: TimeInterval) throws -> CommandTimeout {
        var timeout: CommandTimeout?
        XCTAssertThrowsError(try command.run(timeout: seconds)) { timeout = $0 as? CommandTimeout }
        return try XCTUnwrap(timeout)
    }
}
