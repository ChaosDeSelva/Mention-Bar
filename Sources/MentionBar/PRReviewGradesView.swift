import SwiftUI

private let gradeScale = ["A+", "A", "A-", "B+", "B", "B-", "C+", "C", "C-", "D+", "D", "D-", "F"]

private func lowestGrade<T>(_ entries: [T], by grade: KeyPath<T, String?>) -> T? {
    var result: T?
    var lowest = -1
    for entry in entries {
        if let value = entry[keyPath: grade], let rank = gradeScale.firstIndex(of: value), rank > lowest {
            result = entry
            lowest = rank
        }
    }
    return result
}

struct PRReviewGradeSummary: Decodable, Equatable, Identifiable {
    struct Score: Decodable, Equatable, Identifiable {
        let dimension: String
        let grade: String?
        var id: String { dimension }
    }

    let requestID: String
    let url: URL
    let head: String
    let base: String
    let viewer: String
    let completedAt: TimeInterval
    let passes: [Score]
    var currentEntryID: String? = nil
    var historyCount: Int? = nil
    var id: String { requestID }
    var weakestPass: Score? { lowestGrade(passes, by: \.grade) }
}

struct PRReviewGradeReport: Decodable, Equatable, Identifiable {
    struct Pass: Decodable, Equatable, Identifiable {
        let dimension: String
        let grade: String?
        let rationale: String
        let gaps: [String]
        let checked: [Source]?
        let findings: [Finding]?
        let targetAminus: [String]?
        var id: String { dimension }

        var meetsAminus: Bool {
            guard let grade, let rank = gradeScale.firstIndex(of: grade), let target = gradeScale.firstIndex(of: "A-") else {
                return false
            }
            return rank <= target
        }
    }
    struct Source: Decodable, Equatable {
        let path: String
        let line: Int
        let reason: String
    }
    struct Finding: Decodable, Equatable {
        let title: String
        let decision: String
        let reason: String
        let evidence: String?

        var disposition: String {
            switch decision {
            case "disproved": return "Ruled out"
            case "accept": return "Confirmed"
            case "uncertain": return "Unconfirmed"
            case "duplicate": return "Duplicate"
            default: return "Awaiting verification"
            }
        }
    }
    struct Check: Decodable, Equatable {
        let name: String
        let status: String
        let detail: String
        let command: String
    }
    struct Entry: Decodable, Equatable, Identifiable {
        let id: String
        let phase: String
        let completedAt: TimeInterval
        let head: String
        let base: String
        let round: Int?
        let model: String?
        let passes: [Pass]
        let checks: [Check]?

        func pass(_ dimension: String?) -> Pass? { passes.first { $0.dimension == dimension } }

        func label(after previous: Entry?) -> String {
            if phase == "verified" { return "Verified regrade" }
            guard let previous else { return "Original review" }
            if head != previous.head { return "New commit review" }
            if base != previous.base { return "Updated base review" }
            return "Review round" + (round.map { " \($0)" } ?? "")
        }
    }

    let requestID: String
    let url: URL
    let head: String
    let base: String
    let viewer: String
    let completedAt: TimeInterval
    let passes: [Pass]
    let checks: [Check]
    let history: [Entry]?
    let currentEntryID: String?
    var id: String { requestID }
    var weakestPass: Pass? { lowestGrade(passes, by: \.grade) }
    var reference: String {
        let parts = url.pathComponents
        return parts.count == 5 && parts[3] == "pull" ? "\(parts[1])/\(parts[2]) #\(parts[4])" : url.path
    }

    var entries: [Entry] {
        if let history, !history.isEmpty { return history }
        return [Entry(id: requestID, phase: "original", completedAt: completedAt, head: head, base: base,
                      round: nil, model: nil, passes: passes, checks: checks)]
    }

    func entry(_ selectedID: String?) -> Entry {
        let timeline = entries
        return timeline.first { $0.id == selectedID } ?? timeline.first { $0.id == currentEntryID }
            ?? timeline.last { $0.head == head && $0.base == base } ?? timeline[timeline.count - 1]
    }
}

struct PRReviewGradesView: View {
    let report: PRReviewGradeReport
    @State private var dimension: String?
    @State private var selectedEntryID: String?

    init(report: PRReviewGradeReport, initialDimension: String? = nil) {
        self.report = report
        _dimension = State(initialValue: initialDimension ?? report.weakestPass?.dimension)
    }

    private var entry: PRReviewGradeReport.Entry { report.entry(selectedEntryID) }

    private var selected: PRReviewGradeReport.Pass? {
        entry.pass(dimension) ?? lowestGrade(entry.passes, by: \.grade) ?? entry.passes.first
    }

