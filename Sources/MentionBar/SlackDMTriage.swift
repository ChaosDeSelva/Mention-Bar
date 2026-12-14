import Foundation

struct SlackDirectMessage: Codable {
    let text: String
    let sender: String
    let senderID: String
    var mentionsViewer: Bool? = nil
}

struct SlackActionItem: Codable, Equatable {
    let action: SlackDMAction
    let url: URL?
    var title: String?
    var status: String?
    var checkedAt: Date?

    var label: String {
        switch action {
        case .read: return "Read"
        case .review: return "Review"
        case .followUp: return "Follow up"
        }
    }

    var reference: String {
        guard let url else { return "" }
        let parts = url.pathComponents
        if url.host == "github.com", parts.count >= 5 {
            return "\(parts[1])/\(parts[2]) #\(parts[4])"
        }
        if let i = parts.firstIndex(of: "issue"), parts.indices.contains(i + 1) {
            return parts[i + 1].uppercased()
        }
        if parts.contains("review") { return "Linear review" }
        return "Linear document"
    }
}

enum SlackDMTriage {
    typealias Lookup = ([URL]) async -> [URL: SlackLinkDetails]

    static func alerts(from messages: [Mention], previous: [Mention], now: Date, lookup: Lookup) async -> [Mention] {
        var cached: [URL: SlackActionItem] = [:]
        for item in previous.flatMap({ $0.slackRequests ?? [] }) {
            guard let url = item.url, let checkedAt = item.checkedAt, item.title != nil,
                  now.timeIntervalSince(checkedAt) < 900, checkedAt <= now else { continue }
            cached[url] = item
        }
        var rows: [Mention] = []
        var lookupURLs: [URL] = []
        var seen = Set<URL>()
        for row in messages {
            guard let dm = row.directMessage else { rows.append(row); continue }
            let requests = SlackDMIntent.requests(in: dm.text)
            guard !requests.isEmpty else {
                if dm.mentionsViewer == true {
                    var mention = row
                    mention.directMessage = nil
                    rows.append(mention)
                }
                continue
            }
            let items = requests.map { request in
                var item = SlackActionItem(action: request.action, url: request.url)
                if let url = request.url {
                    if let prior = cached[url] {
                        item.title = prior.title
                        item.status = prior.status
                        item.checkedAt = prior.checkedAt
                    } else if seen.insert(url).inserted { lookupURLs.append(url) }
                }
                return item
            }
            let verbs = items.map { $0.action }
            let phrase: String
            if verbs.allSatisfy({ $0 == .read }) { phrase = "asked you to read this" }
            else if verbs.allSatisfy({ $0 == .review }) { phrase = "requested a review" }
            else if verbs.allSatisfy({ $0 == .followUp }) { phrase = "asked you to follow up" }
            else { phrase = "requested several actions" }
            rows.append(Mention(id: row.id, source: .slack, title: "\(dm.sender) \(phrase)",
                                detail: row.detail, url: row.url, date: row.date, slackRequests: items))
        }
        if lookupURLs.isEmpty { return rows }
        let links = await lookup(lookupURLs)
        for i in rows.indices {
            guard var items = rows[i].slackRequests else { continue }
            for j in items.indices {
                guard let url = items[j].url, let link = links[url], !link.unavailable else { continue }
                items[j].title = link.title
                items[j].status = link.status
                items[j].checkedAt = now
            }
            rows[i].slackRequests = items
        }
        return rows
    }
}
