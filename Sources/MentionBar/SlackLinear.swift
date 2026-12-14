import Foundation

enum SlackLinear {
    typealias Transport = (URLRequest) async throws -> (Data, URLResponse)

    static func fetch(
        _ source: Source, since: Date, token: String,
        transport: Transport = { try await URLSession.shared.data(for: $0) }
    ) async throws -> [Mention] {
        let credential = token.trimmingCharacters(in: .whitespacesAndNewlines)
        switch source {
        case .slack:
            guard !credential.isEmpty else { throw ProviderFailure("Add a Slack user token with search:read in Settings.") }
            return try await slack(since: since, token: credential, transport: transport)
        case .linear:
            guard !credential.isEmpty else { throw ProviderFailure("Add a read-only Linear personal API key in Settings.") }
            return try await linear(since: since, token: credential, transport: transport)
        default:
            throw ProviderFailure("Unsupported connection.")
        }
    }

    private static func load<T: Decodable>(
        _ request: URLRequest, as type: T.Type, service: String, transport: Transport
    ) async throws -> T {
        let (data, response) = try await transport(request)
        guard let http = response as? HTTPURLResponse else { throw ProviderFailure("\(service) returned an invalid response.") }
        switch http.statusCode {
        case 200..<300: break
        case 401, 403: throw ProviderFailure("\(service) denied access. Check the credential and its read permissions.")
        case 429: throw ProviderFailure("\(service) rate-limited this check. It will retry on the next poll.")
        default: throw ProviderFailure("\(service) returned HTTP \(http.statusCode).")
        }
        do { return try JSONDecoder().decode(type, from: data) }
        catch { throw ProviderFailure("\(service) returned an unexpected response. Please try again.") }
    }

    private struct SlackResponse: Decodable {
        let ok: Bool
        let error: String?
        let user_id: String?
        let team_id: String?
        let bot_id: String?
        let messages: SearchResults?

        struct SearchResults: Decodable {
            let matches: [Match]
            let pagination: Pagination?
            let paging: Paging?
            struct Pagination: Decodable { let page_count: Int }
            struct Paging: Decodable { let pages: Int }
        }
        struct Match: Decodable {
            let channel: Channel
            let ts: String
            let text: String
            let permalink: String
            let user: String?
            let bot_id: String?
            let subtype: String?
            let user_profile: Profile?
            struct Profile: Decodable { let display_name: String?; let real_name: String?; let is_bot: Bool? }
            struct Channel: Decodable { let id: String; let name: String?; let is_im: Bool?; let is_mpim: Bool? }
        }

        func check() throws {
            guard !ok else { return }
            switch error {
            case "missing_scope", "not_allowed_token_type":
                throw ProviderFailure("Slack needs a user OAuth token with the search:read scope.")
            case "invalid_auth", "token_revoked", "token_expired", "account_inactive":
                throw ProviderFailure("Slack rejected this token. Reauthorize the Slack app and update Settings.")
            case "ratelimited":
                throw ProviderFailure("Slack rate-limited this check. It will retry on the next poll.")
            default: throw ProviderFailure("Slack could not complete the check (\(error ?? "unknown error")).")
            }
        }
    }

