import Foundation
import Testing
@testable import MentionBar

struct PRReviewGradesTests {
    @Test func gradeOrderHandlesUngradedAndPlusMinus() throws {
        let text = #"""
        {"requestID":"review","url":"https://github.com/owner/repo/pull/9",
         "head":"head","base":"base","viewer":"me","completedAt":1,
         "passes":[{"dimension":"Security","grade":"A-"},{"dimension":"Architecture","grade":null},
                   {"dimension":"Test coverage","grade":"B+"},{"dimension":"Correctness","grade":"A"}]}
        """#
        let summary = try JSONDecoder().decode(PRReviewGradeSummary.self, from: Data(text.utf8))
        #expect(summary.weakestPass?.dimension == "Test coverage")
    }

    @Test func laterFindingVerificationPreservesTheOriginalGrade() throws {
        let text = #"""
        {"requestID":"review","url":"https://github.com/owner/repo/pull/9",
         "head":"head","base":"base","viewer":"me","completedAt":1,
         "passes":[{"dimension":"Test coverage","grade":"B+","rationale":"Could not locate the delete test.",
           "gaps":["Deletion on an empty source."],"checked":[],
           "findings":[{"title":"Missing deletion test","decision":"disproved","reason":"Covered by an existing test.",
                        "evidence":"indexer_test.go:306"}]}],
         "checks":[{"name":"Tests (isolated loopback)","status":"passed","detail":"Passed.","command":"go test ./indexer"}]}
        """#
        let report = try JSONDecoder().decode(PRReviewGradeReport.self, from: Data(text.utf8))
        let pass = try #require(report.weakestPass)
        #expect(pass.grade == "B+")
        #expect(pass.findings?.first?.disposition == "Ruled out")
        #expect(pass.findings?.first?.evidence == "indexer_test.go:306")
        #expect(report.checks.first?.status == "passed")
        #expect(report.entries.count == 1)
        #expect(report.entry(nil).pass("Test coverage")?.grade == "B+")
    }

    @Test func historySelectionKeepsEachRoundsEvidenceAndAminusAssessment() throws {
        let text = #"""
        {"requestID":"review","url":"https://github.com/owner/repo/pull/9",
         "head":"second","base":"base","viewer":"me","completedAt":40,"currentEntryID":"new",
         "passes":[],"checks":[],"history":[
          {"id":"old","phase":"original","head":"first","base":"base","completedAt":10,
           "passes":[{"dimension":"Test coverage","grade":"B+","rationale":"Open question","gaps":["Missing proof"]}]},
          {"id":"regrade","phase":"verified","head":"first","base":"base","completedAt":20,
           "passes":[{"dimension":"Test coverage","grade":"B+","rationale":"Deletion verified","gaps":[],
                      "targetAminus":["Add the no-copies case."]}],"checks":[]},
          {"id":"new","phase":"verified","head":"second","base":"base","completedAt":40,
           "passes":[{"dimension":"Test coverage","grade":"A-","rationale":"New test covers it","gaps":[],
                      "targetAminus":[]}],"checks":[{"name":"Test","status":"passed","detail":"Passed","command":"go test"}]},
          {"id":"other","phase":"original","head":"third","base":"base","completedAt":50,
           "passes":[{"dimension":"Test coverage","grade":"A","rationale":"Another change","gaps":[]}]}
         ]}
        """#
        let report = try JSONDecoder().decode(PRReviewGradeReport.self, from: Data(text.utf8))
        #expect(report.entry(nil).id == "new")
        #expect(report.entry("removed").id == "new")
        let original = report.entry("old")
        let regraded = report.entry("regrade")
        #expect(original.checks == nil)
        #expect(original.pass("Test coverage")?.targetAminus == nil)
        #expect(regraded.pass("Test coverage")?.targetAminus == ["Add the no-copies case."])
        #expect(regraded.pass("Test coverage")?.meetsAminus == false)
        #expect(report.entry(nil).pass("Test coverage")?.meetsAminus == true)
        #expect(regraded.label(after: original) == "Verified regrade")
        #expect(report.entry("other").label(after: regraded) == "New commit review")
    }
}
