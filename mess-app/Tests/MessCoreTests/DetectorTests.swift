import Darwin
import MessCore
import XCTest

final class DetectorTests: XCTestCase {
    func testAndroidEmulatorGroupsVerifiedHelpersAndLeavesUnrelatedChildrenUnclaimed() throws {
        let wrapper = "/Users/dev/Android SDK/emulator/emulator"
        let qemu = "/Users/dev/Android SDK/emulator/qemu/darwin-aarch64/qemu-system-aarch64"
        let snapshot = ProcessSnapshot(processes: [
            sample(1001, wrapper, "\(wrapper) -avd Pixel_9 -port 5556"),
            sample(1002, qemu, "\(qemu) -android-ports 5556,5557", parent: 1001, memory: 800_000_000),
            sample(1003, "/SDK/emulator/crashpad_handler", parent: 1001),
            sample(1004, "/opt/homebrew/bin/node", "node /project/node_modules/.bin/vite", parent: 1002),
            sample(1005, "/opt/homebrew/bin/qemu-system-aarch64", "qemu-system-aarch64 -m 1024"),
            sample(1006, "/usr/local/bin/node_repl", "node_repl", parent: 1002),
            sample(1007, "/work/emulator/caffeinate", parent: 1002),
            sample(1008, "/usr/bin/caffeinate", parent: 1001),
            sample(1009, "/opt/bin/netsimd", parent: 1002),
            sample(1011, "/work/Host.app/emulator/netsimd", parent: 1002),
            sample(1012, "/SDK/emulator/emulator-check", parent: 1001)
        ])

        let items = DetectorRegistry().detect(in: snapshot, using: DeveloperTools())
        XCTAssertEqual(items.map(\.name), ["Android Emulator · Pixel_9", "Vite"])
        let item = try XCTUnwrap(items.first)
        XCTAssertEqual(item.name, "Android Emulator · Pixel_9")
        XCTAssertEqual(item.shutdown, .androidEmulator(port: 5556))
        XCTAssertEqual(item.members.first?.pid, 1002)
        XCTAssertEqual(Set(item.members.map(\.pid)), [1001, 1002, 1003, 1009, 1012])
        XCTAssertEqual(item.memoryBytes, 804_000_000)
    }

    func testQemuRequiresAndroidEvidenceAndDistinguishesPositionalAVDsFromFlagValues() {
        let qemu = "/opt/homebrew/bin/qemu-system-aarch64"
        let sdkQemu = "/SDK/emulator/qemu/darwin-aarch64/qemu-system-aarch64"
        let snapshot = ProcessSnapshot(processes: [
            sample(1020, qemu, "\(qemu) -name @server"),
            sample(1021, "/opt/bin/emulator", "emulator @server"),
            sample(1022, qemu, "\(qemu) -name @server", parent: 1021),
            sample(1023, sdkQemu, "\(sdkQemu) -name @server"),
            sample(1024, qemu, "\(qemu) @Wrong -android-avdname Pixel"),
            sample(1025, "/SDK/emulator/emulator", "/SDK/emulator/emulator @Tablet"),
            sample(1026, qemu, "\(qemu) -name @wrong", parent: 1025)
        ])

        let items = AndroidEmulatorDetector().detect(in: snapshot, using: DeveloperTools())
        XCTAssertEqual(items.map(\.name), ["Android Emulator", "Android Emulator · Pixel", "Android Emulator · Tablet"])
        XCTAssertEqual(items.map { $0.members.map(\.pid) }, [[1023], [1024], [1026, 1025]])
    }

    func testAndroidWrapperWithMultipleQemuChildrenIsNotClaimedOrUsedAsEvidence() {
        let qemu = "/opt/homebrew/bin/qemu-system-aarch64"
        let snapshot = ProcessSnapshot(processes: [
            sample(1030, "/SDK/emulator/emulator", "/SDK/emulator/emulator @Tablet"),
            sample(1031, qemu, "\(qemu) -avd Pixel", parent: 1030),
            sample(1032, qemu, "\(qemu) -name @server", parent: 1030)
        ])

        let items = AndroidEmulatorDetector().detect(in: snapshot, using: DeveloperTools())
        XCTAssertEqual(items.map(\.name), ["Android Emulator · Pixel"])
        XCTAssertEqual(items.map { $0.members.map(\.pid) }, [[1031]])
    }