    private static func slack(since: Date, token: String, transport: Transport) async throws -> [Mention] {
        func call(_ method: String, query: [URLQueryItem] = []) async throws -> SlackResponse {
            var components = URLComponents(string: "https://slack.com/api/\(method)")!
            if !query.isEmpty { components.queryItems = query }
            var request = URLRequest(url: components.url!, cachePolicy: .reloadIgnoringLocalCacheData, timeoutInterval: 30)
            request.httpMethod = query.isEmpty ? "POST" : "GET"
            request.setValue("Bearer \(token)", forHTTPHeaderField: "Authorization")
            let response = try await load(request, as: SlackResponse.self, service: "Slack", transport: transport)
            try response.check()
            return response
        }

        let auth = try await call("auth.test")
        guard let userID = auth.user_id, let teamID = auth.team_id, auth.bot_id == nil else {
            throw ProviderFailure("Use a Slack workspace user token with search:read.")
        }
        // Slack searches by calendar date. Allow for time zone differences at the cutoff.
        let searchDay = since.addingTimeInterval(-2 * 86400).ISO8601Format().prefix(10)
        let marker = "<@\(userID)>"
        var mentions: [String: Mention] = [:]
        for scope in [marker, "is:dm"] {
            for page in 1...30 {
                let response = try await call("search.messages", query: [
                    .init(name: "query", value: "\(scope) after:\(searchDay)"),
                    .init(name: "team_id", value: teamID), .init(name: "count", value: "100"),
                    .init(name: "page", value: String(page)), .init(name: "sort", value: "timestamp"),
                    .init(name: "sort_dir", value: "desc")
                ])
                guard let messages = response.messages, let pages = messages.pagination?.page_count ?? messages.paging?.pages else {
                    throw ProviderFailure("Slack returned an incomplete search page.")
                }
                var reachedCutoff = false
                for item in messages.matches {
                    guard let seconds = Double(item.ts), seconds.isFinite else { throw ProviderFailure("Slack returned an invalid message date.") }
                    let date = Date(timeIntervalSince1970: seconds)
                    if date < since { reachedCutoff = true; continue }
                    guard item.user != userID else { continue }
                    let isDM = item.channel.id.hasPrefix("D") && item.channel.is_im != false && item.channel.is_mpim != true
                    let tagged = item.text.contains(marker) || item.text.contains("<@\(userID)|")
                    guard scope == "is:dm" ? isDM : tagged else { continue }
                    let channel = item.channel.name.map { "#\($0)" } ?? "Slack"
                    let preview = item.text.replacingOccurrences(of: marker, with: "@you")
                    let id = "slack:\(item.channel.id):\(item.ts)"
                    var mention = Mention(id: id, source: .slack, title: "Mention in \(channel)", detail: String(preview.prefix(380)),
                                          url: httpsURL(item.permalink), date: date)
                    if isDM {
                        guard let author = item.user, author.hasPrefix("U") || author.hasPrefix("W"), author != "USLACKBOT",
                              item.bot_id == nil, item.user_profile?.is_bot != true,
                              [nil, "thread_broadcast", "file_share", "me_message"].contains(item.subtype),
                              !item.text.isEmpty else { continue }
                        guard let link = mention.url, let host = link.host, host.hasSuffix(".slack.com"),
                              link.user == nil, link.password == nil, link.port == nil,
                              link.path == "/archives/\(item.channel.id)/p\(item.ts.replacingOccurrences(of: ".", with: ""))" else {
                            throw ProviderFailure("Slack returned a permalink that did not match the direct message.")
                        }
                        let sender = [item.user_profile?.display_name, item.user_profile?.real_name].compactMap { $0 }
                            .first { !$0.isEmpty } ?? author
                        let title = tagged ? mention.title : "Direct message from \(sender)"
                        mention = Mention(id: id, source: .slack, title: title, detail: mention.detail, url: link, date: date,
                                          directMessage: .init(text: item.text, sender: sender, senderID: author, mentionsViewer: tagged))
                    }
                    mentions[id] = mention
                }
                if page >= pages || reachedCutoff { break }
                guard page < 30, !messages.matches.isEmpty else { throw ProviderFailure("Slack search could not be completed. MentionBar will retry.") }
            }
        }
        return mentions.values.sorted { $0.date == $1.date ? $0.id < $1.id : $0.date > $1.date }
    }

    private static let linearQuery = """
    query MentionBarInbox($filter: NotificationFilter!, $after: String) {
      organization { urlKey }
      viewer { id }
      notifications(first: 50, after: $after, filter: $filter, orderBy: createdAt, includeArchived: true) {
        pageInfo { hasNextPage endCursor }
        nodes {
          id category type createdAt actor { name }
          ... on IssueNotification { issue { identifier title url assignee { id } } comment { url } }
          ... on ProjectNotification { project { name url } comment { url } }
        }
      }
    }
    """

    private struct LinearResponse: Decodable {
        let data: Payload?
        let errors: [GraphError]?
        struct GraphError: Decodable { let message: String }
        struct Payload: Decodable {
            let organization: Organization
            let viewer: UserID
            let notifications: Notifications
        }
        struct Organization: Decodable { let urlKey: String }
        struct UserID: Decodable { let id: String }
        struct Notifications: Decodable { let nodes: [Node]; let pageInfo: PageInfo }
        struct PageInfo: Decodable { let hasNextPage: Bool; let endCursor: String? }
        struct Node: Decodable {
            let id: String
            let category: String
            let type: String
            let createdAt: String
            let actor: Actor?
            let issue: Issue?
            let project: Project?
            let comment: Comment?
        }
        struct Actor: Decodable { let name: String }
        struct Issue: Decodable { let identifier: String; let title: String; let url: String; let assignee: UserID? }
        struct Project: Decodable { let name: String; let url: String }
        struct Comment: Decodable { let url: String }
    }

