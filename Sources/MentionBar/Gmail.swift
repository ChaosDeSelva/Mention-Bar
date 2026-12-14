import Foundation

enum Gmail {
    typealias Transport = (URLRequest) async throws -> (Data, URLResponse)

    private static let session = URLSession(configuration: .ephemeral)
    private static let live: Transport = { try await session.data(for: $0) }

    struct APIError: LocalizedError {
        let status: Int
        let errorDescription: String?

        fileprivate init(_ status: Int, data: Data) {
            self.status = status
            let google = try? JSONDecoder().decode(ErrorResponse.self, from: data).error
            let reasons = (google?.errors ?? []).map(\.reason) + (google?.details ?? []).compactMap(\.reason)
            switch status {
            case 401:
                errorDescription = "Gmail authorization expired. Reconnect your Google account in Connections."
            case 403 where reasons.contains("accessNotConfigured") || reasons.contains("SERVICE_DISABLED"):
                errorDescription = "Enable the Gmail API in the Google Cloud project for this OAuth client."
            case 403 where reasons.contains("insufficientPermissions") || reasons.contains("ACCESS_TOKEN_SCOPE_INSUFFICIENT"):
                errorDescription = "Reconnect Gmail and grant read-only access to your mailbox."
            case 429,
                 403 where reasons.contains(where: { $0.lowercased().contains("ratelimit") }):
                errorDescription = "Gmail rate-limited this check. MentionBar will try again."
            case 403:
                errorDescription = "Google denied access to Gmail. Check this account’s Gmail and app access settings."
            default:
                errorDescription = "Gmail returned HTTP \(status). MentionBar will try again."
            }
        }
    }

    private struct ErrorResponse: Decodable {
        struct Detail: Decodable { let reason: String? }
        struct Reason: Decodable { let reason: String }
        struct GoogleError: Decodable { let errors: [Reason]?; let details: [Detail]? }
        let error: GoogleError
    }

    private struct Profile: Decodable { let emailAddress: String }
    private struct Aliases: Decodable {
        struct Alias: Decodable { let sendAsEmail: String; let verificationStatus: String? }
        let sendAs: [Alias]
    }
    private struct Page: Decodable {
        struct Item: Decodable { let id: String }
        let messages: [Item]?
        let nextPageToken: String?
    }
    private struct Message: Decodable {
        struct Payload: Decodable {
            struct Header: Decodable { let name, value: String }
            let headers: [Header]?
        }
        let id, threadId, internalDate: String
        let labelIds: [String]?
        let payload: Payload

        func headers(_ name: String) -> [String] {
            (payload.headers ?? []).filter { $0.name.caseInsensitiveCompare(name) == .orderedSame }.map(\.value)
        }
    }

    static func emailAddress(accessToken: String) async throws -> String {
        try await emailAddress(accessToken: accessToken, transport: live)
    }

    private static func emailAddress(accessToken: String, transport: Transport) async throws -> String {
        let profile: Profile = try await get("profile", items: [URLQueryItem(name: "fields", value: "emailAddress")],
                                             token: accessToken, transport: transport)
        guard profile.emailAddress.contains("@") else { throw ProviderFailure("Gmail returned an invalid account address.") }
        return profile.emailAddress
    }

    static func fetch(since: Date, accessToken: String) async throws -> [Mention] {
        try await fetch(since: since, accessToken: accessToken, transport: live)
    }

