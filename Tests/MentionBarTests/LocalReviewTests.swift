import Foundation
import Testing
@testable import MentionBar

struct LocalReviewTests {
    private let url = "https://github.com/org/repo/pull/12"

    private func review(_ state: LocalReview.State = .ready) -> LocalReview {
        LocalReview(id: "request", url: URL(string: url)!, head: "head", base: "base", viewer: "Reviewer",
                    isDraft: false, inHerdr: true, state: state)
    }

    private func mention(_ url: String? = "https://github.com/Org/Repo/pull/12", source: Source = .github,
                         viewer: String = "reviewer", head: String = "head", base: String = "base",
                         isDraft: Bool = false, context: String? = nil, id: String = "alert",
                         at date: Date = .distantPast) -> Mention {
        let revision = ReviewRevision(head: head, base: base, viewer: viewer, isDraft: isDraft)
        return Mention(id: id, source: source, title: "Fix", detail: "Review requested",
                       url: url.flatMap(URL.init(string:)), date: date,
                       activity: AlertActivity(context: context, reviewRevision: revision))
    }

    @MainActor @Test func gradesBelongToTheReviewedPRRevisionAndAccount() {
        func report(_ id: String, _ time: TimeInterval) -> PRReviewGradeSummary {
            PRReviewGradeSummary(requestID: id, url: URL(string: url)!, head: "head", base: "base",
                                 viewer: "Reviewer", completedAt: time, passes: [])
        }
        let reports = [report("later", 2), report("earlier", 1)]
        #expect(DraftInbox.matchGrades(mention(), among: reports)?.requestID == "later")
        var noRevision = mention()
        noRevision.activity = nil
        for other in [mention(head: "new"), mention(base: "new"), mention(viewer: "else"),
                      mention("https://github.com/org/repo/pull/13"), mention(source: .email), noRevision] {
            #expect(DraftInbox.matchGrades(other, among: reports) == nil)
        }
    }

    @Test func requiresGithubPRAndMatchingAccount() {
        for state: LocalReview.State in [.ready, .reviewing, .posted, .noFindings, .failed] {
            #expect(review(state).applies(to: mention()))
            #expect(!review(state).applies(to: mention(source: .email)))
            #expect(!review(state).applies(to: mention(nil)))
            #expect(!review(state).applies(to: mention("https://github.com/org/repo/pull/13")))
            #expect(!review(state).applies(to: mention(viewer: "colleague")))
        }
    }

    @Test func activeReviewNeedsCurrentRevisionAndOpenPullRequest() {
        for state: LocalReview.State in [.ready, .reviewing] {
            #expect(!review(state).applies(to: mention(head: "new-head")))
            #expect(!review(state).applies(to: mention(base: "new-base")))
            #expect(!review(state).applies(to: mention(isDraft: true)))
            #expect(!review(state).applies(to: mention(context: "Closed")))
            #expect(!review(state).applies(to: mention(context: "Merged")))
        }
    }

    @Test @MainActor func eachNotificationSelectsItsOwnTabOnRepeatedRequests() {
        let row = mention()
        var previous = review(.posted)
        previous.alertID = row.id
        previous.isLatest = false
        var latest = review(.reviewing)
        latest.alertID = "github:321:review_requested:999"
        latest.isLatest = true
        #expect(DraftInbox.match(row, among: [latest, previous]) == previous)
        #expect(DraftInbox.match(row, among: [latest]) == nil)
        #expect(DraftInbox.match(row, among: [review()])?.state == .ready)
    }

    @Test func finishedReviewRetainsItsHistoryWhenRevisionChangesOrPRCloses() {
        for state: LocalReview.State in [.posted, .noFindings, .failed] {
            for context in ["Closed", "Merged"] {
                #expect(review(state).applies(to: mention(head: "new-head", base: "new-base", context: context)))
            }
        }
    }

    @MainActor @Test func repeatedInvitationsOpenTheirOwnReviewSessions() {
        var first = review(.posted)
        first.alertID = "github:1:review_requested:100"
        first.isLatest = false
        var second = review(.ready)
        second.alertID = "github:1:review_requested:200"
        second.isLatest = true
        let rows = [first, second]
        #expect(DraftInbox.match(mention(id: first.alertID!), among: rows) == first)
        #expect(DraftInbox.match(mention(id: second.alertID!), among: rows) == second)
        #expect(DraftInbox.match(mention(at: Date(timeIntervalSince1970: 150)), among: rows) == nil)
        #expect(DraftInbox.match(mention(at: Date(timeIntervalSince1970: 250)), among: rows) == second)
        #expect(DraftInbox.match(mention(viewer: "colleague", id: first.alertID!), among: rows) == nil)
    }
}
