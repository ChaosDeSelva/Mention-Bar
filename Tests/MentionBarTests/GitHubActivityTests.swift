import Foundation
import Testing
@testable import MentionBar

struct GitHubActivityTests {
    private func alert(_ id: String, path: String = "pull/8") -> Mention {
        Mention(id: id, source: .github, title: "Example", detail: "Review requested",
                url: URL(string: "https://github.com/org/repo/\(path)"), date: Date(timeIntervalSince1970: 2_000_000_000))
    }

    private let fixture = #"""
      {"data":{"viewer":{"login":"me"},"r0":{"item":{
        "state":"OPEN","headRefOid":"new",
        "reviewRequests":{"nodes":[{"requestedReviewer":{"login":"me","__typename":"User"}}],"pageInfo":{"hasNextPage":false}},
        "comments":{"nodes":[{"author":{"login":"other"},"date":"2024-01-03T12:00:00Z"}],"pageInfo":{"hasPreviousPage":false}},
        "reviews":{"nodes":[
           {"author":{"login":"Me"},"state":"APPROVED","date":"2024-01-02T12:00:00Z","url":"https://github.com/org/repo/pull/8#r1","commit":{"oid":"old"},
            "comments":{"nodes":[{"author":{"login":"me"},"date":"2024-01-01T12:00:00Z","state":"SUBMITTED","url":"https://github.com/org/repo/pull/8#discussion"},
                                 {"author":{"login":"me"},"date":"2024-01-04T12:00:00Z","state":"PENDING"}],"pageInfo":{"hasPreviousPage":false}}},
           {"author":{"login":"robot","__typename":"Bot"},"state":"CHANGES_REQUESTED","date":"2024-01-02T14:00:00Z","commit":{"oid":"new"},
            "comments":{"nodes":[],"pageInfo":{"hasPreviousPage":false}}},
           {"author":{"login":"me"},"state":"PENDING","date":null,
            "comments":{"nodes":[{"author":{"login":"me"},"date":"2024-01-05T12:00:00Z","state":"PENDING"}],"pageInfo":{"hasPreviousPage":false}}}
         ],"pageInfo":{"hasPreviousPage":false}}
      }}}}
      """#

    @Test func tracksUserAndConfiguredBotAndOutstandingRerequest() async throws {
        let rows = [alert("old"), alert("new")]
        var calls = 0
        let states = try await GitHubActivity.resolve(rows, botLogin: "@Robot[bot]") { args in
            calls += 1
            #expect(args.contains(where: { $0.contains("r0:") && !$0.contains("r1:") }))
            return Data(fixture.utf8)
        }
        #expect(calls == 1)
        let status = try #require(states["old"])
        #expect(states["new"] == status)
        #expect(status.context == "Review still requested")
        #expect(status.isComplete)
        #expect(status.actions.map(\.kind) == [.changesRequested, .approved, .commented])
        #expect(status.actions.first?.isBot == true)
        #expect(status.actions.first?.actor == "robot[bot]")
        #expect(status.actions.last?.isBot == false)
        #expect(status.actions[1].url?.fragment == "r1")
    }

    @Test func distinguishesActualReviewFromNewHeadAndMergedState() async throws {
        let cleared = fixture.replacingOccurrences(of: #"[{"requestedReviewer":{"login":"me","__typename":"User"}}]"#, with: "[]")
        for (json, expected) in [(cleared, "Reviewed an earlier commit"),
                                 (cleared.replacingOccurrences(of: #""state":"OPEN""#, with: #""state":"MERGED""#), "Merged")] {
            let states = try await GitHubActivity.resolve([alert("pr")], botLogin: nil) { _ in Data(json.utf8) }
            let status = try #require(states["pr"])
            #expect(status.context == expected)
            #expect(status.actions.count == 2)
        }
    }

    @Test func followsCommentPaginationAndRetainsPartialPositiveEvidenceOnFailure() async throws {
        let partial = fixture.replacingOccurrences(of: #""2024-01-03T12:00:00Z"}],"pageInfo":{"hasPreviousPage":false}"#,
                                                   with: #""2024-01-03T12:00:00Z"}],"pageInfo":{"hasPreviousPage":true}"#)
        for offline in [false, true] {
            let states = try await GitHubActivity.resolve([alert("pr")], botLogin: nil) { args in
                if args.first == "graphql" { return Data(partial.utf8) }
                #expect(args.contains("--paginate"))
                #expect(args.contains("/repos/org/repo/issues/8/comments?per_page=100"))
                if offline { throw ProviderFailure("Unavailable") }
                return Data(#"[[{"author":{"login":"me"},"date":"2024-01-03T12:00:00Z","url":"https://github.com/org/repo/pull/8#reply"}]]"#.utf8)
            }
            let status = try #require(states["pr"])
            #expect(status.isComplete == !offline)
            #expect(status.actions.contains(where: { $0.kind == .replied }) == !offline)
            #expect(status.actions.contains(where: { $0.kind == .approved }))
        }
    }

    @Test func doesNotMisattributeSharedLoginOrReportUnobservableActivity() async throws {
        let states = try await GitHubActivity.resolve([alert("pr"), alert("unsupported", path: "discussions/9")], botLogin: "ME") { _ in
            Data(fixture.utf8)
        }
        #expect(states["pr"]?.actions.allSatisfy { !$0.isBot } == true)
        #expect(states["unsupported"] == nil)
    }
}
