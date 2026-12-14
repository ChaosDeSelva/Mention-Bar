import Foundation
import Testing
@testable import MentionBar

struct InboxTests {
    private let now = Date(timeIntervalSince1970: 1_800_000_000)

    private func mention(_ id: String, _ source: Source = .github, age: TimeInterval = 0) -> Mention {
        Mention(id: id, source: source, title: "Requested your review", detail: "Example", url: nil,
                date: now.addingTimeInterval(-age))
    }

    @Test func repeatedPollAndRelaunchPreserveReadStatus() throws {
        var inbox = Inbox(firstRun: now)
        let event = mention("github:12")
        #expect(inbox.receive([event, event], from: .github, started: now, via: "GitHub").count == 1)
        inbox.markRead(event.id)
        var restored = try JSONDecoder().decode(Inbox.self, from: JSONEncoder().encode(inbox))
        let additions = restored.receive([event], from: .github, started: now.addingTimeInterval(900), via: "GitHub")
        #expect(additions.isEmpty)
        #expect(restored.unreadIDs.isEmpty)
        #expect(restored.pendingNotifications.isEmpty)
        #expect(restored.rows.count == 1)
    }

    @Test func retriesUseEachSourcesLastSuccessfulPoll() {
        var inbox = Inbox(firstRun: now)
        _ = inbox.receive([], from: .github, started: now, via: "Connected")
        let later = now.addingTimeInterval(7200)
        inbox.states[.github]?.kind = .needsAttention
        #expect(inbox.since(.github, at: later) == now.addingTimeInterval(-300))
        #expect(inbox.since(.slack, at: later) == now.addingTimeInterval(-86400))
    }

    @Test func expiryAndAccountChangesRemoveOnlyTheAffectedItems() {
        var inbox = Inbox(firstRun: now)
        _ = inbox.receive([mention("github-expired", age: 31 * 86400), mention("github-current")],
                          from: .github, started: now, via: "GitHub")
        _ = inbox.receive([mention("slack-current", .slack)], from: .slack, started: now, via: "Slack")
        inbox.reset(.slack)
        #expect(inbox.rows.map(\.id) == ["github-current"])
        #expect(inbox.unreadIDs == ["github-current"])
    }

    @Test func existingInboxBackfillsAndRetainsActivityAcrossPollsAndRelaunch() throws {
        let original = mention("github:12")
        var inbox = Inbox(firstRun: now)
        _ = inbox.receive([original], from: .github, started: now, via: "GitHub")
        inbox.unreadIDs.remove(original.id)
        let oldFormat = try JSONEncoder().encode(inbox)
        #expect(!String(decoding: oldFormat, as: UTF8.self).contains("\"activity\""))
        inbox = try JSONDecoder().decode(Inbox.self, from: oldFormat)
        #expect(inbox.activityCandidates(for: .github).map(\.id) == [original.id])

        let review = ActorAction(kind: .approved, actor: "me", isBot: false, date: now, url: nil)
        let activity = AlertActivity(actions: [review], checkedAt: now)
        inbox.applyActivity([original.id: activity], checkedIDs: [original.id], at: now)
        #expect(inbox.receive([original], from: .github, started: now, via: "GitHub").isEmpty)
        let restored = try JSONDecoder().decode(Inbox.self, from: JSONEncoder().encode(inbox))
        #expect(restored.rows.first?.activity?.summary == "You approved")
        #expect(restored.unreadIDs.isEmpty)
    }

    @Test func failedReadPreservesLastKnownEvidenceAndSuccessfulReadReplacesIt() {
        let item = mention("pr")
        let ids: Set<String> = [item.id]
        var inbox = Inbox(rows: [item], unreadIDs: ids)
        let action = ActorAction(kind: .reviewed, actor: "me", isBot: false, date: now, url: nil)
        inbox.applyActivity(["pr": AlertActivity(actions: [action], checkedAt: now)], checkedIDs: ids, at: now)
        let retry = now.addingTimeInterval(900)
        inbox.applyActivity([:], checkedIDs: ids, at: retry)
        inbox.applyActivity([:], checkedIDs: ids, at: retry.addingTimeInterval(900))
        #expect(inbox.rows[0].activity?.preservedFrom == now)
        #expect(inbox.rows[0].activity?.summary == "Last known: You left review feedback")
        #expect(ActivityFilter.unverified.includes(inbox.rows[0]))
        #expect(!ActivityFilter.noneFound.includes(inbox.rows[0]))
        inbox.applyActivity(["pr": AlertActivity(checkedAt: retry)], checkedIDs: ids, at: retry)
        #expect(inbox.rows[0].activity?.summary == "No response found")
        #expect(ActivityFilter.noneFound.includes(inbox.rows[0]))
        #expect(inbox.unreadIDs == ids)
    }

    @Test func oldestChecksRotateAndChangingBotQueuesAllReviewSourcesAgain() {
        let rows = [mention("recent"), mention("older", age: 1), mention("oldest", age: 2),
                    mention("mail", .email), mention("linear", .linear)]
        var inbox = Inbox(rows: rows)
        #expect(inbox.activityCandidates(for: .github, limit: 2).map(\.id) == ["recent", "older"])
        inbox.applyActivity([:], checkedIDs: Set(["recent", "older", "mail", "linear"]), at: now)
        #expect(inbox.rows[0].activity?.summary == "Status unavailable")
        #expect(inbox.activityCandidates(for: .github, limit: 1).first?.id == "oldest")
        inbox.invalidateReviewActivity()
        #expect(inbox.rows.filter { $0.activity != nil }.map(\.id) == ["mail"])
    }

    @Test func partialReviewHistoryKeepsOtherActorsAndReplacesDismissedApproval() {
        let url = URL(string: "https://github.com/example/test/pull/1#pullrequestreview-10")
        let approved = ActorAction(kind: .approved, actor: "owner", isBot: false, date: now, url: url)
        let bot = ActorAction(kind: .commented, actor: "bot", isBot: true, date: now, url: nil)
        var row = mention("pr")
        row.activity = AlertActivity(actions: [approved, bot], checkedAt: now)
        var inbox = Inbox(rows: [row])
        let dismissed = ActorAction(kind: .dismissed, actor: "owner", isBot: false, date: now, url: url)
        let partial = AlertActivity(actions: [dismissed], isComplete: false, checkedAt: now.addingTimeInterval(900))
        inbox.applyActivity(["pr": partial], checkedIDs: ["pr"], at: partial.checkedAt)
        #expect(inbox.rows[0].activity?.actions == [dismissed, bot])
        #expect(inbox.rows[0].activity?.preservedFrom == now)
    }

    @Test func summarySeparatesActorsAndKeepsTheLatestReviewDecisionVisible() {
        let approval = ActorAction(kind: .approved, actor: "me", isBot: false, date: now, url: nil)
        let latest = now.addingTimeInterval(5)
        let comment = ActorAction(kind: .commented, actor: "me", isBot: false, date: latest, url: nil)
        let feedback = ActorAction(kind: .reviewed, actor: "example[bot]", isBot: true, date: latest, url: nil)
        let oldRequest = ActorAction(kind: .changesRequested, actor: "me", isBot: false, date: now.addingTimeInterval(-1), url: nil)
        let status = AlertActivity(actions: [comment, feedback, oldRequest, approval])
        #expect(status.highlights == [approval, feedback])
        var item = mention("thread")
        item.activity = status
        #expect(ActivityFilter.mine.includes(item) && ActivityFilter.bot.includes(item))
    }
}