    func testAndroidEmulatorWithoutExplicitConsolePortKeepsEmulatorFallback() throws {
        let snapshot = ProcessSnapshot(processes: [
            sample(1010, "/sdk/emulator/qemu/darwin-aarch64/qemu-system-aarch64", "qemu-system-aarch64 @Foldable")
        ])
        let items = AndroidEmulatorDetector().detect(in: snapshot, using: DeveloperTools())
        let item = try XCTUnwrap(items.first)
        XCTAssertEqual(item.name, "Android Emulator · Foldable")
        XCTAssertEqual(item.shutdown, .androidEmulator(port: nil))
    }

    func testIosSimulatorsUseScopedDeviceIDsAndGroupTheirProcesses() throws {
        let first = "9417DA45-0A48-47FB-8DA6-C360614B49F3"
        let second = "AEED6DBF-80A7-42A2-9B56-9958F7988027"
        let launchd = "/Library/Developer/CoreSimulator/Volumes/iOS/RuntimeRoot/sbin/launchd_sim"
        let simctl = Command(executable: "/bin/sh", arguments: ["-c", """
        if [ "$*" = 'list devices booted -j' ]; then
            printf '%s' '{"devices":{"com.apple.CoreSimulator.SimRuntime.iOS-27-0":[{"udid":"\(first)","name":"iPhone Alpha","state":"Booted","isAvailable":true},{"udid":"\(second)","name":"iPhone Beta","state":"Booted","isAvailable":true}]}}'
        elif [ "$*" = 'spawn \(second) launchctl list' ]; then
            printf 'PID\tStatus\tLabel\n2022\t0\tcom.apple.SpringBoard\n'
        else
            exit 1
        fi
        """, "simctl"])
        let snapshot = ProcessSnapshot(processes: [
            sample(2010, launchd),
            sample(2011, "/Users/dev/Library/Developer/CoreSimulator/Devices/\(first)/data/MyApp.app/MyApp", parent: 2010),
            sample(2012, "/usr/bin/caffeinate", parent: 2011),
            sample(2013, "/Applications/Xcode.app/Contents/Developer/Platforms/iPhoneSimulator.platform/Developer/Library/CoreSimulator/RuntimeRoot/usr/bin/runtime-agent", parent: 2010),
            sample(2020, launchd),
            sample(2021, "/Library/Developer/CoreSimulator/Volumes/iOS/RuntimeRoot/System/Cryptexes/OS/xpcproxy_sim", parent: 2020),
            sample(2022, "/Library/Developer/CoreSimulator/Volumes/iOS/RuntimeRoot/SpringBoard", parent: 2021),
            sample(2023, "/System/Cryptexes/OS/usr/bin/host-utility", parent: 2020),
            sample(2030, "/Applications/Xcode.app/Contents/Developer/Applications/Simulator.app/Contents/MacOS/Simulator"),
            sample(2040, "/Developer/Library/PrivateFrameworks/CoreSimulatorService")
        ])

        let items = DetectorRegistry().detect(in: snapshot, using: DeveloperTools(simctl: simctl))
        XCTAssertEqual(Set(items.map(\.name)), ["iOS Simulator · iPhone Alpha", "iOS Simulator · iPhone Beta", "Simulator.app"])
        let alpha = try XCTUnwrap(items.first { $0.shutdown == .iosSimulator(udid: first) })
        let beta = try XCTUnwrap(items.first { $0.shutdown == .iosSimulator(udid: second) })
        XCTAssertEqual(alpha.members.first?.pid, 2010)
        XCTAssertEqual(Set(alpha.members.map(\.pid)), [2010, 2011, 2013])
        XCTAssertEqual(beta.members.first?.pid, 2020)
        XCTAssertEqual(Set(beta.members.map(\.pid)), [2020, 2021, 2022])
    }