    private static func linear(since: Date, token: String, transport: Transport) async throws -> [Mention] {
        var request = URLRequest(url: URL(string: "https://api.linear.app/graphql")!,
                                 cachePolicy: .reloadIgnoringLocalCacheData, timeoutInterval: 30)
        request.httpMethod = "POST"
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        let authorization = token.hasPrefix("lin_oauth_") ? "Bearer \(token)" : token
        request.setValue(authorization, forHTTPHeaderField: "Authorization")
        let filter = ["createdAt": ["gte": since.ISO8601Format(), "lte": Date().ISO8601Format(.init(includingFractionalSeconds: true))]]
        var cursor: String?
        var seenCursors = Set<String>()
        var mentions: [Mention] = []
        while true {
            var variables: [String: Any] = ["filter": filter]
            variables["after"] = cursor
            request.httpBody = try JSONSerialization.data(withJSONObject: ["query": linearQuery, "variables": variables])
            let response = try await load(request, as: LinearResponse.self, service: "Linear", transport: transport)
            if let error = response.errors?.first { throw ProviderFailure("Linear could not check your inbox. \(error.message)") }
            guard let data = response.data else { throw ProviderFailure("Linear returned an incomplete inbox page.") }
            let inbox = URL(string: "https://linear.app")!.appendingPathComponent(data.organization.urlKey).appendingPathComponent("inbox")
            for item in data.notifications.nodes {
                let action: String
                switch item.category {
                case "mentions": action = "mentioned you"
                case "reviews" where ["pullRequestReviewRequested", "pullRequestReviewRerequested"].contains(item.type):
                    action = "requested your PR review"
                case "assignments" where item.type == "documentSharedWithYou": action = "shared a document with you"
                case "assignments" where item.issue?.assignee?.id == data.viewer.id: action = "assigned you an issue"
                default: continue
                }
                let fractional = Date.ISO8601FormatStyle(includingFractionalSeconds: true)
                guard let date = (try? fractional.parse(item.createdAt)) ?? (try? Date.ISO8601FormatStyle().parse(item.createdAt)) else {
                    throw ProviderFailure("Linear returned an invalid notification date.")
                }
                guard date >= since else { continue }
                let target = item.issue.map { "\($0.identifier) · \($0.title)" } ?? item.project?.name
                    ?? (item.category == "reviews" ? "Pull request review" : "Linear inbox")
                let link = item.comment?.url ?? item.issue?.url ?? item.project?.url
                mentions.append(Mention(id: "linear:\(item.id)", source: .linear,
                                        title: target, detail: "\(item.actor?.name ?? "Someone") \(action)",
                                        url: link.flatMap(httpsURL) ?? inbox, date: date))
            }
            let page = data.notifications.pageInfo
            if !page.hasNextPage { return mentions }
            guard let next = page.endCursor, !next.isEmpty, seenCursors.insert(next).inserted else {
                throw ProviderFailure("Linear returned an invalid inbox cursor.")
            }
            cursor = next
        }
    }


    static func pullRequest(_ row: Mention, url: URL?) -> Mention? {
        guard let url, url.scheme == "https", url.host == "github.com",
              url.user == nil, url.password == nil, url.port == nil,
              url.path.range(of: #"^/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/pull/[1-9][0-9]*$"#, options: .regularExpression) != nil else {
            return nil
        }
        return Mention(id: row.id, source: .github, title: row.title, detail: row.detail, url: url, date: row.date)
    }

