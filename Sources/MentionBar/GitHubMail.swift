import Foundation

enum GitHubMail {
    static func ghExecutable() throws -> String {
        let home = FileManager.default.homeDirectoryForCurrentUser.path
        let paths = ["\(home)/.local/bin/gh", "/opt/homebrew/bin/gh", "/usr/local/bin/gh", "\(home)/.homebrew/bin/gh"]
        guard let executable = paths.first(where: FileManager.default.isExecutableFile(atPath:)) else {
            throw ProviderFailure("Install GitHub CLI and sign in with gh auth login.")
        }
        return executable
    }

    static func github(since: Date) async throws -> [Mention] {
        let executable = try ghExecutable()
        let date = ISO8601DateFormatter().string(from: since)
        let endpoint = "/notifications?all=true&since=\(date)&per_page=50"
        let fields = "[.[] | {id, reason, updated_at, repository: .repository.full_name, subject: .subject}] | @json"
        let result = try await run(executable, [
            "api", "--hostname", "github.com", "--method", "GET", "--paginate",
            "-H", "Accept: application/vnd.github+json", "--jq", fields, endpoint
        ])
        guard result.status == 0 else {
            if result.output.contains("HTTP 401") || result.output.contains("gh auth login") ||
                result.output.contains("Bad credentials") {
                throw ProviderFailure("Sign in to GitHub with gh auth login, then check again.")
            }
            if result.output.contains("rate limit") {
                throw ProviderFailure("GitHub rate limit reached. Try again after the limit resets.")
            }
            if result.output.contains("HTTP 403") {
                throw ProviderFailure("GitHub denied notification access. Check your gh login and notifications scope.")
            }
            throw ProviderFailure("GitHub could not be reached. Check your connection and gh auth status.")
        }
        return try result.output.split(separator: "\n").flatMap { try githubMentions(data: Data($0.utf8)) }
    }

    private struct GitHubThread: Decodable {
        struct Subject: Decodable {
            let title: String
            let url: URL?
        }
        let id: String
        let reason: String
        let updated_at: Date
        let repository: String
        let subject: Subject
    }

    static func githubMentions(data: Data) throws -> [Mention] {
        let reasons = ["mention": "Mention", "team_mention": "Team mention",
                       "review_requested": "Review requested", "assign": "Assigned to you"]
        let decoder = JSONDecoder()
        decoder.dateDecodingStrategy = .iso8601
        guard let rows = try? decoder.decode([GitHubThread].self, from: data) else {
            throw ProviderFailure("GitHub returned an unreadable notifications feed.")
        }
        return rows.compactMap { row in
            guard let reason = reasons[row.reason] else { return nil }
            return Mention(id: "github:\(row.id):\(row.reason):\(Int(row.updated_at.timeIntervalSince1970))",
                           source: .github, title: row.subject.title, detail: "\(reason) · \(row.repository)",
                           url: githubURL(row), date: row.updated_at)
        }
    }

    private static func githubURL(_ row: GitHubThread) -> URL? {
        let repository = row.repository.split(separator: "/").map(String.init)
        guard repository.count == 2, repository.allSatisfy({ $0 != "." && $0 != ".." }) else {
            return URL(string: "https://github.com/notifications")
        }
        var path = "/" + repository.joined(separator: "/")
        let api = row.subject.url
        let parts = api?.path.split(separator: "/").map(String.init) ?? []
        let routes = ["issues": "issues", "pulls": "pull", "commits": "commit", "discussions": "discussions"]
        if api?.host == "api.github.com", parts.count == 5, Array(parts.prefix(3)) == ["repos"] + repository,
           let route = routes[parts[3]], parts[4].allSatisfy(\.isHexDigit) {
            path += "/\(route)/\(parts[4])"
        }
        var components = URLComponents()
        components.scheme = "https"
        components.host = "github.com"
        components.path = path
        return components.url
    }