    func testSimulatorGroupsRuntimePathsAndExcludesHostTools() throws {
        let root = sample(2070, "/Library/Developer/CoreSimulator/Volumes/iOS/RuntimeRoot/sbin/launchd_sim")
        let platform = "/Applications/Xcode.app/Contents/Developer/Platforms"
        let snapshot = ProcessSnapshot(processes: [
            root,
            sample(2071, "/Library/Developer/CoreSimulator/host-tools/caffeinate", parent: root.pid),
            sample(2072, "\(platform)/iPhoneSimulator.platform/Developer/usr/bin/caffeinate", parent: root.pid),
            sample(2073, "/Library/Developer/CoreSimulator/Profiles/Runtimes/iOS.simruntime/Contents/Resources/RuntimeRoot/System/Library/Frameworks/agent", parent: root.pid),
            sample(2074, "/opt/runtimes/iOS.simruntime/Contents/Resources/RuntimeRoot/usr/bin/runtime-agent", parent: root.pid),
            sample(2075, "\(platform)/AppleTVSimulator.platform/Developer/Library/CoreSimulator/agent", parent: root.pid),
            sample(2076, "\(platform)/WatchSimulator.platform/Developer/RuntimeRoot/usr/bin/runtime-agent", parent: root.pid),
            sample(2077, "\(platform)/XRSimulator.platform/Developer/SDKs/XRSimulator.sdk/usr/bin/runtime-agent", parent: root.pid)
        ])

        let items = IOSSimulatorDetector().detect(in: snapshot, using: DeveloperTools())
        let item = try XCTUnwrap(items.first)
        XCTAssertEqual(Set(item.members.map(\.pid)), [2070, 2073, 2074, 2075, 2076, 2077])
    }

    func testIosSimulatorFallsBackToSignalsAndGroupsSharedServicesWithoutBootedDevices() throws {
        let service = sample(2051, "/Developer/Library/PrivateFrameworks/CoreSimulatorService")
        let disk = sample(2052, "/usr/libexec/simdiskimaged")
        let trampoline = sample(2053, "/Developer/Library/PrivateFrameworks/SimulatorTrampoline")
        let namespacedService = sample(2054, "/Library/Developer/PrivateFrameworks/CoreSimulator.framework/Versions/A/XPCServices/com.apple.CoreSimulator.CoreSimulatorService.xpc/Contents/MacOS/com.apple.CoreSimulator.CoreSimulatorService")
        let tools = DeveloperTools()
        let detector = IOSSimulatorDetector()
        let idleSnapshot = ProcessSnapshot(processes: [service, disk, trampoline, namespacedService])
        let idleItem = try XCTUnwrap(detector.detect(in: idleSnapshot, using: tools).first)
        XCTAssertEqual(idleItem.name, "CoreSimulator Services")
        XCTAssertEqual(idleItem.activity, .idle)
        XCTAssertEqual(Set(idleItem.members.map(\.pid)), [2051, 2052, 2053, 2054])

        let root = sample(2060, "/Library/Developer/CoreSimulator/RuntimeRoot/sbin/launchd_sim")
        let bootedSnapshot = ProcessSnapshot(processes: [root, service])
        let bootedItem = try XCTUnwrap(detector.detect(in: bootedSnapshot, using: tools).first)
        XCTAssertEqual(bootedItem.name, "iOS Simulator")
        XCTAssertEqual(bootedItem.shutdown, .signals)
    }

    func testQuietForegroundMavenBuildsAreActiveUnlessStopped() {
        let java = "/opt/jdk/bin/java"
        let snapshot = ProcessSnapshot(processes: [
            sample(3020, java, "\(java) org.apache.maven.cling.MavenCling deploy"),
            sample(3021, java, "\(java) org.codehaus.plexus.classworlds.launcher.Launcher deploy"),
            sample(3022, java, "\(java) org.apache.maven.cling.MavenCling deploy", state: "T")
        ])

        let items = JVMDevDetector().detect(in: snapshot, using: DeveloperTools())
        XCTAssertEqual(items.map(\.activity), [.active, .active, .stopped])
        XCTAssertEqual(items.first?.activity.rawValue, "運作中")
    }

