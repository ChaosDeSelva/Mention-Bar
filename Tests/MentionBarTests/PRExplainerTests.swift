import Foundation
import Testing
@testable import MentionBar

struct PRExplainerTests {
    @Test func decodesPrivateArtifactInDiagramOrder() throws {
        let json = #"""
        {
          "url":"https://github.com/org/repo/pull/8","head":"abcdef01","base":"12345678","generatedAt":123.0,
          "title":"Retry uploads","summary":"A stalled upload can resume.",
          "before":"The sender restarted the entire upload.","after":"The sender retries the missing part.",
          "steps":[{"title":"Save a checkpoint","detail":"Record the last acknowledged part."},
                   {"title":"Resume","detail":"Continue at the next part."}],
          "takeaway":"A retry sends fewer bytes.","coverage":"Reviewed both changed files."
        }
        """#
        let artifact = try JSONDecoder().decode(PRExplainer.self, from: Data(json.utf8))
        #expect(artifact.technical == nil)
        #expect(artifact.reference == "org/repo #8")
        #expect(artifact.steps.map(\.title) == ["Save a checkpoint", "Resume"])
        #expect(artifact.coverage == "Reviewed both changed files.")
    }

    @Test func technicalGraphPreservesBranchesAndReturnEdges() throws {
        let data = #"""
        {"overview":"A checkpoint selects the next action.","details":[{"title":"Durability","text":"Write after confirmation.","files":["Sender.swift"]}],
         "limits":"Remote state can change.","diagrams":[{"title":"Resume a transfer",
         "nodes":[{"id":"lookup","label":"Read checkpoint","kind":"data"},{"id":"valid","label":"Checkpoint valid?","kind":"decision"},
                  {"id":"resume","label":"Resume transfer","kind":"code"},{"id":"reset","label":"Reset state","kind":"process"}],
         "edges":[{"from":"lookup","to":"valid","label":"Check the stored part"},
                  {"from":"valid","to":"resume","label":"Yes"},{"from":"valid","to":"reset","label":"No"},
                  {"from":"reset","to":"lookup","label":"Retry with a fresh checkpoint"}]}]}
        """#
        let tech = try JSONDecoder().decode(PRExplainer.Technical.self, from: Data(data.utf8))
        #expect(tech.details[0].files == ["Sender.swift"])
        let chart = tech.diagrams[0]
        for (width, scale) in [(950.0, 1.0), (324.0, 1.0), (324.0, 1.8)] {
            let layout = TechnicalGraphLayout(chart, available: width, scale: scale)
            #expect(layout.routes.count == chart.edges.count)
            #expect(layout.frames.count == chart.nodes.count)
            let bounds = CGRect(origin: .zero, size: layout.size)
            #expect(layout.frames.values.allSatisfy { bounds.contains($0) })
            for route in layout.routes {
                let edge = chart.edges[route.id]
                let source = try #require(layout.frames[edge.from])
                let target = try #require(layout.frames[edge.to])
                #expect(route.points.first == CGPoint(x: source.midX, y: source.maxY))
                #expect(route.points.last == CGPoint(x: target.midX, y: target.minY - 1))
                #expect(bounds.contains(route.label))
                #expect(route.spoken.contains(edge.label))
            }
            let retry = layout.routes[3]
            #expect(retry.points.count > 4)
            #expect(retry.spoken == "Reset state → Read checkpoint. Retry with a fresh checkpoint")
        }
    }
}
