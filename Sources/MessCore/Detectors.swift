import Foundation

public struct AndroidEmulatorDetector: WasteDetector {
    private static let avdOptions: Set<String> = ["-avd", "-android-avdname"]
    private static let androidOptions = avdOptions.union(["-android-hw", "-android-ports", "-android-port"])
    private static let portOptions: Set<String> = ["-port", "-ports", "-android-port", "-android-ports"]
    private static let helperNames: Set<String> = ["crashpad_handler", "emulator-check", "netsimd"]

    public init() {}

    public func detect(in snapshot: ProcessSnapshot, using tools: DeveloperTools) -> [WasteItem] {
        snapshot.processes.compactMap { emulator in
            guard emulator.executableName.hasPrefix("qemu-system-") else { return nil }
            let arguments = emulator.commandArguments
            let path = emulator.identity.executablePath.lowercased()
            var wrapper: ProcessSample?
            var subtree = snapshot.subtree(rootedAt: emulator.pid)
            if let parent = snapshot.process(withPID: emulator.ppid), parent.executableName == "emulator",
               parent.identity.executablePath.lowercased().hasSuffix("/emulator/emulator")
                || parent.commandArguments.value(for: Self.androidOptions) != nil {
                let wrappedSubtree = snapshot.subtree(rootedAt: parent.pid)
                if wrappedSubtree.count(where: { $0.executableName.hasPrefix("qemu-system-") }) == 1 {
                    wrapper = parent
                    subtree = wrappedSubtree
                }
            }
            guard wrapper != nil || path.contains("/emulator/qemu/") || path.hasSuffix("/emulator/\(emulator.executableName)")
                || arguments.value(for: Self.androidOptions) != nil else { return nil }

            let wrapperArguments = wrapper?.commandArguments ?? []
            let avd = arguments.value(for: Self.avdOptions) ?? wrapperArguments.value(for: Self.avdOptions)
                ?? positionalAVD(in: arguments) ?? positionalAVD(in: wrapperArguments)
            let name = avd.map { "Android Emulator · \($0)" } ?? "Android Emulator"
            let portValue = arguments.value(for: Self.portOptions) ?? wrapperArguments.value(for: Self.portOptions)
            let port = portValue?
                .split(separator: ",").first.flatMap { Int($0) }
                .flatMap { (1...65_535).contains($0) ? $0 : nil }
            let members = [emulator] + (wrapper.map { [$0] } ?? []) + subtree.filter(isVerifiedHelper)
            return WasteItem(
                name: name,
                detail: port.map { "emulator-\($0)" } ?? "",
                members: members,
                shutdown: .androidEmulator(port: port)
            )
        }
    }

    private func isVerifiedHelper(_ process: ProcessSample) -> Bool {
        let path = process.identity.executablePath.lowercased()
        return Self.helperNames.contains(process.executableName) && path.hasPrefix("/") && !path.contains(".app/")
    }

    private func positionalAVD(in arguments: [String]) -> String? {
        let flagsWithoutValues: Set<String> = [
            "-no-window", "-no-audio", "-no-boot-anim", "-no-snapshot", "-no-snapshot-load",
            "-no-snapshot-save", "-read-only", "-verbose", "-wipe-data"
        ]
        var remaining = arguments[...]
        var positionalOnly = false
        while let argument = remaining.popFirst() {
            if !positionalOnly {
                if argument == "-qemu" { return nil }
                if argument == "--" {
                    positionalOnly = true
                    continue
                }
                if argument.hasPrefix("-") {
                    if !argument.contains("="), !flagsWithoutValues.contains(argument) {
                        _ = remaining.popFirst()
                    }
                    continue
                }
            }
            if argument.hasPrefix("@"), argument.count > 1 {
                return String(argument.dropFirst())
            }
        }
        return nil
    }
}

public struct IOSSimulatorDetector: WasteDetector {
    public init() {}