    func testQuietGradleWrapperAndLauncherAreForegroundBuilds() {
        let java = "/opt/jdk/bin/java"
        let snapshot = ProcessSnapshot(processes: [
            sample(3030, java, "\(java) org.gradle.wrapper.GradleWrapperMain build"),
            sample(3031, java, "\(java) org.gradle.launcher.GradleMain assemble"),
            sample(3032, java, "\(java) org.gradle.wrapper.GradleWrapperMain check", state: "T")
        ])
        let items = JVMDevDetector().detect(in: snapshot, using: DeveloperTools())

        XCTAssertEqual(items.map(\.name), ["Gradle CLI", "Gradle CLI", "Gradle CLI"])
        XCTAssertEqual(items.map(\.activity), [.active, .active, .stopped])
    }

    func testQuietGradleWrapperJarIsAForegroundBuild() {
        let java = "/opt/jdk/bin/java"
        let wrapper = "/work/My Project/gradle/wrapper/gradle-wrapper.jar"
        let snapshot = ProcessSnapshot(processes: [
            sample(3040, java, "\(java) -jar \(wrapper) build", argv: [java, "-jar", wrapper, "build"]),
            sample(3041, java, "\(java) -jar /work/GRADLE-WRAPPER.JAR check", state: "T"),
            sample(3042, java, "\(java) -jar /work/runner.zip \(wrapper)", argv: [java, "-jar", "/work/runner.zip", wrapper])
        ])
        let items = JVMDevDetector().detect(in: snapshot, using: DeveloperTools())

        XCTAssertEqual(items.map(\.name), ["Gradle CLI", "Gradle CLI", "Java · runner.zip"])
        XCTAssertEqual(items.map(\.activity), [.active, .stopped, .idle])
    }

    func testBundledJavaRuntimesDetectDevProcessesAndProtectIDEProcesses() {
        let studio = "/Applications/Android Studio.app/Contents"
        let jbr = "\(studio)/jbr/Contents/Home/bin/java"
        let jre = "/Applications/IntelliJ IDEA.app/Contents/jre/Contents/Home/bin/java"
        let snapshot = ProcessSnapshot(processes: [
            sample(3050, jbr, "\(jbr) org.gradle.launcher.daemon.bootstrap.GradleDaemon 9.0"),
            sample(3051, jbr, "\(jbr) -cp /build/kotlin.jar org.jetbrains.kotlin.daemon.KotlinCompileDaemon"),
            sample(3052, jbr, "\(jbr) example.Main"),
            sample(3053, jre, "\(jre) org.jetbrains.jps.cmdline.Launcher",
                   argv: [jre, "org.jetbrains.jps.cmdline.Launcher", "com.intellij.idea.Main"]),
            sample(3054, jre, "\(jre) -jar /build/Example.jar"),
            sample(3055, "\(studio)/MacOS/studio"),
            sample(3056, jbr, "\(jbr) com.intellij.idea.Main"),
            sample(3057, jbr, "\(jbr) com.intellij.rt.execution.application.AppMainV2"),
            sample(3058, jbr, "\(jbr) com.intellij.platform.ide.bootstrap.Main"),
            sample(3059, jbr, "\(jbr) com.android.tools.idea.Main"),
            sample(3060, "\(studio)/bin/adb", "adb -L tcp:localhost:5037 fork-server server"),
            sample(3061, "\(studio)/bin/java", "java org.gradle.launcher.daemon.bootstrap.GradleDaemon 9.0"),
            sample(3062, jbr, "\(jbr) com.apple.SystemService"),
            sample(3063, jbr, "\(jbr) -cp /work/My Studio Project/lib/ide.jar com.intellij.idea.Main"),
        ])

        XCTAssertEqual(snapshot.processes.map(\.pid), [3050, 3051, 3052, 3053, 3054, 3062])
        let items = DetectorRegistry().detect(in: snapshot, using: DeveloperTools())
        XCTAssertEqual(items.map(\.name), [
            "Gradle Daemon", "Kotlin Daemon", "Java · example.Main", "JetBrains Build Server", "Java · Example.jar"
        ])
        XCTAssertEqual(items.compactMap { $0.members.first?.pid }, [3050, 3051, 3052, 3053, 3054])
    }

