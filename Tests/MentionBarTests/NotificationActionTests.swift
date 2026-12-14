import Testing
import UserNotifications
@testable import MentionBar

struct NotificationActionTests {
    @Test func singleAndGroupedBannersAcknowledgeOnlyTheirOriginalItemsInTheBackground() throws {
        for ids in [["one"], ["one", "two"]] {
            let content = UNMutableNotificationContent()
            MentionNotificationAction.configure(content, mentionIDs: ids)
            let category = try #require(MentionNotificationAction.categories.first { $0.identifier == content.categoryIdentifier })
            let action = try #require(category.actions.first)
            #expect(action.title == (ids.count == 1 ? "Acknowledge" : "Acknowledge these items"))
            #expect(!action.options.contains(.foreground))
            #expect(MentionNotificationAction(identifier: action.identifier, userInfo: content.userInfo) == .acknowledge(ids))
            #expect(MentionNotificationAction(identifier: UNNotificationDefaultActionIdentifier, userInfo: content.userInfo)
                == .open(ids.count == 1 ? ids.first : nil))
        }
    }

    @Test func oldBannerClicksStillOpenAndDismissalsNeverAcknowledge() {
        let old = ["mentionID": "old"]
        #expect(MentionNotificationAction(identifier: UNNotificationDefaultActionIdentifier, userInfo: old) == .open("old"))
        #expect(MentionNotificationAction(identifier: UNNotificationDefaultActionIdentifier, userInfo: [:]) == .open(nil))
        #expect(MentionNotificationAction(identifier: UNNotificationDismissActionIdentifier, userInfo: old) == nil)
        #expect(MentionNotificationAction(identifier: MentionNotificationAction.acknowledgeIdentifier, userInfo: [:]) == nil)
    }
}