    static func email(since: Date) async throws -> [Mention] {
        let result = try await run("/usr/bin/osascript", [
            "-l", "JavaScript", "-e", mailQuery, String(Int(since.timeIntervalSince1970))
        ])
        guard result.status == 0 else {
            if result.output.contains("-1743") || result.output.localizedCaseInsensitiveContains("not authorized") {
                throw ProviderFailure("Allow MentionBar to access Mail in System Settings → Privacy & Security → Automation.")
            }
            if result.output.contains("NO_MAIL_ACCOUNTS") {
                throw ProviderFailure("Add an email account in Apple Mail, then choose Check now in MentionBar.")
            }
            throw ProviderFailure("Apple Mail could not return inbox messages. Open Mail and check your account.")
        }
        return try mailMentions(data: Data(result.output.utf8))
    }

    private struct MailItem: Decodable {
        let localID: String
        let messageID: String
        let title: String
        let sender: String
        let date: TimeInterval
    }

    static func mailMentions(data: Data) throws -> [Mention] {
        guard let items = try? JSONDecoder().decode([MailItem].self, from: data) else {
            throw ProviderFailure("Apple Mail returned unreadable message details.")
        }
        return items.map { item in
            let mid = item.messageID.trimmingCharacters(in: CharacterSet(charactersIn: "<>").union(.whitespacesAndNewlines))
            let link = "<\(mid)>".addingPercentEncoding(withAllowedCharacters: .alphanumerics)
            return Mention(id: "email:\(mid.isEmpty ? item.localID : mid)", source: .email,
                           title: item.title.isEmpty ? "(No subject)" : item.title,
                           detail: "Direct email · \(item.sender)",
                           url: mid.isEmpty ? nil : link.flatMap { URL(string: "message://\($0)") },
                           date: Date(timeIntervalSince1970: item.date))
        }
    }

    static let mailQuery = #"""
    function run(argv) {
        const mail = Application("com.apple.mail");
        const accounts = mail.accounts.whose({enabled: true})();
        const addresses = new Set();
        function normalized(value) {
            const text = String(value || "");
            const match = text.match(/<([^<>]+)>/);
            return (match ? match[1] : text).trim().toLowerCase();
        }
        for (const account of accounts) {
            for (const value of account.emailAddresses()) addresses.add(normalized(value));
        }
        if (!addresses.size) throw Error("NO_MAIL_ACCOUNTS");
        const since = new Date(Number(argv[0]) * 1000);
        const messages = mail.inbox.messages.whose({_and: [
            {readStatus: false}, {dateReceived: {_greaterThan: since}}
        ]})();
        const matches = [];
        for (const message of messages) {
            const sender = message.sender();
            if (addresses.has(normalized(sender))) continue;
            const direct = message.toRecipients.address().some(value => addresses.has(normalized(value)));
            if (direct) {
                matches.push({localID: String(message.id()), messageID: message.messageId() || "",
                              title: message.subject() || "", sender: sender || "",
                              date: message.dateReceived().getTime() / 1000});
            }
        }
        return JSON.stringify(matches);
    }
    """#

    struct CommandResult: Sendable {
        let status: Int32
        let output: String
    }

    static func run(_ path: String, _ arguments: [String], timeout seconds: TimeInterval = 90) async throws -> CommandResult {
        try await Task.detached(priority: .utility) {
            let task = Process()
            let pipe = Pipe()
            task.executableURL = URL(fileURLWithPath: path)
            task.arguments = arguments
            task.standardInput = FileHandle.nullDevice
            task.standardOutput = pipe
            task.standardError = pipe
            var environment = ProcessInfo.processInfo.environment
            environment["GH_PROMPT_DISABLED"] = "1"
            environment["GH_NO_UPDATE_NOTIFIER"] = "1"
            task.environment = environment
            try task.run()
            let timeout = DispatchWorkItem {
                if task.isRunning { task.terminate() }
            }
            DispatchQueue.global().asyncAfter(deadline: .now() + seconds, execute: timeout)
            defer { timeout.cancel() }
            let data = pipe.fileHandleForReading.readDataToEndOfFile()
            task.waitUntilExit()
            return CommandResult(status: task.terminationStatus, output: String(decoding: data, as: UTF8.self))
        }.value
    }
}
