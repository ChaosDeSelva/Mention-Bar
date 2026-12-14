import Darwin
import Foundation

enum GmailIMAP {
    private struct Input: Encodable {
        let mode: String
        let address: String
        let password: String
        let since: TimeInterval
        var threads: [String]? = nil
    }

    private struct Row: Decodable {
        let id: String
        let title: String
        let detail: String
        let url: URL
        let date: TimeInterval
    }

    private struct Reply: Decodable {
        let ok: Bool?
        let mentions: [Row]?
        let threads: [String: [Gmail.ActivityMessage]]?
        let error: String?
    }

    static func verify(address: String, appPassword: String) async throws {
        try await verify(address: address, appPassword: appPassword, helper: bundledHelper(), timeout: .seconds(45))
    }

    static func verify(address: String, appPassword: String, helper: URL, timeout: Duration) async throws {
        let input = Input(mode: "verify", address: address, password: appPassword, since: 0)
        let reply = try await request(input, helper: helper, timeout: timeout)
        guard reply.ok == true else { throw ProviderFailure("Gmail did not confirm the connection.") }
    }

    static func fetch(since: Date, address: String, appPassword: String) async throws -> [Mention] {
        let input = Input(mode: "fetch", address: address, password: appPassword, since: since.timeIntervalSince1970)
        let reply = try await request(input, helper: bundledHelper(), timeout: .seconds(150))
        guard let rows = reply.mentions else { throw ProviderFailure("Gmail returned an incomplete inbox.") }
        return try rows.map { row in
            guard row.url.scheme == "https", row.url.host == "mail.google.com" else {
                throw ProviderFailure("Gmail returned an invalid thread link.")
            }
            return Mention(id: row.id, source: .email, title: row.title, detail: row.detail, url: row.url,
                           date: Date(timeIntervalSince1970: row.date))
        }
    }

    static func activities(_ rows: [Mention], address: String, appPassword: String) async throws -> [String: AlertActivity] {
        let targets = Gmail.targets(rows, address: address)
        let ids = Set(targets.map(\.thread)).filter { !$0.isEmpty && $0.count <= 16 && UInt64($0, radix: 16) != nil }
        guard !ids.isEmpty else { return [:] }
        var messages: [String: [Gmail.ActivityMessage]] = [:]
        let sorted = ids.sorted()
        for start in stride(from: 0, to: sorted.count, by: 100) {
            var input = Input(mode: "activities", address: address, password: appPassword, since: 0)
            input.threads = Array(sorted[start..<min(start + 100, sorted.count)])
            let reply = try await request(input, helper: bundledHelper(), timeout: .seconds(150))
            guard let threads = reply.threads else { throw ProviderFailure("Gmail returned incomplete reply history.") }
            messages.merge(threads) { _, new in new }
        }
        return Gmail.replyActivities(targets, messages: messages, address: address)
    }

    private static func bundledHelper() throws -> URL {
        guard let url = Bundle.main.url(forResource: "gmail_imap", withExtension: "py") else {
            throw ProviderFailure("Reinstall MentionBar to restore its Gmail helper.")
        }
        return url
    }

    private static func request(_ input: Input, helper: URL, timeout: Duration) async throws -> Reply {
        let payload = try JSONEncoder().encode(input)
        let result = try await withThrowingTaskGroup(of: Data.self) { group in
            group.addTask(priority: .utility) { try await run(helper: helper, payload: payload) }
            group.addTask {
                try await Task.sleep(for: timeout)
                throw ProviderFailure("Gmail took too long to respond. Try again.")
            }
            defer { group.cancelAll() }
            guard let first = try await group.next() else { throw CancellationError() }
            return first
        }
        guard let reply = try? JSONDecoder().decode(Reply.self, from: result) else {
            throw ProviderFailure("The Gmail helper returned an unreadable reply.")
        }
        if let error = reply.error {
            guard input.password.isEmpty || !error.contains(input.password) else {
                throw ProviderFailure("Gmail could not complete the request.")
            }
            throw ProviderFailure(error)
        }
        return reply
    }

    private static func run(helper: URL, payload: Data) async throws -> Data {
        try Task.checkCancellation()
        let child = Process()
        let input = Pipe(), output = Pipe()
        let writer = input.fileHandleForWriting
        let reader = output.fileHandleForReading
        child.executableURL = URL(fileURLWithPath: "/usr/bin/python3")
        child.arguments = ["-I", helper.path]
        child.standardInput = input
        child.standardOutput = output
        child.standardError = FileHandle.nullDevice
        // A cancelled or failed helper may close its input before the request is written.
        guard fcntl(writer.fileDescriptor, F_SETNOSIGPIPE, 1) == 0 else {
            throw ProviderFailure("Could not open the local Gmail connection.")
        }
        do { try child.run() } catch {
            throw ProviderFailure("Could not start the local Gmail helper. Check that Python 3 is available.")
        }
        let data: Data = try await withTaskCancellationHandler {
            try await withCheckedThrowingContinuation { continuation in
                DispatchQueue.global(qos: .utility).async {
                    defer { try? reader.close() }
                    do {
                        try writer.write(contentsOf: payload)
                        try writer.close()
                        let result = try reader.readToEnd() ?? Data()
                        child.waitUntilExit()
                        guard child.terminationStatus == 0 else {
                            throw ProviderFailure("The local Gmail helper stopped before it finished.")
                        }
                        continuation.resume(returning: result)
                    } catch {
                        try? writer.close()
                        stop(child)
                        child.waitUntilExit()
                        continuation.resume(throwing: ProviderFailure("The local Gmail helper stopped before it finished."))
                    }
                }
            }
        } onCancel: {
            stop(child)
        }
        try Task.checkCancellation()
        return data
    }

    private static func stop(_ process: Process) {
        if process.isRunning { kill(process.processIdentifier, SIGKILL) }
    }
}
