import Darwin
import Foundation

struct SlackLinkDetails: Codable, Equatable {
    let title: String?
    let status: String?
    let unavailable: Bool

    static let unknown = Self(title: nil, status: nil, unavailable: true)
}

enum SlackLinkLookup {
    private struct Request: Encodable {
        let urls: [String]
        let linearToken: String?
    }

    static func resolve(_ urls: [URL], linearToken: String? = nil) async -> [URL: SlackLinkDetails] {
        var found = Dictionary(urls.map { ($0, SlackLinkDetails.unknown) }, uniquingKeysWith: { first, _ in first })
        var links: [String] = []
        for url in urls where url.absoluteString.utf8.count <= 1024 && !links.contains(url.absoluteString) {
            links.append(url.absoluteString)
            if links.count == 32 { break }
        }
        guard !links.isEmpty, let helper = Bundle.main.url(forResource: "mentionbar_slack_links", withExtension: "py"),
              let input = try? JSONEncoder().encode(Request(urls: links, linearToken: linearToken)),
              let data = await run(helper, input: input),
              let details = try? JSONDecoder().decode([String: SlackLinkDetails].self, from: data) else { return found }
        for url in found.keys {
            if let item = details[url.absoluteString] { found[url] = item }
        }
        return found
    }

    private static func run(_ helper: URL, input: Data) async -> Data? {
        await Task.detached(priority: .utility) { () -> Data? in
            let process = Process(), reader = Pipe(), writer = Pipe()
            process.executableURL = URL(fileURLWithPath: "/usr/bin/python3")
            process.arguments = ["-IB", helper.path]
            process.standardInput = writer
            process.standardOutput = reader
            process.standardError = FileHandle.nullDevice
            let pipe = writer.fileHandleForWriting
            guard fcntl(pipe.fileDescriptor, F_SETNOSIGPIPE, 1) == 0 else { return nil }
            do {
                try process.run()
                try pipe.write(contentsOf: input)
                try pipe.close()
                let data = try reader.fileHandleForReading.readToEnd()
                process.waitUntilExit()
                return process.terminationStatus == 0 ? data : nil
            } catch {
                try? pipe.close()
                if process.isRunning { process.terminate(); process.waitUntilExit() }
                return nil
            }
        }.value
    }
}
