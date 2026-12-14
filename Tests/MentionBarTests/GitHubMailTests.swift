import Foundation

import Testing
@testable import MentionBar

struct GitHubMailTests {
    @Test func testReviewRequestOpensPullRequestAndWatchedActivityIsIgnored() throws {
        let page = #"""
        [
          {"id":"123","reason":"review_requested","updated_at":"2025-01-01T12:00:00Z","repository":"acme/chat","subject":{"title":"Fix sync","url":"https://api.github.com/repos/acme/chat/pulls/17"}},
          {"id":"321","reason":"subscribed","updated_at":"2025-01-01T12:15:00Z","repository":"acme/chat","subject":{"title":"Release","url":null}}
        ]
        """#
        let mentions = try GitHubMail.githubMentions(data: Data(page.utf8))
        #expect(mentions.count == 1)
        #expect(mentions.first?.url?.absoluteString == "https://github.com/acme/chat/pull/17")
        #expect(mentions.first?.detail == "Review requested · acme/chat")
    }

    @Test func testDirectMentionsDoNotOpenUntrustedHosts() throws {
        let page = #"[{"id":"1","reason":"mention","updated_at":"2025-01-01T12:00:00Z","repository":"acme/chat","subject":{"title":"Question","url":"https://other.example/repos/acme/chat/issues/1"}}]"#
        let mentions = try GitHubMail.githubMentions(data: Data(page.utf8))
        #expect(mentions.first?.url?.absoluteString == "https://github.com/acme/chat")
    }

    @Test func testAppleMailLinkEncodesMessageIDAndFallsBackToLocalIdentity() throws {
        let messages = #"""
        [
          {"localID":"3","messageID":"<user/123@example.com>","title":"","sender":"Sam","date":12},
          {"localID":"5","messageID":"","title":"Hello","sender":"Jo","date":13}
        ]
        """#
        let mentions = try GitHubMail.mailMentions(data: Data(messages.utf8))
        try #require(mentions.count == 2)
        #expect(mentions[0].id == "email:user/123@example.com")
        #expect(mentions[0].url?.absoluteString.removingPercentEncoding == "message://<user/123@example.com>")
        #expect(mentions[0].title == "(No subject)")
        #expect(mentions[1].id == "email:5")
        #expect(mentions[1].url == nil)
    }

    @Test func testMailFilterRestrictsToUnreadDirectRecipientsAndSkipsSelf() throws {
        let fixture = #"""
        function mockMail() {
            const message = (to, sender) => ({
                sender: () => sender, toRecipients: {address: () => to},
                id: () => 123, messageId: () => "id@example.test", subject: () => "Question",
                dateReceived: () => new Date(10000)
            });
            return {
                accounts: {whose: query => () => query.enabled ? [{emailAddresses: () => ["Me@Example.test"]}] : []},
                inbox: {messages: {whose: query => () => {
                    if (query._and[0].readStatus !== false || Number(query._and[1].dateReceived._greaterThan) !== 1000) {
                        throw Error("Unexpected inbox filter");
                    }
                    return [message(["me@example.test"], "Jo <other@example.test>"),
                            message(["list@example.test"], "Jo <other@example.test>"),
                            message(["me@example.test"], "Myself <ME@EXAMPLE.TEST>")];
                }}}
            };
        }
        """#
        let script = fixture + "\n" + GitHubMail.mailQuery.replacingOccurrences(of: #"Application("com.apple.mail")"#, with: "mockMail()")
        let task = Process(), output = Pipe()
        task.executableURL = URL(fileURLWithPath: "/usr/bin/osascript")
        task.arguments = ["-l", "JavaScript", "-e", script, "1"]
        task.standardOutput = output
        try task.run()
        let data = output.fileHandleForReading.readDataToEndOfFile()
        task.waitUntilExit()
        #expect(task.terminationStatus == 0)
        let mentions = try GitHubMail.mailMentions(data: data)
        #expect(mentions.map(\.id) == ["email:id@example.test"])
    }
}
