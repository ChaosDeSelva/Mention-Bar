import Foundation

enum ClaudeFeed {
    private struct Row: Decodable {
        let id: String
        let title: String
        let detail: String
        let url: URL
        let date: TimeInterval
        let directMessage: SlackDirectMessage?
    }

    private struct ThreadResult: Decodable {
        let complete: Bool
        let actions: [ActorAction]?
        let pullRequest: URL?
    }

    private struct Reply: Decodable {
        let mentions: [Row]?
        let activities: [String: ThreadResult]?
        let error: String?
    }

    private struct ActivityRequest: Encodable {
        let targets: [Target]
        let linearToken: String?
    }

    private struct Target: Encodable {
        let id: String
        let url: URL?
        let date: TimeInterval
    }

    private static func request(_ source: Source, argument: String, input: Data? = nil) async throws -> Reply {
        guard source == .slack || source == .linear else { throw ProviderFailure("Unsupported Claude connection.") }
        guard let helper = Bundle.main.url(forResource: "claude_feed", withExtension: "py") else {
            throw ProviderFailure("Reinstall MentionBar to restore the Claude connector.")
        }
        return try await Task.detached(priority: .utility) {
            let process = Process()
            let pipe = Pipe()
            let stdin = Pipe()
            process.executableURL = URL(fileURLWithPath: "/usr/bin/python3")
            process.arguments = ["-I", helper.path, source.rawValue, argument]
            process.standardInput = input == nil ? FileHandle.nullDevice : stdin.fileHandleForReading
            process.standardOutput = pipe
            process.standardError = FileHandle.nullDevice
            try process.run()
            if let input {
                try stdin.fileHandleForWriting.write(contentsOf: input)
                try stdin.fileHandleForWriting.close()
            }
            let data = pipe.fileHandleForReading.readDataToEndOfFile()
            process.waitUntilExit()
            let decoder = JSONDecoder()
            decoder.dateDecodingStrategy = .secondsSince1970
            guard process.terminationStatus == 0, let reply = try? decoder.decode(Reply.self, from: data) else {
                throw ProviderFailure("The Claude connector could not run. Check that Python 3 and Claude Code are installed.")
            }
            if let error = reply.error { throw ProviderFailure(error) }
            return reply
        }.value
    }

    static func fetch(_ source: Source, since: Date) async throws -> [Mention] {
        let reply = try await request(source, argument: String(since.timeIntervalSince1970))
        guard let rows = reply.mentions else { throw ProviderFailure("\(source.name) returned an incomplete result.") }
        return rows.map {
            Mention(id: $0.id, source: source, title: $0.title, detail: $0.detail, url: $0.url,
                    date: Date(timeIntervalSince1970: $0.date), directMessage: $0.directMessage)
        }
    }

    static func activities(_ rows: [Mention], source: Source, botLogin: String? = nil, linearToken: String? = nil) async throws -> [String: AlertActivity] {
        let targets = rows.filter { $0.source == source }.map { Target(id: $0.id, url: $0.url, date: $0.date.timeIntervalSince1970) }
        guard !targets.isEmpty else { return [:] }
        let reply = try await request(source, argument: "activity", input: JSONEncoder().encode(ActivityRequest(targets: targets, linearToken: linearToken)))
        guard let statuses = reply.activities else { throw ProviderFailure("\(source.name) returned incomplete activity.") }
        var results: [String: AlertActivity] = [:]
        var reviews: [Mention] = []
        for row in rows {
            guard let status = statuses[row.id] else { continue }
            results[row.id] = AlertActivity(actions: status.actions ?? [], isComplete: status.complete)
            if source == .linear, let review = SlackLinear.pullRequest(row, url: status.pullRequest) { reviews.append(review) }
        }
        if !reviews.isEmpty, let verified = try? await GitHubActivity.resolve(reviews, botLogin: botLogin) {
            results.merge(verified) { _, latest in latest }
        }
        return results
    }
}
