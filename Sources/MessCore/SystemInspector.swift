import Darwin
import Dispatch
import Foundation

enum ProcessIdentityStatus: Sendable, Equatable {
    case matched
    case exitedOrReplaced
    case unverified
}

public struct SystemInspector: Sendable {
    struct UsageSnapshot: Sendable {
        let startTime: UInt64
        let memoryBytes: UInt64
        let userTime: UInt64
        let systemTime: UInt64
        let diskBytesRead: UInt64
        let diskBytesWritten: UInt64
        let wallNanoseconds: UInt64
    }

    public init() {}

    public func inspect() async throws -> [ProcessSample] {
        let task = Task.detached(priority: .utility) { () async throws -> [ProcessSample] in
            try Task.checkCancellation()
            let captureStart = mach_absolute_time()
            let ps = try Command(executable: "/bin/ps").run([
                "-ww", "-axo", "pid=,ppid=,uid=,pcpu=,rss=,state=,etime=,args="
            ]).checkedOutput()
            let processes = Self.parsePS(String(decoding: ps, as: UTF8.self), uid: getuid(), excludingPID: getpid())
            let initial = processes.map { process in
                (process, Self.usage(for: process.pid), Self.executablePath(for: process.pid))
            }
            try await Task.sleep(for: .milliseconds(250))

            var timebase = mach_timebase_info_data_t()
            mach_timebase_info(&timebase)

            return try initial.compactMap { process, firstUsage, firstPath in
                try Task.checkCancellation()
                let argv = Self.arguments(for: process.pid)
                let path = Self.executablePath(for: process.pid)
                let usage = Self.usage(for: process.pid)
                if let usage, usage.startTime > captureStart {
                    return nil
                }
                if let firstUsage, let usage, firstUsage.startTime != usage.startTime {
                    return nil
                }
                if !firstPath.isEmpty, !path.isEmpty, firstPath != path {
                    return nil
                }
                if usage == nil, path.isEmpty, Self.processInfo(for: process.pid) == nil {
                    return nil
                }

                let identity = ProcessIdentity(pid: process.pid, startTime: usage?.startTime ?? 0, executablePath: path)
                var cpuDelta: Double?
                var diskDelta: UInt64?
                if let firstUsage, let usage {
                    cpuDelta = Self.cpuPercentDelta(
                        from: firstUsage, to: usage,
                        timebaseNumerator: timebase.numer, timebaseDenominator: timebase.denom
                    )
                    diskDelta = Self.diskIOBytesDelta(from: firstUsage, to: usage)
                }

                return ProcessSample(
                    pid: process.pid, ppid: process.ppid, uid: process.uid, pcpu: process.pcpu,
                    rssKiB: process.rssKiB, state: process.state, elapsed: process.elapsed, arguments: process.arguments,
                    identity: identity, memoryBytes: usage?.memoryBytes, cpuPercentDelta: cpuDelta,
                    diskIOBytesDelta: diskDelta, argv: argv
                )
            }
        }
        return try await withTaskCancellationHandler {
            try await task.value
        } onCancel: {
            task.cancel()
        }
    }

    static func parsePS(_ output: String, uid: UInt32, excludingPID: Int32) -> [ProcessSample] {
        output.split(whereSeparator: \.isNewline).compactMap { line in
            let columns = line.split(maxSplits: 7, whereSeparator: \.isWhitespace)
            guard columns.count == 8,
                  let pid = Int32(columns[0]), pid > 1, pid != excludingPID,
                  let parent = Int32(columns[1]),
                  let owner = UInt32(columns[2]), owner == uid,
                  let cpu = Double(columns[3]), cpu.isFinite,
                  let rss = UInt64(columns[4]) else { return nil }

            return ProcessSample(
                pid: pid, ppid: parent, uid: owner, pcpu: cpu, rssKiB: rss,
                state: String(columns[5]), elapsed: String(columns[6]), arguments: String(columns[7])
            )
        }
    }

    static func cpuPercentDelta(
        from first: UsageSnapshot, to second: UsageSnapshot,
        timebaseNumerator: UInt32, timebaseDenominator: UInt32
    ) -> Double? {
        guard first.startTime != 0, first.startTime == second.startTime,
              second.wallNanoseconds > first.wallNanoseconds,
              second.userTime >= first.userTime, second.systemTime >= first.systemTime,
              timebaseNumerator > 0, timebaseDenominator > 0 else { return nil }

        let ticks = Double(second.userTime - first.userTime) + Double(second.systemTime - first.systemTime)
        let cpuNanoseconds = ticks * Double(timebaseNumerator) / Double(timebaseDenominator)
        return cpuNanoseconds / Double(second.wallNanoseconds - first.wallNanoseconds) * 100
    }

    static func diskIOBytesDelta(from first: UsageSnapshot, to second: UsageSnapshot) -> UInt64? {
        guard first.startTime != 0, first.startTime == second.startTime,
              second.diskBytesRead >= first.diskBytesRead,
              second.diskBytesWritten >= first.diskBytesWritten else { return nil }

        return (second.diskBytesRead - first.diskBytesRead) + (second.diskBytesWritten - first.diskBytesWritten)
    }