    private var previous: PRReviewGradeReport.Entry? {
        let entries = report.entries
        guard let index = entries.firstIndex(where: { $0.id == entry.id }), index > 0 else { return nil }
        return entries[index - 1]
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            VStack(alignment: .leading, spacing: 5) {
                Text(verbatim: report.reference).font(.title2.bold()).accessibilityAddTraits(.isHeader)
                HStack(spacing: 8) {
                    Label("Private review", systemImage: "lock")
                    Text(verbatim: String(entry.head.prefix(8))).monospaced()
                    Text(Date(timeIntervalSince1970: entry.completedAt), format: .dateTime.month(.abbreviated).day().year().hour().minute())
                    if let model = entry.model { Text(verbatim: model) }
                }
                .font(.subheadline).foregroundStyle(.secondary)
            }
            .padding(.horizontal, 24).padding(.vertical, 16)
            Divider()
            if let selected {
                historyStrip(selected.dimension)
                Divider()
            }
            GeometryReader { geometry in
                if let selected {
                    if geometry.size.width >= 650 {
                        HStack(spacing: 0) {
                            ScrollView { gradeList(selected: selected) }
                                .frame(width: 205)
                                .background(Color(nsColor: .controlBackgroundColor))
                            Divider()
                            passDetail(selected)
                        }
                    } else {
                        VStack(alignment: .leading, spacing: 0) {
                            Picker("Review dimension", selection: Binding(
                                get: { selected.dimension }, set: { dimension = $0 }
                            )) {
                                ForEach(entry.passes) { item in
                                    Text(verbatim: "\(item.dimension) · \(item.grade ?? "Ungraded")").tag(item.dimension)
                                }
                            }.padding(14)
                            Divider()
                            passDetail(selected)
                        }
                    }
                } else {
                    Text("This review has no recorded grades.").foregroundStyle(.secondary).padding()
                }
            }
        }
    }

    private func historyStrip(_ dimension: String) -> some View {
        let entries = report.entries
        return VStack(alignment: .leading, spacing: 8) {
            Text("Grade history").font(.headline).accessibilityAddTraits(.isHeader)
            ScrollViewReader { scroller in
                ScrollView(.horizontal) {
                    HStack(spacing: 8) {
                        ForEach(Array(entries.enumerated()), id: \.element.id) { index, item in
                            let active = item.id == entry.id
                            let label = item.label(after: index > 0 ? entries[index - 1] : nil)
                            let mark = item.pass(dimension)?.grade ?? "Ungraded"
                            let date = Date(timeIntervalSince1970: item.completedAt).formatted(date: .abbreviated, time: .shortened)
                            Button {
                                selectedEntryID = item.id
                            } label: {
                                VStack(alignment: .leading, spacing: 4) {
                                    HStack(spacing: 12) {
                                        Text(verbatim: label).fontWeight(.medium)
                                        Spacer(minLength: 4)
                                        Text(verbatim: mark).fontWeight(.bold)
                                    }
                                    Text(verbatim: "\(date) · \(item.head.prefix(8))")
                                        .font(.caption).foregroundStyle(.secondary)
                                }
                                .padding(.horizontal, 10).padding(.vertical, 7)
                                .background(active ? Color.accentColor.opacity(0.14) : Color(nsColor: .controlBackgroundColor),
                                            in: RoundedRectangle(cornerRadius: 7))
                                .overlay { RoundedRectangle(cornerRadius: 7).strokeBorder(active ? Color.accentColor : .secondary.opacity(0.22)) }
                                .contentShape(Rectangle())
                            }
                            .buttonStyle(.plain)
                            .id(item.id)
                            .accessibilityLabel("\(label), \(dimension) \(mark), \(date), commit \(item.head.prefix(8))")
                            .accessibilityAddTraits(active ? .isSelected : [])
                        }
                    }.padding(.bottom, 2)
                }
                .onAppear { scroller.scrollTo(entry.id, anchor: .trailing) }
            }
        }
        .padding(.horizontal, 24).padding(.vertical, 12)
    }

    private func gradeList(selected: PRReviewGradeReport.Pass) -> some View {
        VStack(alignment: .leading, spacing: 3) {
            Text("Review grades").font(.headline).padding(.leading, 9).padding(.bottom, 7)
            ForEach(entry.passes) { item in
                let current = item.id == selected.id
                Button {
                    dimension = item.dimension
                } label: {
                    HStack(spacing: 5) {
                        Text(verbatim: item.dimension)
                        Spacer()
                        Text(verbatim: item.grade ?? "—").font(.body.weight(.semibold)).monospacedDigit()
                    }
                    .padding(.horizontal, 9).padding(.vertical, 9)
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .background(current ? Color.accentColor.opacity(0.16) : .clear, in: RoundedRectangle(cornerRadius: 7))
                    .contentShape(Rectangle())
                }
                .buttonStyle(.plain)
                .accessibilityLabel("\(item.dimension), \(item.grade ?? "ungraded")")
                .accessibilityAddTraits(current ? .isSelected : [])
            }
        }
        .padding(.horizontal, 10).padding(.vertical, 18)
    }

    private func passDetail(_ pass: PRReviewGradeReport.Pass) -> some View {
        let laterVerification = entry.phase == "original" && entry.id == report.currentEntryID
        let findings = laterVerification ? report.passes.first { $0.id == pass.id }?.findings : pass.findings
        let checks = laterVerification ? report.checks : entry.checks ?? []
        return ScrollView {
            VStack(alignment: .leading, spacing: 21) {
                HStack(alignment: .firstTextBaseline, spacing: 12) {
                    Text(verbatim: pass.dimension).font(.system(size: 26, weight: .bold))
                    Text(verbatim: pass.grade ?? "Ungraded").font(.title2.bold())
                        .padding(.horizontal, 9).padding(.vertical, 3)
                        .background(Color.accentColor.opacity(0.14), in: RoundedRectangle(cornerRadius: 6))
                    if let earlier = previous?.pass(pass.dimension)?.grade {
                        Text(verbatim: earlier == pass.grade ? "Grade unchanged" : "Previously \(earlier)")
                            .font(.subheadline).foregroundStyle(.secondary)
                    }
                }
                .accessibilityElement(children: .combine).accessibilityAddTraits(.isHeader)
                VStack(alignment: .leading, spacing: 7) {
                    sectionTitle("Why this grade")
                    bodyText(pass.rationale)
                }
                if entry.phase == "verified", let target = pass.targetAminus {
                    VStack(alignment: .leading, spacing: 7) {
                        if pass.meetsAminus {
                            Label("A− threshold met", systemImage: "checkmark.circle").font(.headline)
                        } else {
                            sectionTitle("What would reach A−")
                        }
                        ForEach(target.indices, id: \.self) { index in bodyText(target[index]) }
                    }
                }
                if let findings, !findings.isEmpty {
                    VStack(alignment: .leading, spacing: 12) {
                        sectionTitle(laterVerification ? "Later finding verification" : "Finding verification")
                        ForEach(findings.indices, id: \.self) { index in
                            let finding = findings[index]
                            VStack(alignment: .leading, spacing: 7) {
                                Text(verbatim: finding.disposition).font(.subheadline.bold())
                                    .foregroundStyle(.secondary)
                                Text(verbatim: finding.title).font(.headline)
                                bodyText(finding.reason)
                                if let evidence = finding.evidence { sourcePath(evidence) }
                            }
                            .frame(maxWidth: .infinity, alignment: .leading).padding(13)
                            .background(Color(nsColor: .controlBackgroundColor), in: RoundedRectangle(cornerRadius: 8))
                        }
                    }
                }
                if !pass.gaps.isEmpty {
                    DisclosureGroup("Gaps recorded at grading") {
                        VStack(alignment: .leading, spacing: 9) {
                            ForEach(pass.gaps.indices, id: \.self) { index in
                                bodyText("• " + pass.gaps[index])
                            }
                        }.frame(maxWidth: .infinity, alignment: .leading).padding(.top, 6)
                    }
                }
                if !checks.isEmpty {
                    VStack(alignment: .leading, spacing: 10) {
                        sectionTitle(laterVerification ? "Checks recorded after grading" : "Recorded local checks")
                        ForEach(checks.indices, id: \.self) { index in
                            let check = checks[index]
                            VStack(alignment: .leading, spacing: 4) {
                                HStack {
                                    Text(verbatim: check.name).font(.body.bold())
                                    Text(verbatim: check.status.capitalized).foregroundStyle(.secondary)
                                }
                                sourcePath(check.command)
                                if check.status != "passed" { bodyText(check.detail) }
                            }
                            if index < checks.count - 1 { Divider() }
                        }
                    }
                }
                if let checked = pass.checked, !checked.isEmpty {
                    DisclosureGroup("Source evidence (\(checked.count))") {
                        VStack(alignment: .leading, spacing: 12) {
                            ForEach(checked.indices, id: \.self) { index in
                                let source = checked[index]
                                VStack(alignment: .leading, spacing: 4) {
                                    sourcePath("\(source.path):\(source.line)")
                                    bodyText(source.reason)
                                }
                            }
                        }.frame(maxWidth: .infinity, alignment: .leading).padding(.top, 6)
                    }
                }
            }
            .textSelection(.enabled).padding(24).frame(maxWidth: .infinity, alignment: .leading)
        }
        .id(entry.id + "/" + pass.dimension)
    }

    private func sectionTitle(_ title: String) -> some View {
        Text(verbatim: title).font(.headline).accessibilityAddTraits(.isHeader)
    }

    private func bodyText(_ text: String) -> some View {
        Text(verbatim: text).font(.system(size: 15)).lineSpacing(3).fixedSize(horizontal: false, vertical: true)
    }

    private func sourcePath(_ text: String) -> some View {
        Text(verbatim: text).font(.system(.caption, design: .monospaced))
            .foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
    }
}
