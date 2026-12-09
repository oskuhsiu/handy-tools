import AppKit
import MessCore
import SwiftUI

enum PopoverText {
    static let scanning = "整理列表中…"
    static let closing = "關閉處理中…"
    static let empty = "無偵測到項目"
    static let selectIdle = "選取待機"
    static let clearSelection = "清除選取"
    static let refresh = "重新整理"
    static let closeSelected = "關閉已勾選"
    static let quit = "結束"

    static func scanFailure(_ error: any Error) -> String {
        let failure = error as NSError
        if failure.domain == NSPOSIXErrorDomain {
            return "掃描失敗：系統錯誤（errno \(failure.code)）"
        }
        if let description = (error as? LocalizedError)?.errorDescription
            ?? failure.userInfo[NSLocalizedDescriptionKey] as? String {
            return "掃描失敗：\(description)"
        }
        return "掃描失敗：錯誤碼 \(failure.code)"
    }
}

@MainActor
final class WastePopoverModel: ObservableObject {
    @Published private(set) var items: [WasteItem] = []
    @Published var selection: Set<WasteItem.ID> = []
    @Published private(set) var scanTask: Task<Void, Never>?
    @Published private(set) var isClosing = false
    @Published private var scanError: String?
    @Published private var cleanupFeedback: [String] = []

    private var refreshPending = false
    private let scanItems: @MainActor () async throws -> [WasteItem]
    private let terminateItems: @MainActor ([WasteItem]) async -> [TerminationFailure]

    convenience init() {
        let scanner = WasteScanner()
        self.init(scan: { try await scanner.scan() }, terminate: { await scanner.terminate($0) })
    }

    init(
        scan: @escaping @MainActor () async throws -> [WasteItem],
        terminate: @escaping @MainActor ([WasteItem]) async -> [TerminationFailure]
    ) {
        scanItems = scan
        terminateItems = terminate
    }

    var isBusy: Bool {
        isClosing || scanTask != nil
    }

    var feedback: [String] {
        cleanupFeedback + (scanError.map { [$0] } ?? [])
    }

    var hasIdleItems: Bool {
        items.contains { $0.activity == .idle }
    }

    func toggleIdleSelection() {
        if selection.isEmpty {
            selection = Set(items.filter { $0.activity == .idle }.map(\.id))
        } else {
            selection.removeAll()
        }
    }

    func refresh() {
        selection.removeAll()
        refreshPending = true
        startPendingScan()
    }

    func popoverDidClose() {
        refreshPending = false
        scanTask?.cancel()
        scanTask = nil
    }

    func closeSelected() {
        guard !isBusy, !selection.isEmpty else { return }
        let selected = items.filter { selection.contains($0.id) }
        isClosing = true
        refreshPending = true
        selection.removeAll()
        scanError = nil
        cleanupFeedback.removeAll()
        Task {
            let failures = await terminateItems(selected)
            cleanupFeedback = failures.map { "\($0.name) · 關閉失敗：\($0.message)" }
            isClosing = false
            startPendingScan()
        }
    }

    private func startPendingScan() {
        guard refreshPending, !isClosing else { return }
        refreshPending = false
        scanTask?.cancel()
        scanError = nil
        scanTask = Task { [weak self, scanItems] in
            guard !Task.isCancelled else { return }
            do {
                let items = try await scanItems()
                guard !Task.isCancelled else { return }
                self?.items = items
            } catch {
                guard !Task.isCancelled else { return }
                self?.items = []
                self?.scanError = PopoverText.scanFailure(error)
            }
            self?.scanTask = nil
        }
    }
}

struct WastePopover: View {
    @ObservedObject var model: WastePopoverModel

    var body: some View {
        VStack(spacing: 0) {
            header
                .padding(12)
            Divider()
            if model.items.isEmpty {
                if model.isBusy || model.feedback.isEmpty {
                    Text(model.isBusy ? PopoverText.scanning : PopoverText.empty)
                        .foregroundStyle(.secondary)
                        .frame(maxWidth: .infinity, minHeight: 70)
                }
            } else {
                itemList
            }
            Divider()
            if !model.feedback.isEmpty {
                let message = model.feedback.joined(separator: "\n")
                Label(message, systemImage: "exclamationmark.circle")
                    .font(.caption)
                    .foregroundStyle(.red)
                    .lineLimit(3)
                    .help(message)
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .padding(.horizontal, 12)
                    .padding(.top, 8)
            }
            footer
                .padding(12)
        }
        .frame(width: 380)
        .fixedSize(horizontal: true, vertical: true)
    }

    private var header: some View {
        HStack(spacing: 8) {
            Text("MessApp")
                .font(.headline)
                .accessibilityAddTraits(.isHeader)
            if model.isBusy, !model.items.isEmpty {
                ProgressView()
                    .controlSize(.small)
                    .accessibilityLabel(model.isClosing ? PopoverText.closing : PopoverText.scanning)
            }
            Spacer()
            Button(model.selection.isEmpty ? PopoverText.selectIdle : PopoverText.clearSelection, action: model.toggleIdleSelection)
                .disabled(model.isBusy || (model.selection.isEmpty && !model.hasIdleItems))
            Button(action: model.refresh) {
                Label(PopoverText.refresh, systemImage: "arrow.clockwise")
                    .labelStyle(.iconOnly)
            }
            .help(PopoverText.refresh)
            .disabled(model.isBusy)
        }
        .controlSize(.small)
    }

    private var itemList: some View {
        ScrollView {
            LazyVStack(spacing: 0) {
                ForEach(model.items) { item in
                    row(for: item)
                    if item.id != model.items.last?.id {
                        Divider().padding(.horizontal, 12)
                    }
                }
            }
        }
        .frame(height: CGFloat(min(model.items.count, 6)) * 47)
        .disabled(model.isBusy)
    }

    private func row(for item: WasteItem) -> some View {
        let isChecked = Binding(
            get: { model.selection.contains(item.id) },
            set: { checked in
                if checked {
                    model.selection.insert(item.id)
                } else {
                    model.selection.remove(item.id)
                }
            }
        )

        return HStack(spacing: 8) {
            Toggle(isOn: isChecked) {
                VStack(alignment: .leading, spacing: 2) {
                    Text(item.name).fontWeight(.medium)
                    Text(item.displayDetail)
                        .font(.caption)
                        .foregroundStyle(.secondary)
                }
                .lineLimit(1)
                .help("\(item.name) · \(item.displayDetail)")
            }
            .toggleStyle(.checkbox)
            Spacer(minLength: 0)
            Text(item.displayMemory)
                .font(.caption.monospacedDigit())
                .fixedSize()
            activityBadge(item.activity)
        }
        .padding(.horizontal, 12)
        .frame(height: 46)
    }

    private func activityBadge(_ activity: ActivityState) -> some View {
        let tint: Color = switch activity {
        case .active: .green
        case .idle: .secondary
        case .stopped: .orange
        }

        return Text(activity.rawValue)
            .font(.caption2.weight(.medium))
            .fixedSize()
            .frame(minWidth: 44)
            .padding(.vertical, 3)
            .background(tint.opacity(0.16), in: Capsule())
    }

    private var footer: some View {
        HStack {
            Button(PopoverText.quit) { NSApp.terminate(nil) }
                .disabled(model.isClosing)
            Spacer()
            Button(PopoverText.closeSelected, role: .destructive, action: model.closeSelected)
                .disabled(model.selection.isEmpty || model.isBusy)
        }
        .controlSize(.small)
    }
}
