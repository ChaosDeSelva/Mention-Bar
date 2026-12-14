import Foundation
import Testing
@testable import MentionBar

struct SlackDMTriageTests {
    private let now = Date(timeIntervalSince1970: 1_700_000_000)
    private let pr = "https://github.com/org/repo/pull/123"

    private func dm(_ id: String, _ text: String, tagged: Bool = false) -> Mention {
        Mention(id: id, source: .slack, title: tagged ? "Mention in DM" : "Direct message from Alex",
                detail: "Message preview", url: URL(string: "https://example.slack.com/archives/D123/p123"),
                date: now, directMessage: .init(text: text, sender: "Alex", senderID: "U123", mentionsViewer: tagged))
    }

    @Test func keepsBothEntryPointsAndNotifiesOnceEvenWhenTheLinkIsUnavailable() async throws {
        let raw = dm("slack:D123:123", "Can you review this PR? " + pr)
        let rows = await SlackDMTriage.alerts(from: [raw, dm("quiet", "FYI " + pr)], previous: [], now: now) { urls in
            #expect(urls == [URL(string: pr)!])
            return [:]
        }
        let row = try #require(rows.first)
        #expect(rows.count == 1)
        #expect(row.title == "Alex requested a review")
        #expect(row.url == raw.url)
        #expect(row.slackRequests?.first?.url?.absoluteString == pr)
        #expect(row.slackRequests?.first?.action == .review)
        #expect(row.slackRequests?.first?.title == nil)
        #expect(ActivityFilter.directRequests.includes(row))
        let bytes = try JSONEncoder().encode(row)
        #expect(!String(decoding: bytes, as: UTF8.self).contains("directMessage"))
        let saved = try JSONDecoder().decode(Mention.self, from: bytes)
        #expect(row.slackRequests == saved.slackRequests)
        var inbox = Inbox()
        #expect(inbox.receive(rows, from: .slack, started: now, via: "Slack").count == 1)
        #expect(inbox.receive(rows, from: .slack, started: now, via: "Slack").isEmpty)
        #expect(inbox.pendingNotifications.count == 1)
    }

    @Test func preservesOrdinaryTagAndSkipsNonActionableUntaggedDM() async {
        let messages = [dm("tag", "Hello <@ME>", tagged: true), dm("no-tag", "Thanks!")]
        let rows = await SlackDMTriage.alerts(from: messages, previous: [], now: now) { _ in
            Issue.record("Unexpected link lookup")
            return [:]
        }
        #expect(rows.map(\.id) == ["tag"])
        #expect(rows[0].directMessage == nil && rows[0].slackRequests == nil)
    }

    @Test func firstSuccessfulDMScanIncludesADayOnUpgradeAndThenUsesNormalOverlap() {
        var inbox = Inbox()
        inbox.states[.slack] = SourceStatus(lastSuccess: now.addingTimeInterval(-60))
        #expect(inbox.since(.slack, at: now) == now.addingTimeInterval(-86400))
        _ = inbox.receive([], from: .slack, started: now, via: "Slack")
        #expect(inbox.since(.slack, at: now) == now.addingTimeInterval(-300))
    }
}
