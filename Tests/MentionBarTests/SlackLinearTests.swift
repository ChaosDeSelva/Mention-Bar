import Foundation
import Testing
@testable import MentionBar

struct SlackLinearTests {
    private func reply(_ json: String, to request: URLRequest, status: Int = 200) -> (Data, URLResponse) {
        (Data(json.utf8), HTTPURLResponse(url: request.url!, statusCode: status, httpVersion: nil, headerFields: nil)!)
    }

    @Test func testSlackPaginatesAndOnlyIncludesTheAuthenticatedUsersMentionsSinceCutoff() async throws {
        var paths: [String] = []
        let result = try await SlackLinear.fetch(.slack, since: Date(timeIntervalSince1970: 100), token: "xoxp-fixture") { request in
            let url = try #require(request.url)
            paths.append(url.lastPathComponent)
            #expect(request.value(forHTTPHeaderField: "Authorization") == "Bearer xoxp-fixture")
            if url.lastPathComponent == "auth.test" {
                return self.reply(#"{"ok":true,"user_id":"U1","team_id":"T1"}"#, to: request)
            }
            let items = URLComponents(url: url, resolvingAgainstBaseURL: false)?.queryItems ?? []
            let query = items.first { $0.name == "query" }?.value
            if query?.hasPrefix("is:dm ") == true {
                return self.reply(#"{"ok":true,"messages":{"pagination":{"page_count":1},"matches":[]}}"#, to: request)
            }
            #expect(query?.hasPrefix("<@U1> ") == true)
            let page = items.first { $0.name == "page" }?.value
            let json = page == "1" ? #"""
                {"ok":true,"messages":{"pagination":{"page_count":2},"matches":[
                  {"channel":{"id":"C1","name":"ops"},"ts":"105.0","user":"U2","text":"Hello <@U1>","permalink":"https://app.slack.com/a"},
                  {"channel":{"id":"C1"},"ts":"104.0","user":"U2","text":"Hello <@U10>","permalink":"https://app.slack.com/b"},
                  {"channel":{"id":"C1"},"ts":"103.0","user":"U1","text":"Test <@U1>","permalink":"https://app.slack.com/c"}]}}
                """# : #"""
                {"ok":true,"messages":{"pagination":{"page_count":2},"matches":[
                  {"channel":{"id":"C2"},"ts":"100.0","user":"U2","text":"Hello <@U1>","permalink":"https://app.slack.com/d"},
                  {"channel":{"id":"C2"},"ts":"99.0","user":"U2","text":"Old <@U1>","permalink":"https://app.slack.com/e"}]}}
                """#
            return self.reply(json, to: request)
        }
        #expect(paths == ["auth.test", "search.messages", "search.messages", "search.messages"])
        #expect(result.map(\.id) == ["slack:C1:105.0", "slack:C2:100.0"])
        #expect(result.first?.detail == "Hello @you")
    }

    @Test func untaggedDMMustBeIncomingHumanAndOneToOne() async throws {
        let text = "Can you review <https://github.com/acme/repo/pull/42|this PR>?"
        let result = try await SlackLinear.fetch(.slack, since: Date(timeIntervalSince1970: 100), token: "fixture") { request in
            if request.url?.lastPathComponent == "auth.test" {
                return self.reply(#"{"ok":true,"user_id":"UME","team_id":"TEAM"}"#, to: request)
            }
            let query = URLComponents(url: request.url!, resolvingAgainstBaseURL: false)?.queryItems?.first { $0.name == "query" }?.value
            if query?.hasPrefix("is:dm ") != true {
                return self.reply(#"{"ok":true,"messages":{"pagination":{"page_count":0},"matches":[]}}"#, to: request)
            }
            let data = #"""
                {"ok":true,"messages":{"pagination":{"page_count":1},"matches":[
                 {"channel":{"id":"D1","is_im":true},"user_profile":{"display_name":"Alex"},"user":"UALEX","ts":"110.000000","text":"\#(text)","permalink":"https://acme.slack.com/archives/D1/p110000000"},
                 {"channel":{"id":"G1","is_mpim":true},"user":"UALEX","ts":"109.000000","text":"\#(text)","permalink":"https://acme.slack.com/archives/G1/p109000000"},
                 {"channel":{"id":"D1"},"user":"UME","ts":"108.000000","text":"\#(text)","permalink":"https://acme.slack.com/archives/D1/p108000000"},
                 {"channel":{"id":"D1"},"user":"UBOT","bot_id":"B1","ts":"107.000000","text":"\#(text)","permalink":"https://acme.slack.com/archives/D1/p107000000"}]}}
                """#
            return self.reply(data, to: request)
        }
        #expect(result.map(\.id) == ["slack:D1:110.000000"])
        #expect(result.first?.directMessage?.text == text)
        #expect(result.first?.directMessage?.sender == "Alex")
        #expect(result.first?.directMessage?.mentionsViewer == false)
    }

    @Test func testLinearPreservesCommentsAndOnlyReturnsDirectAssignmentsAndMentions() async throws {
        var requestCount = 0
        let result = try await SlackLinear.fetch(.linear, since: .distantPast, token: "lin_api_fixture") { request in
            requestCount += 1
            #expect(request.value(forHTTPHeaderField: "Authorization") == "lin_api_fixture")
            let bytes = try #require(request.httpBody)
            let body = try #require(JSONSerialization.jsonObject(with: bytes) as? [String: Any])
            let variables = try #require(body["variables"] as? [String: Any])
            #expect(variables["filter"] != nil)
            if requestCount == 2 { #expect(variables["after"] as? String == "next") }
            let nodes = requestCount == 1 ? #"""
                [
                    {"id":"1","category":"mentions","type":"issueMention","createdAt":"2025-01-01T00:00:00.123Z","actor":{"name":"Lin"},"issue":{"identifier":"C-1","title":"Ship","url":"https://linear.app/example/c-1"},"comment":{"url":"https://linear.app/example/c-1#comment-ab"}},
                    {"id":"2","category":"commentsAndReplies","type":"issueNewComment","createdAt":"2025-01-01T00:00:00Z"},
                    {"id":"3","category":"assignments","type":"issueAssignedToYou","createdAt":"2025-01-01T00:00:00Z","issue":{"identifier":"C-2","title":"Mine","url":"https://linear.app/example/c-2","assignee":{"id":"me"}}},
                    {"id":"r","category":"reviews","type":"pullRequestReviewRerequested","createdAt":"2025-01-01T00:00:00Z"},
                    {"id":"c","category":"reviews","type":"pullRequestCommented","createdAt":"2025-01-01T00:00:00Z"},
                    {"id":"4","category":"assignments","type":"issueAssignedToYou","createdAt":"2025-01-01T00:00:00Z","issue":{"identifier":"C-3","title":"Elsewhere","url":"https://linear.app/example/c-3","assignee":{"id":"else"}}}
                ]
                """# : #"[{"id":"5","category":"mentions","type":"issueMention","createdAt":"2025-01-01T00:00:00Z"}]"#
            let page = requestCount == 1 ? #"{"hasNextPage":true,"endCursor":"next"}"# : #"{"hasNextPage":false}"#
            return self.reply(#"{"data":{"viewer":{"id":"me"},"organization":{"urlKey":"example"},"notifications":{"nodes":\#(nodes),"pageInfo":\#(page)}}}"#, to: request)
        }
        #expect(requestCount == 2)
        #expect(result.map(\.id) == ["linear:1", "linear:3", "linear:r", "linear:5"])
        #expect(result.first?.url?.fragment == "comment-ab")
        #expect(result.last?.url?.absoluteString == "https://linear.app/example/inbox")
    }

    @Test func testFailedLaterPageDoesNotReturnPartialSuccess() async throws {
        var checks = 0
        do {
            _ = try await SlackLinear.fetch(.slack, since: .distantPast, token: "abc") { request in
                checks += 1
                switch checks {
                case 1: return self.reply(#"{"ok":true,"user_id":"U1","team_id":"T1"}"#, to: request)
                case 2:
                    return self.reply(#"{"ok":true,"messages":{"paging":{"pages":2},"matches":[{"channel":{"id":"C1"},"ts":"100","text":"<@U1>","permalink":"https://app.slack.com/a"}]}}"#, to: request)
                default: return self.reply("{}", to: request, status: 429)
                }
            }
            Issue.record("A partial poll must preserve the prior cursor.")
        } catch {
            #expect(error.localizedDescription.contains("rate-limited"))
        }
        #expect(checks == 3)
    }

    @Test func slackActivityFollowsExactThreadAndConfirmsCurrentUser() async throws {
        let row = Mention(id: "slack:C1:1720000000.000002", source: .slack, title: "Mention", detail: "",
                          url: URL(string: "https://a.slack.com/archives/C1/p1720000000000002?thread_ts=1720000000.000001"),
                          date: Date(timeIntervalSince1970: 1720000000))
        let result = try await SlackLinear.activities([row], source: .slack, token: "fixture") { request in
            let url = try #require(request.url)
            if url.lastPathComponent == "auth.test" {
                return self.reply(#"{"ok":true,"user_id":"UME"}"#, to: request)
            }
            let items = URLComponents(url: url, resolvingAgainstBaseURL: false)?.queryItems ?? []
            #expect(items.first { $0.name == "ts" }?.value == "1720000000.000001")
            if items.first(where: { $0.name == "cursor" }) == nil {
                return self.reply(#"""
                    {"ok":true,"has_more":true,"response_metadata":{"next_cursor":"next"},"messages":[
                    {"ts":"1720000000.000001","user":"UME"},
                    {"ts":"1720000000.000002","thread_ts":"1720000000.000001","user":"OTHER"}]}
                    """#, to: request)
            }
            return self.reply(#"""
                {"ok":true,"has_more":false,"messages":[
                {"ts":"1720000000.000003","thread_ts":"other","user":"UME"},
                {"ts":"1720000000.000004","thread_ts":"1720000000.000001","user":"UME","bot_id":"B1"},
                {"ts":"1720000000.000005","thread_ts":"1720000000.000001","user":"UME"}]}
                """#, to: request)
        }
        let activity = try #require(result[row.id])
        #expect(activity.isComplete)
        #expect(activity.actions.count == 1)
        #expect(activity.actions.first?.kind == .replied)
        #expect(activity.actions.first?.url?.absoluteString == "https://a.slack.com/archives/C1/p1720000000000005")
    }

    @Test func missingSlackHistoryScopeIsUnavailable() async throws {
        let row = Mention(id: "slack:C1:1720000000.000002", source: .slack, title: "Mention", detail: "",
                          url: URL(string: "https://a.slack.com/archives/C1/p1720000000000002"), date: Date())
        let result = try await SlackLinear.activities([row], source: .slack, token: "fixture") { request in
            self.reply(request.url?.lastPathComponent == "auth.test" ? #"{"ok":true,"user_id":"UME"}"# :
                #"{"ok":false,"error":"missing_scope"}"#, to: request)
        }
        #expect(result[row.id]?.isComplete == false)
        #expect(result[row.id]?.context?.contains("history") == true)
    }
}
