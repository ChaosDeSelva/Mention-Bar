import Foundation
import Testing
@testable import MentionBar

struct NotificationQueueTests {
    let now = Date(timeIntervalSince1970: 1_800_000_000)

    private func mention(_ id: String, source: Source = .github) -> Mention {
        Mention(id: id, source: source, title: id, detail: "", url: nil, date: now)
    }

    @Test func restartAfterReceivingKeepsOriginalBatchAndSubsequentPollDoesNotDuplicateIt() throws {
        var inbox = Inbox(firstRun: now)
        let first = mention("first"), second = mention("second")
        _ = inbox.receive([first, first, second], from: .github, started: now, via: "GitHub")
        let batch = try #require(inbox.pendingNotifications.first)
        var restored = try JSONDecoder().decode(Inbox.self, from: JSONEncoder().encode(inbox))
        _ = restored.receive([first, second], from: .github, started: now, via: "GitHub")
        #expect(restored.pendingNotifications.count == 1)
        #expect(restored.pendingNotifications.first?.id == batch.id)
        #expect(restored.pendingNotifications.first?.mentionIDs == ["first", "second"])
        restored.pendingNotifications.removeAll { $0.id == batch.id }
        _ = restored.receive([first, second], from: .github, started: now, via: "GitHub")
        #expect(restored.pendingNotifications.isEmpty)
        #expect(restored.unreadIDs == ["first", "second"])
    }

    @Test func upgradingAnExistingInboxDoesNotSendBannersForOldUnreadRows() throws {
        let old = mention("old"), new = mention("new")
        let legacy = Inbox(firstRun: now, rows: [old], unreadIDs: [old.id])
        let saved = try JSONEncoder().encode(legacy)
        var json = try #require(JSONSerialization.jsonObject(with: saved) as? [String: Any])
        json.removeValue(forKey: "pendingNotifications")
        var restored = try JSONDecoder().decode(Inbox.self, from: JSONSerialization.data(withJSONObject: json))
        #expect(restored.pendingNotifications.isEmpty)
        _ = restored.receive([old, new], from: .github, started: now, via: "GitHub")
        #expect(restored.pendingNotifications.first?.mentionIDs == [new.id])
    }

    @Test func readingResettingAndExpiryDropOnlyTheAffectedPendingMentions() throws {
        var inbox = Inbox(firstRun: now)
        _ = inbox.receive([mention("g1"), mention("g2")], from: .github, started: now, via: "GitHub")
        _ = inbox.receive([mention("s1", source: .slack)], from: .slack, started: now, via: "Slack")
        let batch = try #require(inbox.pendingNotifications.first)
        inbox.markRead("g1")
        inbox.reset(.slack)
        #expect(inbox.pendingNotifications.count == 1)
        #expect(inbox.pendingNotifications.first?.id == batch.id)
        #expect(inbox.pendingNotifications.first?.mentionIDs == ["g2"])
        var readAll = inbox
        readAll.markAllRead()
        #expect(readAll.pendingNotifications.isEmpty)
        inbox.prunePendingNotifications(at: now.addingTimeInterval(31 * 86_400))
        #expect(inbox.pendingNotifications.isEmpty)
    }
}
