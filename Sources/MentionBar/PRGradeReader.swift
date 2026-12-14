import SwiftUI

struct PRGradeReader: View {
    let summary: PRReviewGradeSummary
    let dimension: String
    @ObservedObject var drafts: DraftInbox
    @State private var report: PRReviewGradeReport?
    @State private var error: String?
    @State private var attempt = 0

    private struct LoadKey: Equatable {
        let entry: String?
        let count: Int?
        let attempt: Int
    }

    var body: some View {
        Group {
            if let report {
                PRReviewGradesView(report: report, initialDimension: dimension)
            } else if let error {
                VStack(spacing: 14) {
                    Text(error).multilineTextAlignment(.center)
                    Button("Retry") { attempt += 1 }
                }.padding(30)
            } else {
                ProgressView("Loading review grades…")
            }
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .task(id: loadKey) {
            error = nil
            do {
                let loaded = try await drafts.loadGrades(summary)
                if !Task.isCancelled { report = loaded }
            } catch {
                if !Task.isCancelled { self.error = error.localizedDescription }
            }
        }
    }

    private var loadKey: LoadKey {
        let current = drafts.updatedSummary(for: summary) ?? summary
        return LoadKey(entry: current.currentEntryID, count: current.historyCount, attempt: attempt)
    }
}