    func testConflictingSimulatorEvidenceDoesNotSelectADeviceForNativeShutdown() throws {
        let first = "9417DA45-0A48-47FB-8DA6-C360614B49F3"
        let second = "AEED6DBF-80A7-42A2-9B56-9958F7988027"
        let simctl = Command(executable: "/bin/sh", arguments: ["-c", """
        if [ "$1" = list ]; then
            printf '%s' '{"devices":{"iOS":[{"udid":"\(first)","name":"Alpha"},{"udid":"\(second)","name":"Beta"}]}}'
        else
            printf '2111\t0\tcom.apple.SpringBoard\n'
        fi
        """, "simctl"])
        let snapshot = ProcessSnapshot(processes: [
            sample(2110, "/Library/Developer/CoreSimulator/RuntimeRoot/sbin/launchd_sim"),
            sample(2111, "/Users/dev/Library/Developer/CoreSimulator/Devices/\(first)/data/Alpha.app/Alpha", parent: 2110),
            sample(2112, "/Users/dev/Library/Developer/CoreSimulator/Devices/\(second)/data/Beta.app/Beta", parent: 2110)
        ])
        let items = IOSSimulatorDetector().detect(in: snapshot, using: DeveloperTools(simctl: simctl))
        let item = try XCTUnwrap(items.first)
        XCTAssertEqual(item.name, "iOS Simulator")
        XCTAssertEqual(item.shutdown, .signals)
    }

    func testJvmMainClassesVersionsAndActiveWorkerAreClassified() throws {
        let java = "/opt/jdk/bin/java"
        let jbr = "/Applications/IntelliJ IDEA.app/Contents/jbr/Contents/Home/bin/java"
        let snapshot = ProcessSnapshot(processes: [
            sample(3010, java, "\(java) -cp /build/gradle.jar org.gradle.launcher.daemon.bootstrap.GradleDaemon 8.11.1"),
            sample(3011, java, "\(java) @/tmp/gradle-worker-classpath5txt -Xmx512m worker.org.gradle.process.internal.worker.GradleWorkerMain", parent: 3010, state: "R+"),
            sample(3012, jbr, "\(jbr) -cp /build/kotlin.jar org.jetbrains.kotlin.daemon.KotlinCompileDaemon"),
            sample(3013, jbr, "\(jbr) org.jetbrains.jps.cmdline.Launcher"),
            sample(3014, java, "\(java) -cp /maven/plexus.jar org.codehaus.plexus.classworlds.launcher.Launcher"),
            sample(3015, java, "\(java) org.apache.maven.cling.MavenCling"),
            sample(3016, java, "\(java) -jar /build/Small Demo.jar"),
            sample(3017, java, "\(java) -Dlabel=org.jetbrains.kotlin.daemon.KotlinCompileDaemon example.Main"),
            sample(3018, jbr, "\(jbr) com.intellij.idea.Main"),
            sample(3019, "/System/jdk/bin/java", "java com.apple.SystemService")
        ])

        let items = DetectorRegistry().detect(in: snapshot, using: DeveloperTools())
        let names = Dictionary(uniqueKeysWithValues: items.compactMap { item in item.members.first.map { ($0.pid, item.name) } })
        XCTAssertEqual(names, [
            3010: "Gradle Daemon", 3011: "Gradle Worker", 3012: "Kotlin Daemon",
            3013: "JetBrains Build Server", 3014: "Maven", 3015: "Maven",
            3016: "Java · Small Demo.jar", 3017: "Java · example.Main"
        ])
        let gradle = try XCTUnwrap(items.first { $0.name == "Gradle Daemon" })
        XCTAssertEqual(gradle.detail, "8.11.1")
        XCTAssertEqual(gradle.activity, .active)
    }

