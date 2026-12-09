import Darwin
import Foundation

public protocol WasteDetector: Sendable {
    func detect(in snapshot: ProcessSnapshot, using tools: DeveloperTools) -> [WasteItem]
}

public struct ProcessSnapshot: Sendable {
    public let processes: [ProcessSample]
    private let byPID: [Int32: ProcessSample]
    private let children: [Int32: [ProcessSample]]

    public init(processes: [ProcessSample]) {
        let allowed = processes.filter { !ProcessProtection.excludes($0) }
        self.processes = allowed
        self.byPID = Dictionary(uniqueKeysWithValues: allowed.map { ($0.pid, $0) })
        self.children = Dictionary(grouping: allowed, by: \.ppid)
    }

    public func process(withPID pid: Int32) -> ProcessSample? {
        byPID[pid]
    }

    public func subtree(rootedAt pid: Int32) -> [ProcessSample] {
        guard let root = byPID[pid] else { return [] }
        var pending = [root]
        var visited = Set<Int32>()
        var members: [ProcessSample] = []

        while let process = pending.popLast() {
            guard visited.insert(process.pid).inserted else { continue }
            members.append(process)
            pending.append(contentsOf: (children[process.pid] ?? []).reversed())
        }
        return members
    }
}

public struct DetectorRegistry: Sendable {
    private let detectors: [any WasteDetector]

    public init(detectors: [any WasteDetector] = [
        AndroidEmulatorDetector(),
        IOSSimulatorDetector(),
        JVMDevDetector(),
        ADBServerDetector(),
        DevToolsDetector()
    ]) {
        self.detectors = detectors
    }

    public func detect(in snapshot: ProcessSnapshot, using tools: DeveloperTools) -> [WasteItem] {
        var claimed = Set<Int32>()
        var items: [WasteItem] = []
        var available = snapshot

        for detector in detectors {
            if Task.isCancelled { break }
            for item in detector.detect(in: available, using: tools) {
                var members = Set<Int32>()
                let canClaim = item.members.allSatisfy { member in
                    available.process(withPID: member.pid)?.identity == member.identity
                        && !claimed.contains(member.pid)
                        && members.insert(member.pid).inserted
                }
                if canClaim {
                    claimed.formUnion(members)
                    items.append(item)
                }
            }
            available = ProcessSnapshot(processes: available.processes.filter { !claimed.contains($0.pid) })
        }
        return items
    }
}

enum ProcessProtection {
    private static let applications = [
        "android studio", "intellij", "pycharm", "webstorm", "goland", "clion",
        "rider", "datagrip", "fleet", "visual studio code", "cursor", "antigravity",
        "zed", "herdr", "terminal", "iterm", "ghostty", "warp"
    ]

    private static let executables: Set<String> = [
        "messapp", "studio", "studio64", "idea", "idea64", "pycharm", "webstorm", "goland",
        "clion", "rider", "datagrip", "fleet", "xcode", "code", "cursor", "antigravity", "zed",
        "herdr", "terminal", "iterm2", "ghostty", "warp", "warpterminal", "tmux", "screen",
        "zellij", "codex", "claude"
    ]

    static func excludes(_ process: ProcessSample) -> Bool {
        guard process.pid > 1, process.pid != getpid(), process.uid == getuid() else { return true }
        let arguments = process.arguments.lowercased()
        let tokens = process.argv.isEmpty
            ? arguments.split(whereSeparator: \.isWhitespace).map(String.init)
            : process.argv.map { $0.lowercased() }
        let path = process.identity.executablePath.lowercased()
        let launchPath = tokens.first ?? ""
        let executable = ((path.isEmpty ? launchPath : path) as NSString).lastPathComponent
        let invoked = (launchPath as NSString).lastPathComponent
        if executables.contains(executable) || executables.contains(invoked)
            || executable.hasPrefix("codex-") || executable.hasPrefix("claude-")
            || executable.hasPrefix("node_repl") || invoked.hasPrefix("node_repl")
            || arguments.hasPrefix("visual studio code ") || arguments.hasPrefix("android studio ") {
            return true
        }
        if executable == "java" {
            if JVMDevDetector.entryPoint(for: process)?.isIDEMain == true
                || (process.argv.isEmpty && tokens.contains(where: JVMDevDetector.EntryPoint.isIDEClassName)) {
                return true
            }
            if isBundledJDKPath(path) { return false }
        }
        if path.split(separator: "/").contains(where: isProtectedBundle)
            || (path.isEmpty && arguments.range(of: "/contents/").map {
                isProtectedBundle(arguments[..<$0.lowerBound].split(separator: "/").last ?? "")
            } == true) {
            return true
        }
        return (["node", "nodejs"].contains(executable) || ["node", "nodejs"].contains(invoked))
            && DevToolsDetector.javaScriptServerName(for: process) == nil
    }

    static func isBundledJDKPath(_ path: String) -> Bool {
        path.contains(".app/contents/jbr/") || path.contains(".app/contents/jre/")
    }

    private static func isProtectedBundle(_ component: Substring) -> Bool {
        guard component.hasSuffix(".app") else { return false }
        let name = component.dropLast(4)
        return applications.contains { name == $0 || name.hasPrefix($0 + " ") || name.hasPrefix($0 + "-") }
    }
}