    public func detect(in snapshot: ProcessSnapshot, using tools: DeveloperTools) -> [WasteItem] {
        let roots = snapshot.processes.filter { $0.executableName == "launchd_sim" }
        let groups = roots.map { root in
            snapshot.subtree(rootedAt: root.pid).filter { $0.pid == root.pid || isSimulatorExecutable($0) }
        }
        let devicesByRoot = identifyDevices(for: groups, using: tools)
        let simulatorPIDs = Set(groups.flatMap { $0.map(\.pid) })
        var items = zip(roots, groups).map { root, members in
            let device = devicesByRoot[root.pid]
            return WasteItem(
                name: device.map { "iOS Simulator · \($0.name)" } ?? "iOS Simulator",
                detail: device.map { String($0.udid.prefix(8)) } ?? "",
                members: members,
                shutdown: device.map { .iosSimulator(udid: $0.udid) } ?? .signals
            )
        }

        items += snapshot.processes.filter {
            $0.executableName == "simulator" && !simulatorPIDs.contains($0.pid)
                && $0.identity.executablePath.hasSuffix("/Simulator.app/Contents/MacOS/Simulator")
        }.map { WasteItem(name: "Simulator.app", detail: "", members: [$0]) }

        if roots.isEmpty {
            let serviceNames: Set = [
                "coresimulatorservice", "com.apple.coresimulator.coresimulatorservice", "simdiskimaged", "simulatortrampoline"
            ]
            let services = snapshot.processes.filter { serviceNames.contains($0.executableName) }
            if !services.isEmpty {
                items.append(WasteItem(name: "CoreSimulator Services", detail: "", members: services))
            }
        }
        return items
    }

    private func isSimulatorExecutable(_ process: ProcessSample) -> Bool {
        let path = process.identity.executablePath.lowercased()
        let runtimeLocations = [
            "/library/developer/coresimulator/devices/",
            "/library/developer/coresimulator/volumes/",
            "/library/developer/coresimulator/profiles/runtimes/",
            ".simruntime/contents/resources/runtimeroot/"
        ]
        if runtimeLocations.contains(where: { path.contains($0) }) { return true }

        let runtimeDirectories = ["library/coresimulator/", "library/runtimeroot/", "runtimeroot/", "sdk/"]
        for platform in ["iphonesimulator", "appletvsimulator", "watchsimulator", "xrsimulator"] {
            guard let prefix = path.range(of: "/platforms/\(platform).platform/developer/") else { continue }
            let relativePath = path[prefix.upperBound...]
            if runtimeDirectories.contains(where: { relativePath.hasPrefix($0) }) { return true }
            if relativePath.hasPrefix("sdks/"), let sdk = relativePath.split(separator: "/").dropFirst().first,
               sdk.hasPrefix(platform), sdk.hasSuffix(".sdk") { return true }
        }
        return false
    }

    private func identifyDevices(for groups: [[ProcessSample]], using tools: DeveloperTools) -> [Int32: SimulatorDevice] {
        guard !groups.isEmpty else { return [:] }
        let devices = tools.bootedSimulators()
        let pathMatches = devices.flatMap { device -> [(Int32, SimulatorDevice)] in
            let directory = "/CoreSimulator/Devices/\(device.udid)/"
            let matches = groups.filter { group in
                return group.contains { $0.identity.executablePath.range(of: directory, options: .caseInsensitive) != nil }
                    || group.first?.commandArguments.contains { $0.range(of: directory, options: .caseInsensitive) != nil } == true
            }
            return matches.compactMap { $0.first.map { ($0.pid, device) } }
        }
        let devicesByRoot = uniqueDevicesByRoot(pathMatches)
        guard let simctl = tools.simctl, devicesByRoot.count < groups.count else { return devicesByRoot }

        let assignedUDIDs = Set(devicesByRoot.values.map(\.udid))
        let pidMatches = devices.filter { !assignedUDIDs.contains($0.udid) }.compactMap { device -> (Int32, SimulatorDevice)? in
            guard let output = try? simctl.run(["spawn", device.udid, "launchctl", "list"]).checkedOutput() else { return nil }
            let servicePIDs = Set(String(decoding: output, as: UTF8.self)
                .split(whereSeparator: \.isNewline)
                .compactMap { $0.split(whereSeparator: \.isWhitespace).first.flatMap { Int32($0) } })
            let matches = groups.filter { group in group.contains { servicePIDs.contains($0.pid) } }
            guard matches.count == 1, let root = matches[0].first else { return nil }
            return (root.pid, device)
        }
        return uniqueDevicesByRoot(devicesByRoot.map { ($0.key, $0.value) } + pidMatches)
    }