    static func activities(
        _ rows: [Mention], source: Source, token: String, botLogin: String? = nil,
        transport: Transport = { try await URLSession.shared.data(for: $0) }
    ) async throws -> [String: AlertActivity] {
        let rows = rows.filter { $0.source == source }
        guard !rows.isEmpty else { return [:] }
        if source == .linear {
            return try await ClaudeFeed.activities(rows, source: source, botLogin: botLogin, linearToken: token)
        }
        guard source == .slack else { throw ProviderFailure("Unsupported activity connection.") }
        func call<T: Decodable>(_ method: String, query: [URLQueryItem] = [], as type: T.Type) async throws -> T {
            var parts = URLComponents(string: "https://slack.com/api/\(method)")!
            if !query.isEmpty { parts.queryItems = query }
            var request = URLRequest(url: parts.url!, cachePolicy: .reloadIgnoringLocalCacheData, timeoutInterval: 20)
            request.setValue("Bearer \(token)", forHTTPHeaderField: "Authorization")
            return try await load(request, as: type, service: "Slack", transport: transport)
        }
        let auth = try await call("auth.test", as: SlackResponse.self)
        try auth.check()
        guard let viewer = auth.user_id, auth.bot_id == nil else { throw ProviderFailure("Slack could not identify your user account.") }
        var results: [String: AlertActivity] = [:]
        for row in rows {
            try Task.checkCancellation()
            results[row.id] = AlertActivity(isComplete: false)
            let fields = row.id.split(separator: ":").map(String.init)
            guard fields.count == 3, fields[0] == "slack", let event = Double(fields[2]),
                  let url = row.url, url.scheme == "https", url.host?.hasSuffix(".slack.com") == true,
                  url.path == "/archives/\(fields[1])/p\(fields[2].replacingOccurrences(of: ".", with: ""))" else { continue }
            let parent = URLComponents(url: url, resolvingAgainstBaseURL: false)?.queryItems?
                .first(where: { $0.name == "thread_ts" })?.value ?? fields[2]
            var query = [URLQueryItem(name: "channel", value: fields[1]), URLQueryItem(name: "ts", value: parent),
                         URLQueryItem(name: "limit", value: "100")]
            var seen = Set<String>()
            var actions: [ActorAction] = []
            var sawMention = false
            var sawParent = false
            do {
                for _ in 0..<20 {
                    let page = try await call("conversations.replies", query: query, as: SlackThread.self)
                    if page.error == "ratelimited" { return results }
                    if page.error == "missing_scope" {
                        results[row.id] = AlertActivity(context: "Grant your Slack user token permission to read this conversation’s history.", isComplete: false)
                        break
                    }
                    guard page.ok, let messages = page.messages else { break }
                    for item in messages {
                        let isRoot = item.ts == parent && (item.thread_ts == nil || item.thread_ts == parent)
                        if isRoot { sawParent = true }
                        if item.ts == fields[2] && (isRoot || item.thread_ts == parent) { sawMention = true }
                        guard item.thread_ts == parent, item.user == viewer, item.bot_id == nil,
                              [nil, "thread_broadcast", "file_share", "me_message"].contains(item.subtype),
                              let timestamp = Double(item.ts), timestamp > event else { continue }
                        let link = url.deletingLastPathComponent().appendingPathComponent("p" + item.ts.replacingOccurrences(of: ".", with: ""))
                        var parts = URLComponents(url: link, resolvingAgainstBaseURL: false)
                        parts?.query = nil
                        actions.append(ActorAction(kind: .replied, actor: viewer, isBot: false,
                                                   date: Date(timeIntervalSince1970: timestamp), url: parts?.url))
                    }
                    guard let cursor = page.response_metadata?.next_cursor, !cursor.isEmpty else {
                        if sawParent && sawMention {
                            let done = page.has_more == false || (page.has_more == nil && page.response_metadata?.next_cursor == "")
                            results[row.id] = AlertActivity(actions: actions, isComplete: done)
                        }
                        break
                    }
                    guard seen.insert(cursor).inserted else { break }
                    query.removeAll { $0.name == "cursor" }
                    query.append(.init(name: "cursor", value: cursor))
                }
            } catch {
                if Task.isCancelled { throw CancellationError() }
                if (error as? ProviderFailure)?.errorDescription?.contains("rate-limited") == true { break }
            }
        }
        return results
    }

    private struct SlackThread: Decodable {
        let ok: Bool
        let error: String?
        let messages: [Message]?
        let has_more: Bool?
        let response_metadata: Metadata?
        struct Metadata: Decodable { let next_cursor: String? }
        struct Message: Decodable {
            let ts: String
            let user: String?
            let thread_ts: String?
            let bot_id: String?
            let subtype: String?
        }
    }

    private static func httpsURL(_ string: String) -> URL? {
        guard let url = URL(string: string), url.scheme?.lowercased() == "https", url.host != nil else { return nil }
        return url
    }
}