    public static func identity(for pid: Int32) -> ProcessIdentity? {
        guard pid > 1, pid != getpid(), let info = processInfo(for: pid),
              info.pbi_uid == getuid(), !isExiting(info) else { return nil }

        let path = executablePath(for: pid)
        guard let startTime = usage(for: pid)?.startTime, startTime != 0 else { return nil }
        return ProcessIdentity(pid: pid, startTime: startTime, executablePath: path)
    }

    public static func matches(_ identity: ProcessIdentity) -> Bool {
        status(of: identity) == .matched
    }

    static func status(of identity: ProcessIdentity) -> ProcessIdentityStatus {
        let pid = identity.pid
        guard pid > 1, pid != getpid() else { return .unverified }
        if Darwin.kill(pid, 0) == -1, errno == ESRCH { return .exitedOrReplaced }

        return status(
            of: identity, info: processInfo(for: pid),
            executablePath: executablePath(for: pid), startTime: usage(for: pid)?.startTime ?? 0
        )
    }

    static func status(
        of identity: ProcessIdentity, info: proc_bsdinfo?,
        executablePath: @autoclosure () -> String, startTime: @autoclosure () -> UInt64
    ) -> ProcessIdentityStatus {
        if let info, info.pbi_uid != getuid() || isExiting(info) {
            return .exitedOrReplaced
        }

        let path = identity.executablePath.isEmpty ? "" : executablePath()
        if !path.isEmpty, path != identity.executablePath { return .exitedOrReplaced }

        let observedStartTime = startTime()
        if observedStartTime != 0, identity.startTime != 0, observedStartTime != identity.startTime {
            return .exitedOrReplaced
        }

        guard info != nil, observedStartTime != 0, identity.startTime != 0,
              identity.executablePath.isEmpty || !path.isEmpty else { return .unverified }
        return .matched
    }

    private static func isExiting(_ info: proc_bsdinfo) -> Bool {
        info.pbi_status == UInt32(SZOMB) || (info.pbi_flags & UInt32(PROC_FLAG_INEXIT)) != 0
    }

    static func arguments(for pid: Int32) -> [String] {
        guard processInfo(for: pid)?.pbi_uid == getuid() else { return [] }
        var name = [CTL_KERN, KERN_PROCARGS2, pid]
        var size = 0
        guard sysctl(&name, 3, nil, &size, nil, 0) == 0, size > MemoryLayout<CInt>.size else { return [] }
        var data = [UInt8](repeating: 0, count: size)
        let result = data.withUnsafeMutableBytes { buffer in
            sysctl(&name, 3, buffer.baseAddress, &size, nil, 0)
        }
        guard result == 0, size <= data.count else { return [] }
        return parseProcArgs(data.prefix(size))
    }

    static func parseProcArgs(_ data: ArraySlice<UInt8>) -> [String] {
        let headerSize = MemoryLayout<CInt>.size
        guard data.count > headerSize else { return [] }
        let count = Int(data.withUnsafeBytes { $0.loadUnaligned(as: CInt.self) })
        let body = data.dropFirst(headerSize)
        guard count > 0, let pathEnd = body.firstIndex(of: 0), pathEnd != body.startIndex else { return [] }
        let pathLength = body.distance(from: body.startIndex, to: pathEnd) + 1
        let alignment = MemoryLayout<UInt>.alignment
        let padding = (alignment - pathLength % alignment) % alignment
        let afterPath = body.dropFirst(pathLength)
        var remaining = afterPath.dropFirst(padding)
        guard remaining.count >= count, afterPath.prefix(padding).allSatisfy({ $0 == 0 }) else { return [] }

        var arguments: [String] = []
        for _ in 0..<count {
            guard let end = remaining.firstIndex(of: 0) else { return [] }
            arguments.append(String(decoding: remaining[..<end], as: UTF8.self))
            remaining = remaining[remaining.index(after: end)...]
        }
        return arguments
    }

    private static func processInfo(for pid: Int32) -> proc_bsdinfo? {
        var info = proc_bsdinfo()
        let size = Int32(MemoryLayout<proc_bsdinfo>.size)
        guard proc_pidinfo(pid, PROC_PIDTBSDINFO, 0, &info, size) == size else { return nil }
        return info
    }

    private static func executablePath(for pid: Int32) -> String {
        var buffer = [UInt8](repeating: 0, count: 4 * Int(MAXPATHLEN))
        guard proc_pidpath(pid, &buffer, UInt32(buffer.count)) > 0 else { return "" }
        return String(decoding: buffer.prefix(while: { $0 != 0 }), as: UTF8.self)
    }

    private static func usage(for pid: Int32) -> UsageSnapshot? {
        var usage = rusage_info_v4()
        let result = withUnsafeMutablePointer(to: &usage) { pointer in
            pointer.withMemoryRebound(to: rusage_info_t?.self, capacity: 1) { buffer in
                proc_pid_rusage(pid, RUSAGE_INFO_V4, buffer)
            }
        }
        guard result == 0 else { return nil }

        return UsageSnapshot(
            startTime: usage.ri_proc_start_abstime, memoryBytes: usage.ri_phys_footprint,
            userTime: usage.ri_user_time, systemTime: usage.ri_system_time,
            diskBytesRead: usage.ri_diskio_bytesread, diskBytesWritten: usage.ri_diskio_byteswritten,
            wallNanoseconds: DispatchTime.now().uptimeNanoseconds
        )
    }
}