    func testAdbDetectsLocalServersWithoutTreatingClientsAsServers() {
        let adb = "/Users/dev/Android SDK/platform-tools/adb"
        let snapshot = ProcessSnapshot(processes: [
            sample(4010, adb, "\(adb) -L tcp:5037 fork-server server --reply-fd 4"),
            sample(4011, adb, "\(adb) -L tcp:5038 server nodaemon"),
            sample(4012, adb, "\(adb) devices"),
            sample(4013, adb, "\(adb) shell echo server"),
            sample(4014, "/usr/bin/ssh", "ssh adb fork-server server"),
            sample(4015, adb, "\(adb) -H127.0.0.1 -P5037 server nodaemon"),
            sample(4016, adb, "\(adb) -L localfilesystem:/tmp/adb.sock server nodaemon")
        ])
        let items = ADBServerDetector().detect(in: snapshot, using: DeveloperTools())
        XCTAssertEqual(items.map(\.name), Array(repeating: "ADB Server", count: 4))
        XCTAssertEqual(items.map(\.shutdown), [
            .adbServer(endpoint: "tcp:localhost:5037"),
            .adbServer(endpoint: "tcp:localhost:5038"),
            .adbServer(endpoint: "tcp:127.0.0.1:5037"),
            .signals
        ])
    }

    func testDevelopmentToolsMatchExplicitServersAndVirtualMachines() {
        let node = "/opt/homebrew/bin/node"
        let processes = [
            sample(5010, "/opt/homebrew/bin/watchman"),
            sample(5011, node, "node /proj/node_modules/metro/src/cli.js serve"),
            sample(5012, node, "node /proj/node_modules/react-native/cli.js start"),
            sample(5013, node, "node --max-old-space-size=4096 /proj/node_modules/.bin/vite"),
            sample(5014, node, "node /proj/node_modules/webpack-cli/bin/cli.js serve"),
            sample(5015, node, "node /proj/node_modules/.bin/next dev"),
            sample(5016, node, "node /proj/node_modules/.bin/turbopack"),
            sample(5017, node, "node /proj/node_modules/.bin/storybook dev -p 6006"),
            sample(5018, "/Applications/Xcode.app/Contents/Developer/Toolchains/XcodeDefault.xctoolchain/usr/bin/sourcekit-lsp"),
            sample(5019, "/Framework/SourceKitService.xpc/Contents/MacOS/SourceKitService"),
            sample(5020, "/Xcode/Contents/Developer/XCPreviewAgent"),
            sample(5021, "/Xcode/Contents/Developer/PreviewsShell"),
            sample(5022, "/opt/homebrew/bin/colima", "colima daemon start"),
            sample(5023, "/opt/homebrew/bin/limactl", "limactl hostagent default"),
            sample(5024, "/opt/podman/bin/vfkit", "vfkit --device path=/Users/dev/.local/share/containers/podman/machine/disk.raw"),
            sample(5025, "/Applications/Docker.app/Contents/MacOS/com.docker.virtualization"),
            sample(5026, node, "node -e eval vite"),
            sample(5027, node, "node /proj/app.js vite"),
            sample(5028, node, "node /proj/node_modules/.bin/react-native run-android"),
            sample(5029, "/opt/podman/bin/podman", "podman ps")
        ]
        let items = DetectorRegistry().detect(in: ProcessSnapshot(processes: processes), using: DeveloperTools())
        XCTAssertEqual(Set(items.map(\.name)), [
            "Watchman", "Metro", "React Native Dev Server", "Vite", "Webpack", "Next.js Dev Server", "Turbopack",
            "Storybook", "SourceKit-LSP", "SourceKit Service", "Xcode Preview Agent", "Xcode Previews Shell",
            "Colima VM", "Lima VM", "Podman VM", "Docker VM"
        ])
        XCTAssertEqual(Set(items.flatMap { $0.members.map(\.pid) }), Set(Int32(5010)...Int32(5025)))
    }

