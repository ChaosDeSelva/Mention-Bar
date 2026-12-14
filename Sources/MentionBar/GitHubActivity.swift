import Foundation

enum GitHubActivity {
    typealias Query = ([String]) async throws -> Data

    private struct Target: Hashable {
        let owner: String
        let repo: String
        let number: Int
        let pull: Bool

        init?(_ url: URL?) {
            guard let url, url.scheme == "https", url.host == "github.com" else { return nil }
            let parts = url.path.split(separator: "/").map(String.init)
            guard parts.count == 4, ["pull", "issues"].contains(parts[2]),
                  let number = Int(parts[3]), number > 0,
                  parts.prefix(2).allSatisfy({ $0.range(of: #"^[a-zA-Z0-9_\-.]+$"#, options: .regularExpression) != nil && $0 != "." && $0 != ".." }) else { return nil }
            (owner, repo, self.number, pull) = (parts[0], parts[1], number, parts[2] == "pull")
        }

        var selection: String {
            let page = "pageInfo { hasPreviousPage }"
            let fields = "author { login __typename } date: createdAt url"
            let pr = """
              headRefOid baseRefOid isDraft
              reviewRequests(first:100) { nodes { requestedReviewer { ... on User { login } ... on Bot { login } __typename } } pageInfo { hasNextPage } }
              reviews(last:40) { nodes { author { login __typename } state date: submittedAt url commit { oid }
                comments(last:15) { nodes { \(fields) state } \(page) } } \(page) }
            """
            return """
              repository(owner:"\(owner)",name:"\(repo)") { item: \(pull ? "pullRequest" : "issue")(number:\(number)) {
                state comments(last:60) { nodes { \(fields) } \(page) } \(pull ? pr : "") } }
            """
        }

        var endpoint: String { "/repos/\(owner)/\(repo)" }
    }

    private struct Actor: Decodable {
        let login: String?
        let __typename: String?
        var name: String? {
            guard let login else { return nil }
            return __typename == "Bot" && !login.hasSuffix("[bot]") ? login + "[bot]" : login
        }
    }
    private struct PageInfo: Decodable { let hasPreviousPage: Bool?; let hasNextPage: Bool? }
    private struct Connection<T: Decodable>: Decodable { let nodes: [T?]; let pageInfo: PageInfo }
    private struct Event: Decodable {
        let author: Actor?
        let date: Date?
        let url: URL?
        let state: String?
        let commit: Commit?
        let comments: Connection<Event>?
    }
    private struct Commit: Decodable { let oid: String? }
    private struct Request: Decodable { let requestedReviewer: Actor? }
    private struct Item: Decodable {
        let state: String
        let headRefOid: String?
        let baseRefOid: String?
        let isDraft: Bool?
        let comments: Connection<Event>?
        let reviews: Connection<Event>?
        let reviewRequests: Connection<Request>?
    }
    private struct Entry: Decodable { let login: String?; let item: Item? }
    private struct GraphError: Decodable {
        let path: [String]?
        private enum CodingKeys: CodingKey { case path }
        init(from decoder: Decoder) throws {
            let container = try decoder.container(keyedBy: CodingKeys.self)
            guard var path = try? container.nestedUnkeyedContainer(forKey: .path), let root = try? path.decode(String.self) else {
                self.path = nil
                return
            }
            self.path = [root]
        }
    }
    private struct Response: Decodable { let data: [String: Entry?]?; let errors: [GraphError]? }

    static func resolve(_ rows: [Mention], botLogin: String?) async throws -> [String: AlertActivity] {
        let executable = try GitHubMail.ghExecutable()
        return try await resolve(rows, botLogin: botLogin) { arguments in
            let result = try await GitHubMail.run(executable, ["api", "--hostname", "github.com"] + arguments)
            // gh can return partial GraphQL data alongside an error for an inaccessible repository.
            if let json = result.output.split(separator: "\n").first(where: { $0.first == "{" || $0.first == "[" }),
               result.status == 0 || arguments.first == "graphql" {
                let lines = result.output.split(separator: "\n").filter { $0.first == "[" || $0.first == "{" }
                return Data((arguments.first == "graphql" ? String(json) : "[" + lines.joined(separator: ",") + "]").utf8)
            }
            throw ProviderFailure("GitHub activity could not be checked. Check your GitHub CLI access and rate limit.")
        }
    }

    static func resolve(_ rows: [Mention], botLogin: String?, query: Query) async throws -> [String: AlertActivity] {
        var grouped: [Target: [String]] = [:]
        for row in rows where row.source == .github {
            if let target = Target(row.url) { grouped[target, default: []].append(row.id) }
        }
        let targets = Array(grouped.keys)
        var result: [String: AlertActivity] = [:]
        let decoder = JSONDecoder()
        decoder.dateDecodingStrategy = .iso8601
        for start in stride(from: 0, to: targets.count, by: 6) {
            try Task.checkCancellation()
            let batch = Array(targets[start..<min(start + 6, targets.count)])
            let fields = batch.enumerated().map { "r\($0.offset): \($0.element.selection)" }.joined(separator: "\n")
            let request = ["graphql", "-f", "query=query MentionBarActivity { viewer { login } \(fields) }", "--jq", "@json"]
            guard let data = try? await query(request), let response = try? decoder.decode(Response.self, from: data),
                  let entries = response.data, let me = entries["viewer"]??.login else { continue }
            for (offset, target) in batch.enumerated() {
                let key = "r\(offset)"
                guard let item = entries[key]??.item else { continue }
                let complete = !(response.errors ?? []).contains { $0.path == nil || $0.path?.first == key }
                let activity = await activity(item, target: target, me: me, bot: botLogin, complete: complete, query: query)
                for id in grouped[target] ?? [] { result[id] = activity }
            }
        }
        if !targets.isEmpty && result.isEmpty { throw ProviderFailure("GitHub did not return activity for these threads.") }
        return result
    }

    private static func allEvents(endpoint: String, projection: String, query: Query) async throws -> [Event] {
        let payload = try await query(["--method", "GET", "--paginate", endpoint + "?per_page=100",
                                       "--jq", "[.[] | {author:{login:.user.login,__typename:.user.type},url:.html_url," + projection + "}] | @json"])
        let decoder = JSONDecoder()
        decoder.dateDecodingStrategy = .iso8601
        return try decoder.decode([[Event]].self, from: payload).flatMap { $0 }
    }

    private static func activity(_ item: Item, target: Target, me: String, bot: String?, complete: Bool, query: Query) async -> AlertActivity {
        var complete = complete && item.comments != nil
        var comments = item.comments?.nodes.compactMap { $0 } ?? []
        var reviews = item.reviews?.nodes.compactMap { $0 } ?? []
        var inline = reviews.filter { $0.state != "PENDING" }.flatMap { $0.comments?.nodes.compactMap { $0 } ?? [] }
        let hasOlderReviews = item.reviews?.pageInfo.hasPreviousPage == true
        let hasOlderInline = reviews.contains { $0.comments?.pageInfo.hasPreviousPage == true }
        if item.comments?.pageInfo.hasPreviousPage == true {
            do {
                comments = try await allEvents(endpoint: "\(target.endpoint)/issues/\(target.number)/comments",
                                               projection: "date:.created_at", query: query)
            } catch { complete = false }
        }
        if hasOlderReviews {
            do {
                reviews = try await allEvents(endpoint: "\(target.endpoint)/pulls/\(target.number)/reviews",
                                              projection: "date:.submitted_at,state,commit:{oid:.commit_id}", query: query)
            } catch { complete = false }
        }
        if hasOlderReviews || hasOlderInline {
            do {
                inline = try await allEvents(endpoint: "\(target.endpoint)/pulls/\(target.number)/comments",
                                             projection: "date:.created_at,state", query: query)
            } catch { complete = false }
        }
        let configuredBot = bot?.trimmingCharacters(in: CharacterSet(charactersIn: "@ ").union(.whitespacesAndNewlines)).lowercased()
        func botFlag(_ actor: Actor?) -> Bool? {
            guard let name = actor?.name?.lowercased() else { return nil }
            if name == me.lowercased() { return false }
            if name == configuredBot { return true }
            return nil
        }
        var actions: [ActorAction] = []
        func record(_ event: Event, _ kind: ActionKind) {
            guard let isBot = botFlag(event.author), let actor = event.author?.name else { return }
            guard let date = event.date else { complete = false; return }
            let url = event.url.flatMap { $0.scheme == "https" && $0.host == "github.com" ? $0 : nil }
            actions.append(ActorAction(kind: kind, actor: actor, isBot: isBot, date: date, url: url))
        }
        comments.forEach { record($0, .replied) }
        inline.filter { $0.state != "PENDING" }.forEach { record($0, .commented) }
        for review in reviews {
            switch review.state {
            case "APPROVED": record(review, .approved)
            case "CHANGES_REQUESTED": record(review, .changesRequested)
            case "COMMENTED": record(review, .reviewed)
            case "DISMISSED": record(review, .dismissed)
            case "PENDING": continue
            default: if botFlag(review.author) != nil { complete = false }
            }
        }
        let requests = item.reviewRequests?.nodes.compactMap { $0?.requestedReviewer }.filter { botFlag($0) != nil } ?? []
        if target.pull && (item.reviews == nil || item.reviewRequests == nil || item.reviewRequests?.pageInfo.hasNextPage == true) { complete = false }
        var context: String?
        if item.state == "MERGED" { context = "Merged" }
        else if item.state == "CLOSED" { context = "Closed" }
        else if let request = requests.first(where: { botFlag($0) == false }) ?? requests.first, let login = request.name {
            let hadReview = reviews.contains { $0.author?.name?.lowercased() == login.lowercased() && $0.state != "PENDING" }
            context = (hadReview ? "Review still requested" : "Review requested") + (botFlag(request) == true ? " from @\(login)" : "")
        } else if let head = item.headRefOid,
                  let lastDecision = reviews.filter({ botFlag($0.author) != nil && ["APPROVED","CHANGES_REQUESTED"].contains($0.state ?? "") })
                    .max(by: { ($0.date ?? .distantPast) < ($1.date ?? .distantPast) }),
                  let reviewed = lastDecision.commit?.oid, reviewed != head {
            context = "Reviewed an earlier commit"
        }
        actions.sort { $0.date > $1.date }
        var result = AlertActivity(actions: actions, context: context, isComplete: complete, checkedAt: Date())
        if let head = item.headRefOid, let base = item.baseRefOid, let draft = item.isDraft {
            result.reviewRevision = ReviewRevision(head: head, base: base, viewer: me, isDraft: draft)
        }
        return result
    }
}
