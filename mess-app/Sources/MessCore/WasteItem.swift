import Darwin

public struct ProcessIdentity: Sendable, Hashable {
    public let pid: Int32
    public let startTime: UInt64
    public let executablePath: String

    public init(pid: Int32, startTime: UInt64 = 0, executablePath: String = "") {
        self.pid = pid
        self.startTime = startTime
        self.executablePath = executablePath
    }
}

public struct ProcessSample: Sendable {
    public let pid: Int32
    public let ppid: Int32
    public let uid: UInt32
    public let pcpu: Double
    public let rssKiB: UInt64
    public let state: String
    public let elapsed: String
    public let arguments: String
    public let argv: [String]
    public let identity: ProcessIdentity
    public let memoryBytes: UInt64
    public let cpuPercentDelta: Double?
    public let diskIOBytesDelta: UInt64?

    public init(
        pid: Int32, ppid: Int32, uid: UInt32, pcpu: Double, rssKiB: UInt64,
        state: String, elapsed: String, arguments: String, identity: ProcessIdentity? = nil,
        memoryBytes: UInt64? = nil, cpuPercentDelta: Double? = nil, diskIOBytesDelta: UInt64? = nil,
        argv: [String] = []
    ) {
        self.pid = pid
        self.ppid = ppid
        self.uid = uid
        self.pcpu = pcpu
        self.rssKiB = rssKiB
        self.state = state
        self.elapsed = elapsed
        self.arguments = arguments
        self.argv = argv
        self.identity = identity ?? ProcessIdentity(pid: pid)
        self.memoryBytes = memoryBytes ?? rssKiB * 1024
        self.cpuPercentDelta = cpuPercentDelta
        self.diskIOBytesDelta = diskIOBytesDelta
    }
}

public enum ActivityState: String, Sendable {
    case active = "運作中"
    case idle = "待機"
    case stopped = "停止"

    public init(members: [ProcessSample], hasActiveWorker: Bool = false, isForegroundBuild: Bool = false) {
        if members.allSatisfy({ $0.state.hasPrefix("T") || $0.state.hasPrefix("Z") }) {
            self = .stopped
        } else if hasActiveWorker || isForegroundBuild
            || members.contains(where: { $0.state.hasPrefix("R") || $0.state.hasPrefix("U") })
            || members.reduce(0, { $0 + ($1.cpuPercentDelta ?? 0) }) >= 1
            || members.reduce(0, { $0 + ($1.diskIOBytesDelta ?? 0) }) >= 65_536
            || members.filter({ $0.cpuPercentDelta == nil }).reduce(0, { $0 + $1.pcpu }) >= 2 {
            self = .active
        } else {
            self = .idle
        }
    }
}

public enum ShutdownStrategy: Sendable, Equatable {
    case signals
    case androidEmulator(port: Int?)
    case iosSimulator(udid: String)
    case adbServer(endpoint: String)
}

public struct WasteItem: Identifiable, Sendable {
    public let name: String
    public let detail: String
    public let members: [ProcessSample]
    public let shutdown: ShutdownStrategy
    public let activity: ActivityState
    public let memoryBytes: UInt64

    public var id: [ProcessIdentity] {
        members.map(\.identity).sorted { $0.pid < $1.pid }
    }

    public init(
        name: String, detail: String, members: [ProcessSample],
        shutdown: ShutdownStrategy = .signals, hasActiveWorker: Bool = false, isForegroundBuild: Bool = false
    ) {
        precondition(!members.isEmpty)
        self.name = name
        self.detail = detail
        self.members = members
        self.shutdown = shutdown
        self.activity = ActivityState(
            members: members, hasActiveWorker: hasActiveWorker, isForegroundBuild: isForegroundBuild
        )
        self.memoryBytes = members.reduce(0) { $0 + $1.memoryBytes }
    }
}