    func testProtectedIDEsTerminalsAndAgentProcessesAreExcludedFromSubtrees() throws {
        let protected = [
            "/Applications/Android Studio.app/Contents/MacOS/studio",
            "/Applications/IntelliJ IDEA.app/Contents/MacOS/idea",
            "/Applications/PyCharm.app/Contents/MacOS/pycharm",
            "/Applications/WebStorm.app/Contents/MacOS/webstorm",
            "/Applications/GoLand.app/Contents/MacOS/goland",
            "/Applications/CLion.app/Contents/MacOS/clion",
            "/Applications/Rider.app/Contents/MacOS/rider",
            "/Applications/DataGrip.app/Contents/MacOS/datagrip",
            "/Applications/Fleet.app/Contents/MacOS/Fleet",
            "/Applications/Xcode.app/Contents/MacOS/Xcode",
            "/Applications/Visual Studio Code.app/Contents/MacOS/Electron",
            "/Applications/Cursor.app/Contents/MacOS/Cursor",
            "/Applications/Antigravity.app/Contents/MacOS/Electron",
            "/Applications/Zed.app/Contents/MacOS/Zed",
            "/Applications/Herdr.app/Contents/MacOS/Herdr",
            "/System/Applications/Utilities/Terminal.app/Contents/MacOS/Terminal",
            "/Applications/iTerm.app/Contents/MacOS/iTerm2",
            "/Applications/Ghostty.app/Contents/MacOS/ghostty",
            "/Applications/Warp.app/Contents/MacOS/Warp",
            "/opt/bin/codex", "/opt/bin/claude", "/opt/bin/node_repl", "/opt/bin/node"
        ]
        let root = sample(6010, "/Library/Developer/CoreSimulator/RuntimeRoot/sbin/launchd_sim")
        let children = protected.enumerated().map { index, path in
            sample(6011 + Int32(index), path, "\(path) generic.js", parent: root.pid)
        }
        let snapshot = ProcessSnapshot(processes: [root] + children)
        XCTAssertEqual(snapshot.processes.map(\.pid), [root.pid])
        let items = DetectorRegistry().detect(in: snapshot, using: DeveloperTools())
        XCTAssertEqual(items.count, 1)
        let item = try XCTUnwrap(items.first)
        XCTAssertEqual(item.members.map(\.pid), [root.pid])
    }

    func testScriptsOutsideKnownToolLocationsDoNotMatchDevServers() {
        for runtime in ["node", "nodejs", "bun", "deno"] {
            let path = "/opt/homebrew/bin/\(runtime)"
            let snapshot = ProcessSnapshot(processes: [
                sample(6050, path, "\(runtime) /work/scripts/vite.js"),
                sample(6051, path, "\(runtime) /work/node_modules/unrelated/vite.js"),
                sample(6052, path, "\(runtime) /work/scripts/webpack.js serve"),
                sample(6053, path, "\(runtime) vite")
            ])

            XCTAssertTrue(DevToolsDetector().detect(in: snapshot, using: DeveloperTools()).isEmpty, runtime)
        }
    }

    func testDevServersHonorExactSpacedArgvAndWebpackDevModes() {
        let node = "/opt/homebrew/bin/node"
        let vite = "/work/My Project/node_modules/.bin/vite"
        let snapshot = ProcessSnapshot(processes: [
            sample(6060, node, "node \(vite)", argv: [node, vite]),
            sample(6061, node, "node /work/node_modules/.bin/webpack --watch"),
            sample(6062, node, "node /work/node_modules/.bin/webpack"),
            sample(6063, node, "node /work/node_modules/webpack-cli/bin/cli.js --mode production"),
            sample(6064, node, "node /work/node_modules/.bin/webpack-dev-server"),
            sample(6065, "/usr/local/bin/webpack", "webpack serve"),
            sample(6066, node, "node /usr/local/bin/vite"),
            sample(6067, node, "node /work/.pnpm/vite@6/node_modules/vite/bin/vite.js"),
            sample(6068, node, "node /work/.yarn/unplugged/vite/node_modules/vite/bin/vite.js")
        ])

        let items = DetectorRegistry().detect(in: snapshot, using: DeveloperTools())
        XCTAssertEqual(items.map(\.name), ["Vite", "Webpack", "Webpack", "Webpack", "Vite", "Vite", "Vite"])
        XCTAssertEqual(items.compactMap { $0.members.first?.pid }, [6060, 6061, 6064, 6065, 6066, 6067, 6068])
    }