    static func fetch(since: Date, accessToken: String, transport: Transport) async throws -> [Mention] {
        let email = try await emailAddress(accessToken: accessToken, transport: transport)
        let addresses = try await acceptedAliases(accessToken, transport: transport).union([normalize(email)])

        var results: [Mention] = []
        var seenIDs = Set<String>()
        var seenTokens = Set<String>()
        var next: String?
        repeat {
            // Gmail API search does not expand aliases. Match the To header against this account’s addresses.
            var items = [
                URLQueryItem(name: "q", value: "after:\(Int(since.timeIntervalSince1970.rounded(.down)) - 1)"),
                URLQueryItem(name: "labelIds", value: "INBOX"), URLQueryItem(name: "labelIds", value: "UNREAD"),
                URLQueryItem(name: "fields", value: "messages/id,nextPageToken"), URLQueryItem(name: "maxResults", value: "500")
            ]
            if let next { items.append(URLQueryItem(name: "pageToken", value: next)) }
            let page: Page = try await get("messages", items: items, token: accessToken, transport: transport)
            for ref in page.messages ?? [] where seenIDs.insert(ref.id).inserted {
                guard isID(ref.id) else { throw ProviderFailure("Gmail returned an invalid message ID.") }
                do {
                    var fields = ["To", "From", "Subject"].map { URLQueryItem(name: "metadataHeaders", value: $0) }
                    fields.append(URLQueryItem(name: "format", value: "metadata"))
                    fields.append(URLQueryItem(name: "fields", value: "id,threadId,internalDate,labelIds,payload/headers"))
                    let message: Message = try await get("messages/\(ref.id)", items: fields, token: accessToken, transport: transport)
                    guard message.id == ref.id, isID(message.threadId),
                          let milliseconds = Int64(message.internalDate) else {
                        throw ProviderFailure("Gmail returned incomplete message metadata.")
                    }
                    let received = Date(timeIntervalSince1970: Double(milliseconds) / 1000)
                    let labels = message.labelIds ?? []
                    let senders = message.headers("From")
                    guard received >= since, labels.contains("UNREAD"), labels.contains("INBOX"),
                          message.headers("To").flatMap(mailboxes).contains(where: addresses.contains),
                          !senders.flatMap(mailboxes).contains(where: addresses.contains) else { continue }
                    var link = URLComponents()
                    link.scheme = "https"
                    link.host = "mail.google.com"
                    link.path = "/mail/u/"
                    link.queryItems = [URLQueryItem(name: "authuser", value: email)]
                    link.percentEncodedQuery = link.percentEncodedQuery?.replacingOccurrences(of: "+", with: "%2B")
                    link.fragment = "inbox/\(message.threadId)"
                    let subject = message.headers("Subject").first ?? ""
                    results.append(Mention(id: "gmail:\(email.lowercased()):\(ref.id)", source: .email,
                                           title: subject.isEmpty ? "(No subject)" : subject,
                                           detail: "Direct email · \(senders.first ?? email)", url: link.url, date: received))
                } catch let error as APIError where error.status == 404 {
                    continue // The message may have been deleted after it appeared on a list page.
                }
            }
            next = page.nextPageToken
            if let next, next.isEmpty || !seenTokens.insert(next).inserted {
                throw ProviderFailure("Gmail returned an invalid page token.")
            }
        } while next != nil
        return results
    }

    struct ActivityMessage: Decodable {
        struct Header: Decodable { let name, value: String }
        let id: String
        let timestamp: Double
        let sent: Bool
        let draft: Bool
        let headers: [Header]

        func values(_ name: String) -> [String] {
            headers.filter { $0.name.caseInsensitiveCompare(name) == .orderedSame }.map(\.value)
        }

        var messageIDs: [String] { Self.identifiers(values("Message-ID")) }
        var parentIDs: [String] { Self.identifiers(values("In-Reply-To") + values("References")) }

        private static let idPattern = try! NSRegularExpression(pattern: #"<[^<>\s]+>"#)

        private static func identifiers(_ headers: [String]) -> [String] {
            headers.flatMap { value in
                idPattern.matches(in: value, range: NSRange(value.startIndex..., in: value)).compactMap { match in
                    Range(match.range, in: value).map { String(value[$0]) }
                }
            }
        }

        var isOutgoing: Bool {
            sent && !draft &&
            !values("Auto-Submitted").contains { $0.lowercased().split(separator: ";").first?.trimmingCharacters(in: .whitespaces) != "no" } &&
            !values("Content-Type").contains { $0.lowercased().contains("multipart/report") || $0.lowercased().contains("disposition-notification") }
        }

        var recipients: Set<String> {
            Set((values("To") + values("Cc") + values("Bcc")).flatMap(Gmail.mailboxes).filter { !$0.isEmpty })
        }
    }

    static let replyHeaders = ["Message-ID", "In-Reply-To", "References", "From", "To", "Cc", "Bcc", "Auto-Submitted", "Content-Type"]

