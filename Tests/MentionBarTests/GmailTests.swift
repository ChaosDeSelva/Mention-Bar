import Foundation
import Testing
@testable import MentionBar

struct GmailTests {
    private let since = Date(timeIntervalSince1970: 2000)
    private let primary = "my.name@gmail.com"

    private func response(_ request: URLRequest, _ object: Any, _ status: Int = 200) throws -> (Data, URLResponse) {
        let url = try #require(request.url)
        #expect(url.host == "gmail.googleapis.com")
        #expect(request.value(forHTTPHeaderField: "Authorization") == "Bearer fixture")
        #expect(request.httpMethod == "GET")
        return (try JSONSerialization.data(withJSONObject: object),
                try #require(HTTPURLResponse(url: url, statusCode: status, httpVersion: nil, headerFields: nil)))
    }

    @Test func pollsUnreadInboxAcrossPagesAndMatchesPrimaryAndAcceptedAliases() async throws {
        var reads: [String] = []
        let results = try await Gmail.fetch(since: since, accessToken: "fixture") { request in
            let url = try #require(request.url)
            let items = URLComponents(url: url, resolvingAgainstBaseURL: false)?.queryItems ?? []
            switch url.lastPathComponent {
            case "profile": return try response(request, ["emailAddress": primary])
            case "sendAs":
                return try response(request, ["sendAs": [
                    ["sendAsEmail":"alias@workspace.test", "verificationStatus":"accepted"],
                    ["sendAsEmail":"pending@workspace.test", "verificationStatus":"pending"]
                ]])
            case "messages":
                #expect(items.filter { $0.name == "labelIds" }.compactMap(\.value) == ["INBOX", "UNREAD"])
                #expect(items.first { $0.name == "q" }?.value == "after:1999")
                if items.contains(where: { $0.name == "pageToken" }) {
                    #expect(url.absoluteString.contains("a%2Bb"))
                    return try response(request, ["messages": ["one","three","four","five","six","seven","eight"].map { ["id":$0] }])
                }
                return try response(request, ["messages":[["id":"one"], ["id":"two"]], "nextPageToken":"a+b"])
            default:
                #expect(items.filter { $0.name == "format" }.first?.value == "metadata")
                #expect(Set(items.filter { $0.name == "metadataHeaders" }.compactMap(\.value)) == ["Subject","To","From"])
                let id = url.lastPathComponent
                reads.append(id)
                var to = primary
                var from = "Jess <sender@example.test>"
                var labels = ["UNREAD", "INBOX"]
                var milliseconds = "2005000"
                switch id {
                case "one": to = #""Doe, Jane" <ignored@test>, Me <MyName+alerts@googlemail.com>"#
                case "two": to = "Team: Me (work) <alias@workspace.test>;"
                case "three": to = "list@workspace.test"
                case "four": to = "pending@workspace.test"
                case "five": from = "Alias <alias@workspace.test>"
                case "six": labels = ["INBOX"]
                case "seven": milliseconds = "1999999"
                case "eight": return try response(request, ["error":[:]], 404)
                default: Issue.record("Unexpected message")
                }
                let headers = [["name":"to","value":to], ["name":"From","value":from], ["name":"Subject","value":"Hello"],
                               ["name":"Cc", "value":primary]]
                return try response(request, ["id":id,"threadId":"thread-1","internalDate":milliseconds,
                                              "labelIds": labels, "payload":["headers":headers]])
            }
        }
        #expect(reads.count == 8)
        #expect(results.map(\.id) == ["gmail:\(primary):one", "gmail:\(primary):two"])
        #expect(results.allSatisfy { $0.url?.absoluteString == "https://mail.google.com/mail/u/?authuser=my.name@gmail.com#inbox/thread-1" })
        #expect(results.first?.detail == "Direct email · Jess <sender@example.test>")
    }

    @Test func authorizationErrorsKeepDistinctRecoveryActions() async {
        for (code, reason, detail) in [(401,"authError","expired"),(403,"insufficientPermissions","read-only"),
                                        (403,"SERVICE_DISABLED","Google Cloud project"),(429,"","rate-limited")] {
            do {
                _ = try await Gmail.fetch(since: since, accessToken: "fixture") { request in
                    try response(request, ["error":["details":[["reason":reason]]]], code)
                }
                Issue.record("Expected a Gmail API error")
            } catch let failure as Gmail.APIError {
                #expect(failure.status == code)
                #expect(failure.localizedDescription.contains(detail))
            } catch {
                Issue.record("Unexpected error \(error)")
            }
        }
    }

    @Test func archivedThreadTracksTheReplyToEachAlert() async throws {
        func row(_ id: String, _ thread: String, _ address: String) -> Mention {
            Mention(id: "gmail:\(address):\(id)", source: .email, title: "Subject", detail: "",
                    url: URL(string: "https://mail.google.com/mail/u/?authuser=\(address)#inbox/\(thread)"), date: since)
        }
        func message(_ id: String, _ time: Int, labels: [String] = [], headers: [String: String] = [:]) -> [String: Any] {
            var fields = headers
            fields["Message-ID"] = "<\(id)@example.test>"
            return ["id": id, "threadId": "abc", "internalDate": String(time * 1000), "labelIds": labels,
                    "payload": ["headers": fields.map { ["name": $0.key, "value": $0.value] }]]
        }
        func reply(_ id: String, _ time: Int, to parent: String, _ recipient: String = "person@example.test",
                   labels: [String] = ["SENT"], extra: [String: String] = [:]) -> [String: Any] {
            var headers = ["In-Reply-To": "<\(parent)@example.test>", "To": recipient, "From": primary]
            headers.merge(extra) { _, replacement in replacement }
            return message(id, time, labels: labels, headers: headers)
        }
        let rows = [row("a", "abc", primary), row("b", "abc", primary), row("c", "abc", primary),
                    row("d", "abc", primary), row("gone", "deleted", primary), row("other", "wrong", "somebody@example.test")]
        let messages = [
            message("a", 2000), message("b", 2020), message("c", 2040), message("d", 2050),
            reply("intermediate", 2010, to: "a", labels: []),
            reply("verified", 2020, to: "intermediate"),
            reply("earlier", 2019, to: "b"), reply("draft", 2022, to: "b", labels: ["DRAFT", "SENT"]),
            reply("incoming", 2023, to: "b", labels: []), reply("self", 2024, to: "b", "alias@example.test"),
            reply("auto", 2025, to: "b", extra: ["Auto-Submitted": "auto-replied"]),
            reply("receipt", 2026, to: "b", extra: ["Content-Type": "multipart/report; report-type=disposition-notification"]),
            reply("unknown", 2040, to: "c", "undisclosed-recipients:;")
        ]
        var requested: [String] = []
        let status = try await Gmail.activities(rows, accessToken: "fixture") { request in
            let url = try #require(request.url)
            requested.append(url.lastPathComponent)
            switch url.lastPathComponent {
            case "profile": return try response(request, ["emailAddress": primary])
            case "sendAs": return try response(request, ["sendAs": [["sendAsEmail": "alias@example.test", "verificationStatus": "accepted"]]])
            case "deleted": return try response(request, ["error": [:]], 404)
            case "abc":
                let query = URLComponents(url: url, resolvingAgainstBaseURL: false)?.queryItems ?? []
                #expect(query.contains(URLQueryItem(name: "format", value: "metadata")))
                #expect(query.contains(URLQueryItem(name: "metadataHeaders", value: "References")))
                return try response(request, ["id": "abc", "messages": messages])
            default: throw ProviderFailure("Wrong account or duplicate query")
            }
        }
        #expect(requested.sorted() == ["abc", "deleted", "profile", "sendAs"])
        let action = try #require(status[rows[0].id]?.actions.first)
        #expect(action.kind == .replied && action.actor == primary && !action.isBot)
        #expect(action.date == Date(timeIntervalSince1970: 2020))
        #expect(status[rows[1].id]?.actions == [] && status[rows[1].id]?.isComplete == true)
        #expect(status[rows[2].id]?.actions == [] && status[rows[2].id]?.isComplete == false)
        #expect(status[rows[3].id]?.actions == [] && status[rows[3].id]?.isComplete == true)
        #expect(status[rows[4].id] == nil && status[rows[5].id] == nil)
    }

    @Test func repeatedPageTokenFailsWithoutReturningPartialResults() async {
        do {
            _ = try await Gmail.fetch(since: since, accessToken: "fixture") { request in
                switch request.url?.lastPathComponent {
                case "profile": return try response(request, ["emailAddress":primary])
                case "sendAs": return try response(request, ["sendAs":[]])
                default: return try response(request, ["nextPageToken":"stuck"])
                }
            }
            Issue.record("Repeated token should fail")
        } catch {
            #expect(error.localizedDescription.contains("page token"))
        }
    }
}