    private func uniqueDevicesByRoot(_ matches: [(Int32, SimulatorDevice)]) -> [Int32: SimulatorDevice] {
        let countsByUDID = Dictionary(grouping: matches, by: { $0.1.udid }).mapValues(\.count)
        return Dictionary(grouping: matches, by: { $0.0 }).compactMapValues { matches in
            guard matches.count == 1, let device = matches.first?.1, countsByUDID[device.udid] == 1 else { return nil }
            return device
        }
    }
}

public struct JVMDevDetector: WasteDetector {
    public init() {}

    public func detect(in snapshot: ProcessSnapshot, using tools: DeveloperTools) -> [WasteItem] {
        let java = snapshot.processes.compactMap { process -> JavaProcess? in
            guard process.executableName == "java", let entryPoint = Self.entryPoint(for: process) else {
                return nil
            }
            return JavaProcess(process: process, entryPoint: entryPoint)
        }
        let workers = Set(java.compactMap { javaProcess in
            javaProcess.entryPoint.main == "worker.org.gradle.process.internal.worker.GradleWorkerMain"
                && ActivityState(members: [javaProcess.process]) == .active ? javaProcess.process.pid : nil
        })

        return java.compactMap { javaProcess in
            let process = javaProcess.process
            let main = javaProcess.entryPoint.main
            let members = [process]
            switch main {
            case "org.gradle.launcher.daemon.bootstrap.GradleDaemon":
                let hasActiveWorker = snapshot.subtree(rootedAt: process.pid).contains { workers.contains($0.pid) }
                let version = javaProcess.entryPoint.arguments.first { $0.first?.isNumber == true }
                return WasteItem(name: "Gradle Daemon", detail: version ?? "", members: members, hasActiveWorker: hasActiveWorker)
            case "worker.org.gradle.process.internal.worker.GradleWorkerMain":
                return WasteItem(name: "Gradle Worker", detail: "", members: members)
            case let name where name == "org.gradle.wrapper.GradleWrapperMain" || name == "org.gradle.launcher.GradleMain"
                || (javaProcess.entryPoint.isJar && (name as NSString).lastPathComponent.lowercased() == "gradle-wrapper.jar"):
                return WasteItem(name: "Gradle CLI", detail: "", members: members, isForegroundBuild: true)
            case "org.jetbrains.kotlin.daemon.KotlinCompileDaemon":
                return WasteItem(name: "Kotlin Daemon", detail: "", members: members)
            case let name where name.hasPrefix("org.jetbrains.jps.cmdline."):
                return WasteItem(name: "JetBrains Build Server", detail: name, members: members)
            case let name where name.hasPrefix("org.apache.maven.") || name.contains("plexus.classworlds"):
                return WasteItem(name: "Maven", detail: "", members: members, isForegroundBuild: true)
            default:
                let path = process.identity.executablePath.lowercased()
                guard !path.hasPrefix("/system/"), !path.hasPrefix("/usr/libexec/"),
                      !path.contains(".app/contents/") || ProcessProtection.isBundledJDKPath(path),
                      !javaProcess.entryPoint.isIDEMain,
                      !main.hasPrefix("com.apple.") else { return nil }
                let name = (main as NSString).lastPathComponent
                return WasteItem(name: "Java · \(name)", detail: "", members: members)
            }
        }
    }

    struct EntryPoint {
        let main: String
        let arguments: ArraySlice<String>
        let isJar: Bool

        var isIDEMain: Bool {
            !isJar && Self.isIDEClassName(main)
        }

        static func isIDEClassName(_ name: String) -> Bool {
            let mainClass = name.split(separator: "/", maxSplits: 1).last?.lowercased() ?? ""
            return mainClass.hasPrefix("com.intellij.") || mainClass.hasPrefix("com.android.tools.idea.")
        }
    }

    private struct JavaProcess {
        let process: ProcessSample
        let entryPoint: EntryPoint
    }