    struct Target {
        let row: Mention
        let message: String
        let thread: String
    }

    static func targets(_ rows: [Mention], address: String) -> [Target] {
        let prefix = "gmail:\(address.lowercased()):"
        return rows.compactMap { row in
            guard row.source == .email, row.id.hasPrefix(prefix), let url = row.url,
                  url.scheme == "https", url.host == "mail.google.com",
                  let fragment = url.fragment, fragment.hasPrefix("inbox/") else { return nil }
            let thread = String(fragment.dropFirst("inbox/".count))
            let message = String(row.id.dropFirst(prefix.count))
            guard isID(thread), isID(message) else { return nil }
            return Target(row: row, message: message, thread: thread)
        }
    }

    static func replyActivities(_ targets: [Target], messages: [String: [ActivityMessage]],
                                address: String, aliases: Set<String> = []) -> [String: AlertActivity] {
        var results: [String: AlertActivity] = [:]
        for (threadID, targets) in Dictionary(grouping: targets, by: \.thread) {
            guard let thread = messages[threadID] else { continue }
            var parents: [String: Set<String>] = [:]
            for message in thread {
                for id in message.messageIDs { parents[id, default: []].formUnion(message.parentIDs) }
            }
            let sentAddresses = thread.filter(\.sent).flatMap { $0.values("From").flatMap(mailboxes) }
            let ownAddresses = aliases.union([normalize(address)]).union(sentAddresses)
            let outgoing = thread.filter(\.isOutgoing)
            for target in targets {
                guard let original = thread.first(where: { $0.id == target.message }) else { continue }
                let originalIDs = Set(original.messageIDs)
                var latest: ActivityMessage?
                var complete = true
                for candidate in outgoing where candidate.id != original.id && candidate.timestamp >= original.timestamp {
                    let recipients = candidate.recipients
                    if !recipients.isEmpty && recipients.isSubset(of: ownAddresses) { continue }
                    var pending = candidate.parentIDs
                    var visited = Set<String>()
                    if pending.isEmpty || originalIDs.isEmpty { complete = false; continue }
                    while let id = pending.popLast() {
                        if originalIDs.contains(id) {
                            if recipients.isEmpty { complete = false }
                            else if candidate.timestamp >= (latest?.timestamp ?? -.infinity) { latest = candidate }
                            break
                        }
                        if visited.insert(id).inserted {
                            if let previous = parents[id] { pending.append(contentsOf: previous) }
                            else { complete = false }
                        }
                    }
                }
                let actions = latest.map { sent in
                    [ActorAction(kind: .replied, actor: address, isBot: false,
                                 date: Date(timeIntervalSince1970: sent.timestamp), url: target.row.url)]
                } ?? []
                results[target.row.id] = AlertActivity(actions: actions, isComplete: !actions.isEmpty || complete)
            }
        }
        return results
    }

    static func activities(_ rows: [Mention], accessToken: String) async throws -> [String: AlertActivity] {
        try await activities(rows, accessToken: accessToken, transport: live)
    }

    static func activities(_ rows: [Mention], accessToken: String, transport: Transport) async throws -> [String: AlertActivity] {
        guard !rows.isEmpty else { return [:] }
        let address = try await emailAddress(accessToken: accessToken, transport: transport)
        let targets = targets(rows, address: address)
        guard !targets.isEmpty else { return [:] }
        let aliases = try await acceptedAliases(accessToken, transport: transport)
        struct Thread: Decodable { let id: String; let messages: [Message] }
        var items = replyHeaders.map { URLQueryItem(name: "metadataHeaders", value: $0) }
        items.append(URLQueryItem(name: "format", value: "metadata"))
        items.append(URLQueryItem(name: "fields", value: "id,messages(id,threadId,internalDate,labelIds,payload/headers)"))
        var messages: [String: [ActivityMessage]] = [:]
        for id in Set(targets.map(\.thread)) {
            try Task.checkCancellation()
            do {
                let thread: Thread = try await get("threads/\(id)", items: items, token: accessToken, transport: transport)
                guard thread.id == id else { continue }
                let members = thread.messages.compactMap { m -> ActivityMessage? in
                    guard m.threadId == id, let timestamp = Double(m.internalDate), timestamp.isFinite else { return nil }
                    return ActivityMessage(id: m.id, timestamp: timestamp / 1000, sent: m.labelIds?.contains("SENT") == true,
                                           draft: m.labelIds?.contains("DRAFT") == true,
                                           headers: (m.payload.headers ?? []).map { .init(name: $0.name, value: $0.value) })
                }
                if members.count == thread.messages.count { messages[id] = members }
            } catch let error as APIError where error.status == 404 { continue }
        }
        return replyActivities(targets, messages: messages, address: address, aliases: aliases)
    }

