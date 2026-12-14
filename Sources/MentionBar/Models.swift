import Foundation

enum Source: String, CaseIterable, Codable, Identifiable {
    case github, slack, linear, email
    var id: Self { self }
    var name: String {
        switch self {
        case .github: return "GitHub"
        case .slack: return "Slack"
        case .linear: return "Linear"
        case .email: return "Email"
        }
    }
}

struct Mention: Codable, Identifiable {
    let id: String
    let source: Source
    let title: String
    let detail: String
    let url: URL?
    let date: Date
    var activity: AlertActivity? = nil
    var directMessage: SlackDirectMessage? = nil
    var slackRequests: [SlackActionItem]? = nil

    enum CodingKeys: String, CodingKey {
        case id, source, title, detail, url, date, activity, slackRequests
    }
}

enum ActionKind: String, Codable {
    case replied, commented, reviewed, approved, changesRequested, dismissed

    var verb: String {
        switch self {
        case .replied: return "replied"
        case .commented: return "commented"
        case .reviewed: return "left review feedback"
        case .approved: return "approved"
        case .changesRequested: return "requested changes"
        case .dismissed: return "review dismissed"
        }
    }

    var symbol: String {
        switch self {
        case .replied: return "arrowshape.turn.up.left"
        case .commented, .reviewed: return "text.bubble"
        case .approved: return "checkmark.circle"
        case .changesRequested: return "arrow.uturn.backward.circle"
        case .dismissed: return "minus.circle"
        }
    }

    var isDecision: Bool { self == .approved || self == .changesRequested || self == .dismissed }
}

struct ActorAction: Codable, Equatable {
    let kind: ActionKind
    let actor: String
    let isBot: Bool
    let date: Date
    let url: URL?

    enum EvidenceID: Hashable {
        case link(String, URL)
        case timestamp(String, ActionKind, Date)
    }

    var evidenceID: EvidenceID {
        let login = actor.lowercased()
        if let url { return .link(login, url) }
        return .timestamp(login, kind, date)
    }

    var label: String {
        let who = isBot ? "@\(actor)" : "You"
        if kind == .dismissed { return isBot ? "@\(actor)’s review dismissed" : "Your review was dismissed" }
        return "\(who) \(kind.verb)"
    }
}

struct AlertActivity: Codable, Equatable {
    var actions: [ActorAction] = []
    var context: String? = nil
    var isComplete = true
    var checkedAt = Date()
    var preservedFrom: Date? = nil
    var reviewRevision: ReviewRevision? = nil

    var highlights: [ActorAction] {
        [false, true].compactMap { bot in
            let matching = actions.filter { $0.isBot == bot }
            return matching.filter { $0.kind.isDecision }.max { $0.date < $1.date }
                ?? matching.max { $0.date < $1.date }
        }
    }

    var summary: String {
        let labels = highlights.map(\.label)
        if labels.isEmpty { return isComplete ? "No response found" : "Status unavailable" }
        let result = labels.joined(separator: " · ")
        return preservedFrom == nil ? result : "Last known: " + result
    }
}

struct ProviderFailure: LocalizedError {
    let errorDescription: String?
    init(_ message: String) { errorDescription = message }
}

enum StatusKind: String, Codable { case waiting, checking, healthy, needsAttention }

struct SourceStatus: Codable {
    var message = "Waiting for first check"
    var lastSuccess: Date?
    var kind: StatusKind = .waiting
}

struct PendingNotification: Codable {
    let id: UUID
    let source: Source
    var mentionIDs: Set<String>
}

struct Inbox: Codable {
    var firstRun = Date()
    var rows: [Mention] = []
    var unreadIDs: Set<String> = []
    var states: [Source: SourceStatus] = [:]
    var pendingNotifications: [PendingNotification] = []
    var firstSlackDMCheck: Date? = nil

    func since(_ source: Source, at now: Date) -> Date {
        let cursor = states[source]?.lastSuccess?.addingTimeInterval(-300)
        if source == .slack, firstSlackDMCheck == nil, let cursor {
            return max(min(cursor, now.addingTimeInterval(-86400)), now.addingTimeInterval(-30 * 86400))
        }
        return max(cursor ?? firstRun.addingTimeInterval(-86400), now.addingTimeInterval(-30 * 86400))
    }