    static func entryPoint(for process: ProcessSample) -> EntryPoint? {
        let arguments = process.commandArguments
        let optionsWithValues: Set<String> = [
            "-cp", "-classpath", "-p", "--class-path", "--module-path", "--upgrade-module-path",
            "--add-modules", "--limit-modules", "--add-exports", "--add-opens", "--add-reads",
            "--patch-module", "--enable-native-access", "--source"
        ]
        let launcherQueries: Set<String> = ["-version", "--version", "-help", "--help", "-h", "--list-modules"]
        var index = 0
        while index < arguments.count {
            let argument = arguments[index]
            if launcherQueries.contains(argument) { return nil }
            if argument.hasPrefix("@") {
                guard (argument as NSString).lastPathComponent.hasPrefix("gradle-worker-classpath") else { return nil }
                index += 1
                continue
            }
            if argument == "-jar" || argument == "-m" || argument == "--module" {
                let values = arguments.dropFirst(index + 1)
                guard let main = values.first, !main.hasPrefix("-") else { return nil }
                if argument == "-jar" {
                    let jarEnd = process.argv.isEmpty
                        ? values.firstIndex(where: { $0.lowercased().hasSuffix(".jar") })
                        : values.startIndex
                    guard let jarEnd else { return nil }
                    let jar = values[...jarEnd]
                    return EntryPoint(main: jar.joined(separator: " "), arguments: values.dropFirst(jar.count), isJar: true)
                }
                return EntryPoint(main: main, arguments: values.dropFirst(), isJar: false)
            }
            if argument.hasPrefix("--module=") {
                return EntryPoint(
                    main: String(argument.dropFirst("--module=".count)), arguments: arguments.dropFirst(index + 1), isJar: false
                )
            }
            if optionsWithValues.contains(argument) {
                index += 2
            } else if argument.hasPrefix("-") || argument.contains("/") {
                index += 1
            } else {
                return EntryPoint(main: argument, arguments: arguments.dropFirst(index + 1), isJar: false)
            }
        }
        return nil
    }
}

public struct ADBServerDetector: WasteDetector {
    public init() {}

    public func detect(in snapshot: ProcessSnapshot, using tools: DeveloperTools) -> [WasteItem] {
        snapshot.processes.compactMap { process in
            guard process.executableName == "adb" else { return nil }
            var arguments = process.commandArguments[...]
            var socket: String?
            var host: String?
            var port: String?
            var isServer = false
            parseArguments: while let argument = arguments.popFirst() {
                switch argument {
                case "fork-server", "server": isServer = true
                case "nodaemon", "-a", "-d", "-e", "--exit-on-write-error": break
                case "-L": socket = arguments.popFirst()
                case "-H": host = arguments.popFirst()
                case "-P": port = arguments.popFirst()
                case "-s", "-t", "--reply-fd", "--one-device": _ = arguments.popFirst()
                case let option where option.hasPrefix("-H"): host = String(option.dropFirst(2))
                case let option where option.hasPrefix("-P"): port = String(option.dropFirst(2))
                case let option where option.hasPrefix("-s") || option.hasPrefix("-t"): break
                default: break parseArguments
                }
            }
            guard isServer else { return nil }

            if socket == nil, let host, let port {
                socket = "tcp:\(host == "::1" ? "[::1]" : host):\(port)"
            }
            let endpoint = socket.flatMap(localEndpoint)
            return WasteItem(
                name: "ADB Server",
                detail: socket ?? port.map { "Port \($0)" } ?? "",
                members: [process],
                shutdown: endpoint.map { .adbServer(endpoint: $0) } ?? .signals
            )
        }
    }

    private func localEndpoint(_ socket: String) -> String? {
        guard let separator = socket.lastIndex(of: ":"),
              let port = UInt16(socket[socket.index(after: separator)...]), port > 0 else { return nil }
        switch socket[..<separator] {
        case "tcp": return "tcp:localhost:\(port)"
        case "tcp:localhost", "tcp:127.0.0.1", "tcp:[::1]": return socket
        default: return nil
        }
    }
}

public struct DevToolsDetector: WasteDetector {
    public init() {}

