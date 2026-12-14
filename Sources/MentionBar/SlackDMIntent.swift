import Foundation

enum SlackDMAction: String, Codable, Sendable {
    case review, read, followUp
}

struct SlackDMRequest: Equatable, Sendable {
    let action: SlackDMAction
    let url: URL?
}

enum SlackDMIntent {
    static func targetURL(_ raw: String) -> URL? {
        guard let parts = URLComponents(string: raw), parts.scheme?.lowercased() == "https",
              parts.user == nil, parts.password == nil, parts.port == nil,
              !parts.percentEncodedPath.contains("//"),
              !matches(#"(?i)%2f|%5c|%00"#, parts.percentEncodedPath) else { return nil }
        let path = parts.path.split(separator: "/").map(String.init)
        guard path.allSatisfy({ !$0.isEmpty && $0 != "." && $0 != ".." && matches(#"^[\p{L}\p{N}._~-]+$"#, $0) }),
              let host = parts.host?.lowercased() else { return nil }
        switch host {
        case "github.com", "www.github.com":
            guard path.count >= 4, ["pull", "issues"].contains(path[2]),
                  matches(#"^[a-zA-Z0-9-]+$"#, path[0]), matches(#"^[a-zA-Z0-9_.-]+$"#, path[1]),
                  matches(#"^[1-9][0-9]*$"#, path[3]),
                  path.count == 4 || (path[2] == "pull" && ["files", "commits", "changes", "checks"].contains(path[4]))
            else { return nil }
            return URL(string: "https://github.com/" + path.prefix(4).joined(separator: "/").lowercased())
        case "linear.app", "www.linear.app":
            guard path.count >= 3 else { return nil }
            var target = Array(path.prefix(3))
            switch path[1] {
            case "issue":
                guard matches(#"(?i)^[a-z][a-z0-9_-]*-[1-9][0-9]*$"#, path[2]), path.count <= 4 else { return nil }
                target[2] = path[2].uppercased()
            case "document", "review":
                guard path.count == 3 else { return nil }
            case "project":
                guard path.count == 5, path[3] == "document" else { return nil }
                target = path
            default: return nil
            }
            var result = URLComponents()
            result.scheme = "https"
            result.host = "linear.app"
            result.path = "/" + target.joined(separator: "/")
            return result.url
        default: return nil
        }
    }

    private enum Ask {
        case review, read, look, followUp

        func action(for url: URL?) -> SlackDMAction {
            let path = url?.pathComponents ?? []
            let isReview = (url?.host == "github.com" && path.count == 5 && path[3] == "pull") ||
                (url?.host == "linear.app" && path.count == 4 && path[2] == "review")
            switch self {
            case .review: return isReview || url == nil ? .review : .read
            case .look: return isReview ? .review : .read
            case .read: return .read
            case .followUp: return .followUp
            }
        }
    }

    private static func matches(_ pattern: String, _ text: String) -> Bool {
        text.range(of: pattern, options: .regularExpression) != nil
    }

    private static func intent(_ clause: String) -> Ask? {
        let phrase = clause.lowercased().replacingOccurrences(of: "’", with: "'")
        var words = phrase
            .replacingOccurrences(of: #"^[\s:()\-*•]+"#, with: "", options: .regularExpression)
            .replacingOccurrences(of: #"^(?:(?:then|just|also|and)\s+)+"#, with: "", options: .regularExpression)
        if matches(#"\b(?:read|skim)\b"#, words) {
            words = words.replacingOccurrences(of: #"\bno (?:code )?review (?:needed|required)\b"#, with: "", options: .regularExpression)
        }
        // A sender's own plan or a request directed to someone else doesn't assign the linked work to the reader.
        let senderPlan = #"^(?:i(?:'ll|'ve|'m| will| can| already| just| was| am)|we(?:'ll|'ve|'re| will| already)|(?:he|she|they|someone|somebody)\b)"#
        let reportedAsk = #"\b(?:said|asked|told|requested)\b.*\b(?:to|can|could|would)\s+(?:you\s+)?(?:review|read|check|approve|look)\b"#
        let delegated = #"^(?:can|could|would|will) (?:you|u) (?:please )?(?:ask|tell|remind|have somebody|have someone)\b"#
        let negated = #"\b(?:no (?:need|action|review|response|reply|feedback) (?:to|needed|required)|(?:don't|do not|didn't|already) (?:need to )?(?:review|read|check|approve)|need not|not asking (?:you )?to)\b"#
        guard (!matches(senderPlan, words) || words.hasPrefix("i was wondering if you")),
              !matches(reportedAsk, words), !matches(delegated, words), !matches(negated, words),
              !matches(#"\b(?:if you (?:want|like)|if you(?:'d| would) like|if (?:you are|you're) curious|no action|no rush to (?:respond|reply))\b"#, words) else { return nil }

        let invitations = [
            #"^(?:(?:hey|hi|thanks)\s+\w+[!:\s]+)?(?:can|could|would|will)\s+(?:you|u)\b"#,
            #"^(?:i was wondering if |if )?(?:you|u) (?:could|can|mind)\b"#,
            #"^i(?:'d| would) (?:love|appreciate|like)\b|^(?:it would|it'd) be (?:great|helpful) if you\b"#,
            #"^(?:i |we )?(?:need|want|would love|would appreciate|could use) (?:you|your|a (?:second |quick )?(?:review|pair of eyes))\b"#,
            #"^(?:please|pls|plz|kindly|mind|any chance|(?:can|could) (?:i|we) (?:get|ask)|got (?:a sec|a min|time)|when(?:ever)? you (?:get|have|can)|don't forget to)\b"#,
            #"\b(?:your (?:eyes|feedback|thoughts|input|approval|take)|for your review|second (?:pair|set) of eyes|what do you think|any (?:thoughts|feedback)|does (?:this|it|that) look (?:good|right|ok(?:ay)?) to you)\b"#,
            #"^(?:quick(?:ly)?\s+)?(?:code[- ]review|review|read|skim|give|take|have a look|look|check|approve|sign off|follow up|circle back|update|respond|reply|triage|handle|weigh in|let me know|thoughts|ptal)\b"#
        ]
        guard invitations.contains(where: { matches($0, words) }),
              !matches(#"^(?:review|read|check) (?:is|was|has been|by|from|status|completed|requested|request for|receipts|meant)\b"#, words)
        else { return nil }

        // The first action resolves phrases like "read my code review" without promoting them to review requests.
        let verbs: [(String, Ask)] = [
            (#"\b(?:read(?:ing|\s*it)?|skim(?:ming)?|have a read)\b"#, .read),
            (#"\b(?:code[- ]review|review(?:ing)?|approv(?:e|ing)|sign[- ]off|your approval|give (?:it|this) a \+1)\b"#, .review),
            (#"\b(?:follow[- ]up|circle back|give (?:me|us) (?:an? )?update|status update|update|respond|reply|triage|handle|take (?:this|it) on|let me know (?:when|once)|take (?:the )?(?:next steps?|action))\b"#, .followUp),
            (#"\b(?:(?:take|have|taking|having) (?:another|a) (?:quick )?(?:peek|look)|look (?:at|into|over)|look (?:this|it) over|check(?: (?:this|it))? out|check(?:ing)?|ptal|weigh in|eyes on|feedback|thoughts|your (?:take|input)|what do you think|does (?:this|it|that) look)\b"#, .look)
        ]
        return verbs.compactMap { pattern, ask -> (String.Index, Ask)? in
            words.range(of: pattern, options: .regularExpression).map { ($0.lowerBound, ask) }
        }.min { $0.0 < $1.0 }?.1
    }

    private static let linkPattern = try! NSRegularExpression(
        pattern: #"(?i)<(https?://[^\s<>|]+)(?:\|[^>\n]*)?>|\[[^\]\n]*\]\((https?://[^\s()<>]+)\)|(https?://[^\s<>|]+)"#
    )
    private static let markerPattern = try! NSRegularExpression(pattern: #"\uE000([0-9]+)\uE001"#)

    static func requests(in text: String) -> [SlackDMRequest] {
        var body = text.replacingOccurrences(of: "\u{E000}", with: " ").replacingOccurrences(of: "\u{E001}", with: " ")
        body = body.replacingOccurrences(of: #"(?s)```.*?(?:```|$)|`[^`\n]*(?:`|$)|(?m)^\s*(?:>|&gt;).*?$"#,
                                         with: " ", options: .regularExpression)
        body = body.replacingOccurrences(of: "&amp;", with: "&")
        let input = body as NSString
        let links = linkPattern.matches(in: body, range: NSRange(location: 0, length: input.length))
        var targets = [URL?](repeating: nil, count: links.count)
        let marked = NSMutableString(string: body)
        for (index, link) in links.enumerated().reversed() {
            let captured = (1..<link.numberOfRanges).map { link.range(at: $0) }.first { $0.location != NSNotFound }!
            let raw = input.substring(with: captured)
            let trimmed = raw.replacingOccurrences(of: #"[.,:;!?)}\]\*]+$"#, with: "", options: .regularExpression)
            targets[index] = targetURL(trimmed)
            let punctuation = link.range == captured ? String(raw.dropFirst(trimmed.count)) : ""
            marked.replaceCharacters(in: link.range, with: " \u{E000}\(index)\u{E001} " + punctuation)
        }

        let separated = (marked as String).replacingOccurrences(
            of: #"(?i)[.!?]+(?:\s+|$)|[,;\n]+|\s+[—–-]\s+|\s+(?:but|instead|whereas)\s+|\s+(?:and|then)\s+(?=(?:please |can you |could you |just )?(?:review|read|skim|check|follow up|look at|for context)\b)|\s+(?=(?:for (?:context|reference)|just fyi)\s*[:\uE000])"#,
            with: "\n", options: .regularExpression)
        var result: [SlackDMRequest] = []
        var inherited: Ask?
        var pending: [URL] = []
        var standalone: Ask?
        var previousLinks: [URL] = []
        for part in separated.components(separatedBy: "\n") {
            let clause = part.trimmingCharacters(in: .whitespacesAndNewlines)
            guard !clause.isEmpty else { continue }
            let ns = clause as NSString
            let ids = markerPattern.matches(in: clause, range: NSRange(location: 0, length: ns.length))
                .compactMap { Int(ns.substring(with: $0.range(at: 1))) }
            let urls = ids.compactMap { targets[$0] }
            let prose = markerPattern.stringByReplacingMatches(in: clause, range: NSRange(location: 0, length: ns.length), withTemplate: " ")
                .trimmingCharacters(in: .whitespaces)
            let linkList = !ids.isEmpty && matches(#"(?i)^(?:(?:and|or|the|here|here's|is|are|pr|prs|ticket|issue|doc|link|this|one|also|plus|it|that)\b|[\s:&+()\-])*$"#, prose)
            if ids.isEmpty && matches(#"(?i)^(?:actually\s+)?(?:no (?:code )?review (?:needed|required)|(?:please )?(?:don't|don’t|do not) (?:code[- ]?)?review|no need to (?:code )?review)\b"#, prose) {
                if let previous = inherited, previous == .review || previous == .look {
                    result.removeAll { $0.action == .review && $0.url.map(previousLinks.contains) == true }
                    if previous == .look {
                        for url in previousLinks where !result.contains(SlackDMRequest(action: .read, url: url)) {
                            result.append(SlackDMRequest(action: .read, url: url))
                        }
                    }
                    standalone = previous == .look ? .read : nil
                }
                inherited = nil
                continue
            }
            let ask = intent(prose)
            if let chosen = ask ?? (linkList ? inherited : nil) {
                let linked = urls.isEmpty && ids.isEmpty ? pending : urls
                for url in linked {
                    let item = SlackDMRequest(action: chosen.action(for: url), url: url)
                    if !result.contains(item) { result.append(item) }
                }
                previousLinks = linked
                inherited = chosen
                standalone = chosen
                pending = []
            } else {
                inherited = nil
                pending = linkList ? urls : []
            }
        }
        if links.isEmpty, let standalone { return [SlackDMRequest(action: standalone.action(for: nil), url: nil)] }
        return result
    }
}
