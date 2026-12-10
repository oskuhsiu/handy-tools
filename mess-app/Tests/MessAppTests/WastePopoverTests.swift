import Foundation
import XCTest
@testable import MessApp
@testable import MessCore

final class WastePopoverTests: XCTestCase {
    @MainActor
    func testClosingCancelsReadOnlyScanAndSuppressesItsResult() async throws {
        let source = ControlledScanner()
        let model = WastePopoverModel(scan: source.scan, terminate: source.terminate)
        defer { source.finishOutstandingWork() }

        model.refresh()
        let task = try XCTUnwrap(model.scanTask)
        try await waitUntil { source.scanCount == 1 }
        model.popoverDidClose()

        XCTAssertTrue(task.isCancelled)
        XCTAssertFalse(model.isBusy)
        source.finishScan(0, with: [item("Stale", pids: [101])])
        await task.value
        XCTAssertTrue(model.items.isEmpty)
        XCTAssertTrue(model.feedback.isEmpty)
    }

    @MainActor
    func testRefreshRestartsScanAndKeepsTheCurrentRequestBusy() async throws {
        let source = ControlledScanner()
        let model = WastePopoverModel(scan: source.scan, terminate: source.terminate)
        defer { source.finishOutstandingWork() }

        model.refresh()
        let replaced = try XCTUnwrap(model.scanTask)
        try await waitUntil { source.scanCount == 1 }
        model.refresh()
        let current = try XCTUnwrap(model.scanTask)
        try await waitUntil { source.scanCount == 2 }

        XCTAssertTrue(replaced.isCancelled)
        source.finishScan(0, with: [item("Stale", pids: [101])])
        await replaced.value
        XCTAssertTrue(model.isBusy)
        XCTAssertTrue(model.items.isEmpty)

        source.finishScan(1, with: [item("Fresh", pids: [102])])
        await current.value
        XCTAssertFalse(model.isBusy)
        XCTAssertEqual(model.items.map(\.name), ["Fresh"])
    }

    @MainActor
    func testReopeningDuringCleanupQueuesRefresh() async throws {
        try await verifyReopeningAfterUninterruptedCleanup(reopenDuringCleanup: true)
    }

    @MainActor
    func testReopeningAfterCleanupStartsFreshScan() async throws {
        try await verifyReopeningAfterUninterruptedCleanup(reopenDuringCleanup: false)
    }

    @MainActor
    private func verifyReopeningAfterUninterruptedCleanup(reopenDuringCleanup: Bool) async throws {
        let source = ControlledScanner()
        let model = WastePopoverModel(scan: source.scan, terminate: source.terminate)
        defer { source.finishOutstandingWork() }
        let selected = item("Idle", pids: [101])
        let active = item("Active", pids: [102], state: "R")

        model.refresh()
        let initial = try XCTUnwrap(model.scanTask)
        try await waitUntil { source.scanCount == 1 }
        source.finishScan(0, with: [selected, active])
        await initial.value
        model.toggleIdleSelection()
        XCTAssertEqual(model.selection, [selected.id])

        model.closeSelected()
        try await waitUntil { source.terminated == [selected.id] }
        model.popoverDidClose()
        if reopenDuringCleanup {
            model.refresh()
        }
        XCTAssertTrue(model.isClosing)
        XCTAssertNil(model.scanTask)

        source.finishTermination(with: [TerminationFailure(name: selected.name, message: "無法結束")])
        try await waitUntil { !model.isClosing }
        XCTAssertEqual(source.terminationWasCancelled, false)
        XCTAssertEqual(model.feedback, ["Idle · 關閉失敗：無法結束"])

        if !reopenDuringCleanup {
            XCTAssertNil(model.scanTask)
            XCTAssertEqual(source.scanCount, 1)
            model.refresh()
        }
        let refreshed = try XCTUnwrap(model.scanTask)
        try await waitUntil { source.scanCount == 2 }
        source.finishScan(1, with: [active])
        await refreshed.value
        XCTAssertFalse(model.isBusy)
        XCTAssertEqual(model.items.map(\.name), ["Active"])
        XCTAssertTrue(model.selection.isEmpty)
        XCTAssertEqual(model.feedback, ["Idle · 關閉失敗：無法結束"])
    }

    @MainActor
    func testPopoverLabelsAndScanFailureUseTraditionalChinese() async throws {
        XCTAssertEqual([
            PopoverText.scanning, PopoverText.closing, PopoverText.empty, PopoverText.selectIdle,
            PopoverText.clearSelection, PopoverText.refresh, PopoverText.closeSelected, PopoverText.quit
        ], [
            "整理列表中…", "關閉處理中…", "無偵測到項目", "選取待機",
            "清除選取", "重新整理", "關閉已勾選", "結束"
        ])
        XCTAssertEqual(item("CoreSimulator Services", pids: [101, 102]).displayDetail, "2 個程序")
        XCTAssertEqual(item("ADB Server", pids: [103], detail: "tcp:5037").displayDetail, "PID 103 · tcp:5037")

        let model = WastePopoverModel(
            scan: { throw NSError(domain: "Tests", code: 1, userInfo: [NSLocalizedDescriptionKey: "測試錯誤"]) },
            terminate: { _ in [] }
        )
        model.refresh()
        let task = try XCTUnwrap(model.scanTask)
        await task.value
        XCTAssertEqual(model.feedback, ["掃描失敗：測試錯誤"])
        XCTAssertFalse(model.isBusy)
    }

    func testPOSIXScanFailureUsesTraditionalChinese() {
        XCTAssertEqual(PopoverText.scanFailure(POSIXError(.EBADF)), "掃描失敗：系統錯誤（errno 9）")
    }

    @MainActor
    private func waitUntil(_ predicate: () -> Bool) async throws {
        let deadline = ContinuousClock.now + .seconds(3)
        while !predicate(), ContinuousClock.now < deadline {
            try await Task.sleep(for: .milliseconds(1))
        }
        _ = try XCTUnwrap(predicate() ? true : nil, "Timed out waiting for the popover state")
    }

    private func item(_ name: String, pids: [Int32], detail: String = "", state: String = "S") -> WasteItem {
        let members = pids.map {
            ProcessSample(pid: $0, ppid: 1, uid: 501, pcpu: 0, rssKiB: 1024, state: state, elapsed: "1:00", arguments: name)
        }
        return WasteItem(name: name, detail: detail, members: members)
    }
}

@MainActor
private final class ControlledScanner {
    private(set) var scanCount = 0
    private(set) var terminated: [WasteItem.ID] = []
    private(set) var terminationWasCancelled: Bool?

    private var scans: [Int: CheckedContinuation<[WasteItem], Never>] = [:]
    private var termination: CheckedContinuation<[TerminationFailure], Never>?

    func scan() async -> [WasteItem] {
        let index = scanCount
        scanCount += 1
        return await withCheckedContinuation { scans[index] = $0 }
    }

    func terminate(_ items: [WasteItem]) async -> [TerminationFailure] {
        terminated = items.map(\.id)
        let failures = await withCheckedContinuation { termination = $0 }
        terminationWasCancelled = Task.isCancelled
        return failures
    }

    func finishScan(_ index: Int, with items: [WasteItem]) {
        scans.removeValue(forKey: index)?.resume(returning: items)
    }

    func finishTermination(with failures: [TerminationFailure]) {
        termination?.resume(returning: failures)
        termination = nil
    }

    func finishOutstandingWork() {
        for continuation in scans.values {
            continuation.resume(returning: [])
        }
        scans.removeAll()
        finishTermination(with: [])
    }
}