    public func detect(in snapshot: ProcessSnapshot, using tools: DeveloperTools) -> [WasteItem] {
        snapshot.processes.compactMap { process in
            let name = Self.javaScriptServerName(for: process) ?? otherToolName(for: process)
            return name.map { WasteItem(name: $0, detail: "", members: [process]) }
        }
    }

    static func javaScriptServerName(for process: ProcessSample) -> String? {
        let executable = process.executableName
        var arguments = process.commandArguments[...]
        let runtimeNames: Set<String> = ["node", "nodejs", "bun", "deno"]
        let entrypoint: String
        if runtimeNames.contains(executable) {
            if arguments.first == "run", executable != "node", executable != "nodejs" {
                arguments = arguments.dropFirst()
            }
            let optionsWithValues: Set<String> = ["-r", "--require", "--import", "--loader", "--experimental-loader", "--conditions", "-C", "--env-file"]
            while let option = arguments.first, option.hasPrefix("-"), option != "--" {
                if ["-e", "--eval", "-p", "--print", "-i", "--interactive", "-"].contains(option)
                    || option.hasPrefix("--eval=") || option.hasPrefix("--print=") { return nil }
                arguments = arguments.dropFirst(optionsWithValues.contains(option) ? 2 : 1)
            }
            if arguments.first == "--" { arguments = arguments.dropFirst() }
            guard let script = arguments.popFirst() else { return nil }
            entrypoint = script
        } else {
            entrypoint = process.identity.executablePath
        }

        let webpackDevMode = arguments.first == "serve" || arguments.prefix(while: { $0 != "--" }).contains("--watch")
        switch javaScriptCommand(at: entrypoint) {
        case "metro": return "Metro"
        case "react-native" where arguments.first == "start": return "React Native Dev Server"
        case "vite" where isViteServer(arguments): return "Vite"
        case "webpack" where webpackDevMode: return "Webpack"
        case "webpack-dev-server": return "Webpack"
        case "next" where arguments.first == "dev": return "Next.js Dev Server"
        case "turbopack": return "Turbopack"
        case "storybook", "start-storybook": return "Storybook"
        default: return nil
        }
    }

    private static func javaScriptCommand(at entrypoint: String) -> String? {
        let path = (entrypoint as NSString).standardizingPath
        let directory = (path as NSString).deletingLastPathComponent
        if ["/opt/homebrew/bin", "/usr/local/bin", "/usr/bin"].contains(directory) {
            return (path as NSString).lastPathComponent
        }

        let components = path.split(separator: "/")
        guard let modules = components.lastIndex(of: "node_modules") else { return nil }
        let packagePath = components.dropFirst(modules + 1)
        if packagePath.count == 2, packagePath.first == ".bin" {
            return packagePath.last.map(String.init)
        }
        switch Array(packagePath) {
        case ["metro", "src", "cli.js"]: return "metro"
        case ["react-native", "cli.js"]: return "react-native"
        case ["vite", "bin", "vite.js"]: return "vite"
        case ["webpack", "bin", "webpack.js"], ["webpack-cli", "bin", "cli.js"]: return "webpack"
        case ["webpack-dev-server", "bin", "server.js"], ["webpack-dev-server", "bin", "webpack-dev-server.js"]:
            return "webpack-dev-server"
        case ["next", "dist", "bin", "next"]: return "next"
        case ["turbopack", "bin", "turbopack.js"]: return "turbopack"
        case ["storybook", "bin", "index.cjs"], ["storybook", "bin", "index.js"]: return "storybook"
        default: return nil
        }
    }

