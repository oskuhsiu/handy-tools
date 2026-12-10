import AppKit
import Darwin
import MessCore
import SwiftUI

@main
struct MessApp {
    @MainActor
    static func main() {
        if CommandLine.arguments.dropFirst().contains("--scan") {
            Task {
                await printScan()
                Darwin.exit(EXIT_SUCCESS)
            }
            dispatchMain()
        }

        let application = NSApplication.shared
        NSApp.setActivationPolicy(.accessory)
        let delegate = MenuBarDelegate()
        application.delegate = delegate
        withExtendedLifetime(delegate) {
            application.run()
        }
    }

    @MainActor
    private static func printScan() async {
        do {
            let items = try await WasteScanner().scan()
            if items.isEmpty {
                print(PopoverText.empty)
            }
            for item in items {
                print("\(item.name)\t\(item.displayDetail)\t\(item.displayMemory)\t\(item.activity.rawValue)")
            }
        } catch {
            let message = PopoverText.scanFailure(error) + "\n"
            FileHandle.standardError.write(Data(message.utf8))
            Darwin.exit(EXIT_FAILURE)
        }
    }
}

@MainActor
private final class MenuBarDelegate: NSObject, NSApplicationDelegate, NSPopoverDelegate {
    private let popover = NSPopover()
    private let model = WastePopoverModel()
    private var statusItem: NSStatusItem?

    func applicationDidFinishLaunching(_ notification: Notification) {
        popover.behavior = .transient
        popover.delegate = self
        let content = WastePopover(model: model)
            .onGeometryChange(for: CGSize.self, of: { $0.size }) { [weak self] size in
                self?.popover.contentSize = size
            }
        popover.contentViewController = NSHostingController(rootView: content)

        let item = NSStatusBar.system.statusItem(withLength: NSStatusItem.squareLength)
        statusItem = item
        if let button = item.button {
            button.image = NSImage(systemSymbolName: "memorychip", accessibilityDescription: "MessApp")
            button.image?.isTemplate = true
            button.toolTip = "MessApp"
            button.target = self
            button.action = #selector(togglePopover(_:))
        }
    }

    @objc private func togglePopover(_ sender: NSStatusBarButton) {
        if popover.isShown {
            popover.performClose(sender)
        } else {
            model.refresh()
            popover.show(relativeTo: sender.bounds, of: sender, preferredEdge: .minY)
            NSApp.activate()
        }
    }

    func popoverDidClose(_ notification: Notification) {
        if !popover.isShown {
            model.popoverDidClose()
        }
    }
}

extension WasteItem {
    var displayDetail: String {
        let identity = members.count == 1 ? "PID \(members[0].pid)" : "\(members.count) 個程序"
        return detail.isEmpty ? identity : "\(identity) · \(detail)"
    }

    @MainActor
    private static let memoryFormatter: ByteCountFormatter = {
        let formatter = ByteCountFormatter()
        formatter.allowedUnits = [.useMB, .useGB]
        formatter.allowsNonnumericFormatting = false
        formatter.countStyle = .file
        return formatter
    }()

    @MainActor
    var displayMemory: String {
        Self.memoryFormatter.string(fromByteCount: Int64(clamping: memoryBytes))
    }
}