    mutating func receive(_ mentions: [Mention], from source: Source, started: Date, via: String) -> [Mention] {
        let cutoff = started.addingTimeInterval(-30 * 86400)
        var byID = Dictionary(rows.filter { $0.date >= cutoff }.map { ($0.id, $0) }, uniquingKeysWith: { a, _ in a })
        var additions: [Mention] = []
        for mention in mentions where mention.source == source && mention.date >= cutoff {
            if byID[mention.id] == nil {
                additions.append(mention)
                unreadIDs.insert(mention.id)
            }
            var updated = mention
            if updated.activity == nil { updated.activity = byID[mention.id]?.activity }
            byID[mention.id] = updated
        }
        rows = byID.values.sorted { $0.date == $1.date ? $0.id < $1.id : $0.date > $1.date }
        unreadIDs.formIntersection(byID.keys)
        retainPendingNotifications(for: unreadIDs)
        if !additions.isEmpty {
            pendingNotifications.append(PendingNotification(id: UUID(), source: source, mentionIDs: Set(additions.map(\.id))))
        }
        states[source] = SourceStatus(message: via, lastSuccess: started, kind: .healthy)
        if source == .slack && firstSlackDMCheck == nil { firstSlackDMCheck = started }
        return additions
    }

    func activityCandidates(for source: Source, limit: Int = 40) -> [Mention] {
        Array(rows.filter { $0.source == source }.sorted { left, right in
            let a = left.activity?.checkedAt ?? .distantPast
            let b = right.activity?.checkedAt ?? .distantPast
            if a != b { return a < b }
            return left.date == right.date ? left.id < right.id : left.date > right.date
        }.prefix(limit))
    }

    mutating func applyActivity(_ results: [String: AlertActivity], checkedIDs: Set<String>, at date: Date) {
        for index in rows.indices where checkedIDs.contains(rows[index].id) {
            let prior = rows[index].activity
            var current = results[rows[index].id] ?? AlertActivity(isComplete: false, checkedAt: date)
            if !current.isComplete, let prior {
                let verified = Set(current.actions.map(\.evidenceID))
                let retained = prior.actions.filter { !verified.contains($0.evidenceID) }
                if !retained.isEmpty {
                    current.actions.append(contentsOf: retained)
                    current.preservedFrom = prior.preservedFrom ?? prior.checkedAt
                }
            }
            rows[index].activity = current
        }
    }

    mutating func invalidateReviewActivity() {
        for i in rows.indices where rows[i].source == .github || rows[i].source == .linear {
            rows[i].activity = nil
        }
    }

    mutating func reset(_ source: Source) {
        if source == .slack { firstSlackDMCheck = nil }
        unreadIDs.subtract(rows.filter { $0.source == source }.map(\.id))
        rows.removeAll { $0.source == source }
        states.removeValue(forKey: source)
        pendingNotifications.removeAll { $0.source == source }
    }

    mutating func markRead(_ id: String) {
        unreadIDs.remove(id)
        retainPendingNotifications(for: unreadIDs)
    }

    mutating func markAllRead() {
        unreadIDs.removeAll()
        pendingNotifications.removeAll()
    }

    mutating func prunePendingNotifications(at date: Date) {
        guard !pendingNotifications.isEmpty else { return }
        let cutoff = date.addingTimeInterval(-30 * 86400)
        let current = Set(rows.lazy.filter { $0.date >= cutoff }.map(\.id))
        retainPendingNotifications(for: unreadIDs.intersection(current))
    }

    private mutating func retainPendingNotifications(for ids: Set<String>) {
        for index in pendingNotifications.indices { pendingNotifications[index].mentionIDs.formIntersection(ids) }
        pendingNotifications.removeAll { $0.mentionIDs.isEmpty }
    }
}

extension Inbox {
    init(from decoder: Decoder) throws {
        let values = try decoder.container(keyedBy: CodingKeys.self)
        firstRun = try values.decode(Date.self, forKey: .firstRun)
        rows = try values.decode([Mention].self, forKey: .rows)
        unreadIDs = try values.decode(Set<String>.self, forKey: .unreadIDs)
        states = try values.decode([Source: SourceStatus].self, forKey: .states)
        pendingNotifications = try values.decodeIfPresent([PendingNotification].self, forKey: .pendingNotifications) ?? []
    }
}
