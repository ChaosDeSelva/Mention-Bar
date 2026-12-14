import Foundation
import Testing
@testable import MentionBar

struct SlackDMIntentTests {
    private let pr = "https://github.com/Acme/Widget/pull/42"
    private let ticket = "https://linear.app/acme/issue/OPS-82/fix-retries"
    private let doc = "https://linear.app/acme/document/rollout-deadbeef1234"

    private func request(_ action: SlackDMAction, _ raw: String) -> SlackDMRequest {
        SlackDMRequest(action: action, url: SlackDMIntent.targetURL(raw))
    }

    @Test func directMessagesUseTheAskAndNotJustTheLinkType() {
        #expect(SlackDMIntent.requests(in: "Could you code review <\(pr)/files|my change>?") == [request(.review, pr)])
        #expect(SlackDMIntent.requests(in: "Can you read this PR \(pr), no review needed.") == [request(.read, pr)])
        #expect(SlackDMIntent.requests(in: "Would love your eyes on this one: \(pr)") == [request(.review, pr)])
        #expect(SlackDMIntent.requests(in: "Would you take a look at \(ticket)?") == [request(.read, ticket)])
        #expect(SlackDMIntent.requests(in: "Please follow up on this ticket \(ticket)") == [request(.followUp, ticket)])
        #expect(SlackDMIntent.requests(in: "Can you take a look at the design?\n\(doc)") == [request(.read, doc)])
        #expect(SlackDMIntent.requests(in: "\(pr)\nWould you mind reviewing this?") == [request(.review, pr)])
        #expect(SlackDMIntent.requests(in: "Please read the release notes") == [SlackDMRequest(action: .read, url: nil)])
    }

    @Test func shorthandAndPolitePhrasingKeepTheRightAction() {
        for body in ["PTAL \(pr)", "Mind checking this one? \(pr)", "can I get eyes on this \(pr)?",
                     "Alex here — would love your thoughts on \(pr)"] {
            #expect(SlackDMIntent.requests(in: body) == [request(.review, pr)], "\(body)")
        }
        #expect(SlackDMIntent.requests(in: "Please read this (no code review needed) \(pr)") == [request(.read, pr)])
        #expect(SlackDMIntent.requests(in: "Can you take a look? \(pr), no code review needed.") == [request(.read, pr)])
        #expect(SlackDMIntent.requests(in: "Could you review this? \(pr). Actually don't review it.").isEmpty)
        #expect(SlackDMIntent.requests(in: "FYI only, no action needed: \(pr)").isEmpty)
        #expect(SlackDMIntent.requests(in: "Read it if you're curious: \(doc)").isEmpty)
    }

    @Test func separatesIndependentAsksAndSkipsContextOnlyLinks() {
        let body = "Could you review \(pr) and read \(ticket)? For context: \(doc)"
        #expect(SlackDMIntent.requests(in: body) == [request(.review, pr), request(.read, ticket)])
        #expect(SlackDMIntent.requests(in: "Read these when you can:\n\(ticket)\n\(doc)") == [request(.read, ticket), request(.read, doc)])
        #expect(SlackDMIntent.requests(in: "Please read \(ticket) and \(ticket).") == [request(.read, ticket)])
    }

    @Test func ignoresInformationalLinksNegatedRequestsAndQuotedContent() {
        for body in [pr, "FYI, here's the change: \(pr)", "I’ll review this tomorrow \(pr)",
                     "Alex asked Maya to review \(pr)", "No need to read \(doc)", "Can you ask Alex to review \(pr)?",
                     "Review is complete: \(pr)", "> Please review \(pr)\nThanks!",
                     "Here's an example: ```please read \(doc)```", "<\(pr)|Please review>"] {
            #expect(SlackDMIntent.requests(in: body).isEmpty, "\(body)")
        }
    }

    @Test func canonicalTargetsExcludeExternalHostsOrUnexpectedPaths() {
        #expect(SlackDMIntent.targetURL(pr + "/files?diff=split#discussion_r12")?.absoluteString == "https://github.com/acme/widget/pull/42")
        #expect(SlackDMIntent.targetURL(ticket)?.absoluteString == "https://linear.app/acme/issue/OPS-82")
        #expect(SlackDMIntent.targetURL("https://linear.app/acme/project/delivery/document/qa-spec-abc") != nil)
        #expect(SlackDMIntent.targetURL("https://linear.app/acme/review/checks-abc") != nil)
        for raw in ["https://github.com.invalid/acme/widget/pull/42", "https://evil.com@github.com/acme/widget/pull/42",
                    "https://linear.app/acme/../document/abc", "https://github.com/acme%2Fbad/widget/pull/42", "http://linear.app/acme/issue/OPS-82",
                    "https://example.com/unrelated", "https://github.com/acme/widget/releases/latest"] {
            #expect(SlackDMIntent.targetURL(raw) == nil)
            #expect(SlackDMIntent.requests(in: "Please read " + raw).isEmpty)
        }
    }
}
