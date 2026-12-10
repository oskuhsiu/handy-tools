// swift-tools-version: 6.0
import PackageDescription

let package = Package(
    name: "MessApp",
    platforms: [.macOS(.v14)],
    products: [
        .library(name: "MessCore", targets: ["MessCore"]),
        .executable(name: "MessApp", targets: ["MessApp"])
    ],
    targets: [
        .target(name: "MessCore"),
        .executableTarget(name: "MessApp", dependencies: ["MessCore"]),
        .testTarget(name: "MessCoreTests", dependencies: ["MessCore"]),
        .testTarget(name: "MessAppTests", dependencies: ["MessApp", "MessCore"])
    ]
)