    func testJavaScriptEntrypointsBelongToTheirOwnTool() {
        let node = "/opt/homebrew/bin/node"
        let prefix = "/work/node_modules"
        let snapshot = ProcessSnapshot(processes: [
            sample(6070, node, "node /work/.yarn/plugins/vite.js"),
            sample(6071, node, "node /work/.pnpm/plugins/vite.js"),
            sample(6072, node, "node \(prefix)/next/other/vite.js"),
            sample(6073, node, "node \(prefix)/vite/custom/vite.js"),
            sample(6074, node, "node /usr/local/bin/vite.js"),
            sample(6075, "/work/scripts/vite"),
            sample(6076, node, "node \(prefix)/.pnpm/vite@7.0.0/node_modules/vite/bin/vite.js"),
            sample(6077, "/usr/local/bin/vite"),
            sample(6078, node, "node \(prefix)/.bin/vite")
        ])

        let items = DevToolsDetector().detect(in: snapshot, using: DeveloperTools())
        XCTAssertEqual(items.map(\.name), ["Vite", "Vite", "Vite"])
        XCTAssertEqual(items.compactMap { $0.members.first?.pid }, [6076, 6077, 6078])
    }

    func testNextRequiresAnExplicitDevInvocation() {
        let node = "/opt/homebrew/bin/node"
        let shim = "/work/node_modules/.bin/next"
        let entrypoint = "/work/node_modules/next/dist/bin/next"
        let snapshot = ProcessSnapshot(processes: [
            sample(6080, node, "next-server (v16.1.0)", argv: ["next-server (v16.1.0)"]),
            sample(6081, node, "next-server"),
            sample(6082, node, "node \(shim) start"),
            sample(6083, node, "node \(entrypoint) start"),
            sample(6084, "/usr/local/bin/next-server"),
            sample(6085, node, "node \(shim) dev"),
            sample(6086, node, "node \(entrypoint) dev")
        ])

        let items = DevToolsDetector().detect(in: snapshot, using: DeveloperTools())
        XCTAssertEqual(items.map(\.name), ["Next.js Dev Server", "Next.js Dev Server"])
        XCTAssertEqual(items.compactMap { $0.members.first?.pid }, [6085, 6086])
    }

    func testViteMatchesServerModesWithoutClaimingForegroundBuilds() {
        let node = "/opt/homebrew/bin/node"
        let vite = "/work/node_modules/.bin/vite"
        let invocations = [
            "build", "optimize", "build --watch", "--watch build", "--mode production optimize",
            "--help", "./frontend --version", "", "dev", "serve", "preview", "--watch",
            "--port 5173", "--host 0.0.0.0 preview", "./frontend", "--port 5173 ./frontend"
        ]
        let snapshot = ProcessSnapshot(processes: invocations.enumerated().map { index, arguments in
            sample(6090 + Int32(index), node, "node \(vite) \(arguments)")
        })

        let items = DevToolsDetector().detect(in: snapshot, using: DeveloperTools())
        XCTAssertEqual(items.map(\.name), Array(repeating: "Vite", count: 9))
        XCTAssertEqual(items.compactMap { $0.members.first?.pid }, Array(Int32(6097)...Int32(6105)))
    }

    func testViteProfileValueDoesNotMaskBuildSubcommands() {
        let vite = "/usr/local/bin/vite"
        let snapshot = ProcessSnapshot(processes: [
            sample(6120, vite, "\(vite) --profile perf build", argv: [vite, "--profile", "perf", "build"]),
            sample(6121, vite, "\(vite) --profile perf optimize", argv: [vite, "--profile", "perf", "optimize"]),
            sample(6122, vite, "\(vite) --profile perf ./frontend", argv: [vite, "--profile", "perf", "./frontend"]),
        ])

        let items = DevToolsDetector().detect(in: snapshot, using: DeveloperTools())
        XCTAssertEqual(items.map(\.name), ["Vite"])
        XCTAssertEqual(items.compactMap { $0.members.first?.pid }, [6122])
    }

    private func sample(
        _ pid: Int32,
        _ path: String,
        _ arguments: String? = nil,
        parent: Int32 = 1,
        state: String = "S",
        memory: UInt64 = 1_000_000,
        argv: [String] = []
    ) -> ProcessSample {
        ProcessSample(
            pid: pid,
            ppid: parent,
            uid: getuid(),
            pcpu: 0,
            rssKiB: 0,
            state: state,
            elapsed: "01:30",
            arguments: arguments ?? path,
            identity: ProcessIdentity(pid: pid, startTime: 1, executablePath: path),
            memoryBytes: memory,
            cpuPercentDelta: 0,
            diskIOBytesDelta: 0,
            argv: argv
        )
    }
}
