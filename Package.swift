// swift-tools-version: 5.9
import PackageDescription

let package = Package(
    name: "MentionBar",
    platforms: [.macOS(.v14)],
    targets: [
        .executableTarget(name: "MentionBar"),
        .testTarget(name: "MentionBarTests", dependencies: ["MentionBar"])
    ]
)