    private static func acceptedAliases(_ token: String, transport: Transport) async throws -> Set<String> {
        let aliases: Aliases = try await get("settings/sendAs", items: [
            URLQueryItem(name: "fields", value: "sendAs(sendAsEmail,verificationStatus)")
        ], token: token, transport: transport)
        return Set(aliases.sendAs.filter { $0.verificationStatus == "accepted" }.map { normalize($0.sendAsEmail) })
    }

    private static func get<T: Decodable>(_ path: String, items: [URLQueryItem], token: String, transport: Transport) async throws -> T {
        var url = URLComponents()
        url.scheme = "https"
        url.host = "gmail.googleapis.com"
        url.path = "/gmail/v1/users/me/" + path
        url.queryItems = items
        // Google's query parser treats raw plus signs as spaces, including in opaque page tokens.
        url.percentEncodedQuery = url.percentEncodedQuery?.replacingOccurrences(of: "+", with: "%2B")
        guard let endpoint = url.url else { throw ProviderFailure("Could not construct the Gmail request.") }
        var request = URLRequest(url: endpoint, cachePolicy: .reloadIgnoringLocalCacheData, timeoutInterval: 30)
        request.setValue("Bearer " + token, forHTTPHeaderField: "Authorization")
        let (data, response) = try await transport(request)
        guard let http = response as? HTTPURLResponse else { throw ProviderFailure("Gmail returned an invalid response.") }
        guard 200..<300 ~= http.statusCode else { throw APIError(http.statusCode, data: data) }
        do { return try JSONDecoder().decode(T.self, from: data) }
        catch { throw ProviderFailure("Gmail returned incomplete mailbox metadata.") }
    }

    private static func isID(_ id: String) -> Bool {
        !id.isEmpty && id.utf8.allSatisfy { (65...90).contains($0) || (97...122).contains($0) ||
            (48...57).contains($0) || $0 == 45 || $0 == 95 }
    }

    private static func normalize(_ address: String) -> String {
        let email = address.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        guard let at = email.lastIndex(of: "@") else { return "" }
        var local = String(email[..<at])
        var domain = String(email[email.index(after: at)...])
        if let plus = local.firstIndex(of: "+") { local = String(local[..<plus]) }
        if domain == "gmail.com" || domain == "googlemail.com" {
            domain = "gmail.com"
            local = local.replacingOccurrences(of: ".", with: "")
        }
        return local + "@" + domain
    }

    private static func mailboxes(_ header: String) -> [String] {
        var addresses: [String] = [], part = ""
        var quoted = false, escaped = false, angle = false, commentDepth = 0
        func finish() {
            var address = part[...]
            if let left = address.firstIndex(of: "<"), let right = address.lastIndex(of: ">"), left < right {
                address = address[address.index(after: left)..<right]
            }
            addresses.append(normalize(String(address)))
            part = ""
        }
        for char in header {
            if escaped {
                if commentDepth == 0 { part.append(char) }
                escaped = false
            } else if char == "\\" && (quoted || commentDepth > 0) {
                escaped = true
            } else if char == "(" && !quoted {
                commentDepth += 1
            } else if commentDepth > 0 {
                if char == ")" { commentDepth -= 1 }
            } else if char == "\"" {
                quoted.toggle()
                part.append(char)
            } else if !quoted && !angle && (char == "," || char == ";" || char == ":") {
                finish()
            } else {
                if !quoted && char == "<" { part = ""; angle = true }
                if !quoted && char == ">" { angle = false }
                part.append(char)
            }
        }
        finish()
        return addresses
    }
}