    private static func isViteServer(_ arguments: ArraySlice<String>) -> Bool {
        let serverModes: Set<String> = ["dev", "serve", "preview"]
        let buildModes: Set<String> = ["build", "optimize"]
        let optionsWithValues: Set<String> = [
            "--base", "-c", "--config", "--configLoader", "-f", "--filter", "-l", "--logLevel",
            "-m", "--mode", "--port", "--profile"
        ]
        let optionsWithOptionalValues: Set<String> = ["-d", "--debug", "--host", "--open"]
        var remaining = arguments
        var hasPositionalArgument = false
        while let argument = remaining.popFirst() {
            if ["-h", "--help", "-v", "--version"].contains(argument) { return false }
            if !argument.hasPrefix("-") {
                if !hasPositionalArgument, buildModes.contains(argument) { return false }
                hasPositionalArgument = true
            } else if optionsWithValues.contains(argument) {
                _ = remaining.popFirst()
            } else if optionsWithOptionalValues.contains(argument), let value = remaining.first,
                      !value.hasPrefix("-"), !serverModes.contains(value), !buildModes.contains(value) {
                _ = remaining.popFirst()
            }
        }
        return true
    }

    private func otherToolName(for process: ProcessSample) -> String? {
        let args = process.commandArguments
        switch process.executableName {
        case "watchman": return "Watchman"
        case "sourcekit-lsp": return "SourceKit-LSP"
        case "sourcekitservice": return "SourceKit Service"
        case "xcpreviewagent": return "Xcode Preview Agent"
        case "previewsshell": return "Xcode Previews Shell"
        case "godot", "godot-mono", "godot_mono":
            let engineArguments = Array(args.prefix { $0 != "--" && $0 != "++" })
            let editorModes: Set<String> = [
                "-e", "--editor", "-p", "--project-manager", "--import", "--build-solutions", "--recovery-mode"
            ]
            guard !engineArguments.contains(where: {
                editorModes.contains($0) || $0.hasPrefix("--export") || $0.hasSuffix("project.godot")
            }) else { return nil }
            return engineArguments.value(for: ["--editor-pid", "--remote-debug"]) == nil ? nil : "Godot 遊戲實例"
        case "colima" where args.first == "daemon" || args.first == "start": return "Colima VM"
        case "limactl" where args.contains("hostagent"), "lima" where args.contains("hostagent"):
            return args.contains { $0.contains("/.colima/") } ? "Colima VM" : "Lima VM"
        case "podman" where args.starts(with: ["machine", "start"]) || args.starts(with: ["system", "service"]):
            return "Podman VM"
        case "vfkit" where args.contains(where: { $0.contains("/containers/podman/machine/") }): return "Podman VM"
        case "com.docker.virtualization": return "Docker VM"
        case let executable where executable.hasPrefix("qemu-system-") || executable == "gvproxy":
            if args.contains(where: { $0.contains("/.colima/") }) { return "Colima VM" }
            if args.contains(where: { $0.contains("/.lima/") }) { return "Lima VM" }
            if args.contains(where: { $0.contains("/containers/podman/machine/") }) { return "Podman VM" }
            return nil
        default: return nil
        }
    }
}

private extension ProcessSample {
    var executableName: String {
        let executable = identity.executablePath.isEmpty
            ? argv.first ?? arguments.split(whereSeparator: \.isWhitespace).first.map(String.init) ?? ""
            : identity.executablePath
        return (executable as NSString).lastPathComponent.lowercased()
    }

    var commandArguments: [String] {
        if !argv.isEmpty { return Array(argv.dropFirst()) }
        let path = identity.executablePath
        if !path.isEmpty, arguments.hasPrefix(path), arguments.dropFirst(path.count).first?.isWhitespace != false {
            return arguments.dropFirst(path.count).split(whereSeparator: \.isWhitespace).map(String.init)
        }

        let words = arguments.split(whereSeparator: \.isWhitespace).map(String.init)
        if arguments.hasPrefix("/"), let executableEnd = words.firstIndex(where: {
            ($0 as NSString).lastPathComponent.lowercased() == executableName
        }) {
            return Array(words.dropFirst(executableEnd + 1))
        }
        return Array(words.dropFirst())
    }
}

private extension Array where Element == String {
    func value(for options: Set<String>) -> String? {
        for (index, argument) in enumerated() {
            let parts = argument.split(separator: "=", maxSplits: 1, omittingEmptySubsequences: false).map(String.init)
            guard let option = parts.first, options.contains(option) else { continue }
            let value = parts.count == 2 ? parts[1] : dropFirst(index + 1).first
            if let value, !value.isEmpty, !value.hasPrefix("-") { return value }
        }
        return nil
    }
}

