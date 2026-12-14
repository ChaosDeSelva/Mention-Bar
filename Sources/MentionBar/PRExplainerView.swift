import SwiftUI

struct PRExplainer: Decodable, Identifiable {
    struct Step: Decodable {
        let title: String
        let detail: String
    }

    struct Technical: Decodable {
        struct Detail: Decodable {
            let title: String
            let text: String
            let files: [String]
        }
        let overview: String
        let details: [Detail]
        let diagrams: [PRFlowchart]
        let limits: String
    }

    let url: URL
    let head: String
    let base: String
    let generatedAt: TimeInterval
    let title: String
    let summary: String
    let before: String
    let after: String
    let steps: [Step]
    let takeaway: String
    let coverage: String
    var technical: Technical? = nil

    var id: URL { url }

    var reference: String {
        let path = url.pathComponents
        guard path.count == 5, path[3] == "pull" else { return "Pull request" }
        return "\(path[1])/\(path[2]) #\(path[4])"
    }
}

struct PRExplainerView: View {
    let artifact: PRExplainer
    var onClose: (() -> Void)? = nil
    @Environment(\.dismiss) private var dismiss
    @Environment(\.dynamicTypeSize) private var typeSize
    @AppStorage("privateExplainerZoom") private var zoom = 100
    private enum Section { case overview, technical }
    @AccessibilityFocusState private var focusedSection: Section?

    private var scale: CGFloat {
        let selected = CGFloat(min(180, max(90, zoom))) / 100
        return typeSize.isAccessibilitySize ? max(selected, 1.45) : selected
    }

    private func textFont(_ points: CGFloat, _ weight: Font.Weight = .regular) -> Font {
        .system(size: points * scale, weight: weight)
    }

    var body: some View {
        VStack(spacing: 0) {
            HStack(spacing: 12) {
                ViewThatFits(in: .horizontal) {
                    Label("Private explainer", systemImage: "lock.fill")
                    Label("Private", systemImage: "lock.fill")
                    Image(systemName: "lock.fill").accessibilityLabel("Private explainer")
                }
                .font(.system(size: 14, weight: .semibold))
                .layoutPriority(1)
                Spacer(minLength: 4)
                HStack(spacing: 5) {
                    Button { zoom = max(90, zoom - 10) } label: { Image(systemName: "minus") }
                        .disabled(zoom <= 90).keyboardShortcut("-", modifiers: .command)
                        .accessibilityLabel("Decrease text size").help("Decrease text size (⌘−)")
                    Button { zoom = 100 } label: { Text("\(zoom)%").monospacedDigit() }
                        .keyboardShortcut("0", modifiers: .command)
                        .accessibilityLabel("Reset text size").accessibilityValue("\(zoom) percent")
                        .help("Reset text size (⌘0)")
                    Button { zoom = min(180, zoom + 10) } label: { Image(systemName: "plus") }
                        .disabled(zoom >= 180).keyboardShortcut("+", modifiers: .command)
                        .accessibilityLabel("Increase text size").help("Increase text size (⌘+)")
                }
                .fixedSize()
                Divider().frame(height: 20)
                Button("Close") {
                    if let onClose { onClose() } else { dismiss() }
                }
                .keyboardShortcut(.cancelAction)
            }
            .padding(.horizontal, 18).padding(.vertical, 10)
            Divider()
            GeometryReader { bounds in
                let inset: CGFloat = bounds.size.width >= 800 ? 32 : 18
                let scroller = NSScroller.preferredScrollerStyle == .legacy
                    ? NSScroller.scrollerWidth(for: .regular, scrollerStyle: .legacy) : 0
                let width = max(1, bounds.size.width - 2 * inset - scroller)
                let split = width / scale >= 760 && !typeSize.isAccessibilitySize
                let gap: CGFloat = 30
                let left = (width - gap) * 0.43
                ScrollViewReader { scroll in
                  ScrollView {
                    VStack(alignment: .leading, spacing: 25) {
                        VStack(alignment: .leading, spacing: 8) {
                            Text(verbatim: artifact.reference)
                                .font(.system(size: 14 * scale, weight: .medium, design: .monospaced))
                                .foregroundStyle(.secondary)
                            Text(verbatim: artifact.title)
                                .font(textFont(width >= 700 ? 34 : 29, .bold))
                                .accessibilityAddTraits(.isHeader)
                                .accessibilityFocused($focusedSection, equals: .overview)
                            if artifact.technical != nil {
                                Button {
                                    scroll.scrollTo(Section.technical, anchor: .top)
                                    focusedSection = .technical
                                } label: {
                                    Label("Technical deep dive", systemImage: "arrow.down")
                                }
                                .buttonStyle(.link).font(textFont(15, .medium))
                            }
                        }
                        .id(Section.overview)
                        if split {
                            HStack(alignment: .top, spacing: gap) {
                                VStack(alignment: .leading, spacing: 24) {
                                    summary
                                    comparisonFlow(horizontal: left / scale >= 520)
                                    takeaway
                                }
                                .frame(width: left, alignment: .leading)
                                flow(width: width - left - gap)
                            }
                        } else {
                            summary
                            flow(width: width)
                            comparisonFlow(horizontal: width / scale >= 520)
                            takeaway
                        }
                        Divider()
                        VStack(alignment: .leading, spacing: 7) {
                            Text("Review coverage").font(textFont(16, .semibold)).accessibilityAddTraits(.isHeader)
                            Text(verbatim: artifact.coverage).font(textFont(16)).lineSpacing(3)
                            let date = Date(timeIntervalSince1970: artifact.generatedAt)
                            Text("Commit \(artifact.head.prefix(8)) · \(date.formatted(date: .abbreviated, time: .shortened))")
                                .font(textFont(13)).foregroundStyle(.secondary)
                        }
                        if let technical = artifact.technical {
                            Divider()
                            deepDive(technical, width: width) {
                                scroll.scrollTo(Section.overview, anchor: .top)
                                focusedSection = .overview
                            }
                        }
                    }
                    .fixedSize(horizontal: false, vertical: true)
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .padding(inset)
                    .textSelection(.enabled)
                  }
                }
            }
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .background(Color(nsColor: .windowBackgroundColor))
    }

    private func deepDive(_ technical: PRExplainer.Technical, width: CGFloat, toOverview: @escaping () -> Void) -> some View {
        VStack(alignment: .leading, spacing: 24) {
            VStack(alignment: .leading, spacing: 10) {
                Text("Technical deep dive").font(textFont(29, .bold)).accessibilityAddTraits(.isHeader)
                    .accessibilityFocused($focusedSection, equals: .technical)
                    .id(Section.technical)
                Text(verbatim: technical.overview).font(textFont(18)).lineSpacing(4)
            }
            ForEach(technical.diagrams.indices, id: \.self) { i in
                TechnicalFlowchartView(chart: technical.diagrams[i], width: width, scale: scale)
            }
            ForEach(technical.details.indices, id: \.self) { i in
                let detail = technical.details[i]
                VStack(alignment: .leading, spacing: 7) {
                    Text(verbatim: detail.title).font(textFont(19, .semibold)).accessibilityAddTraits(.isHeader)
                    Text(verbatim: detail.text).font(textFont(16)).lineSpacing(3)
                    ForEach(detail.files.indices, id: \.self) { file in
                        Label {
                            Text(verbatim: detail.files[file]).font(.system(size: 13 * scale, design: .monospaced))
                                .textSelection(.enabled)
                        } icon: { Image(systemName: "doc.text") }
                        .foregroundStyle(.secondary)
                    }
                }
            }
            if !technical.limits.isEmpty {
                VStack(alignment: .leading, spacing: 6) {
                    Text("Limits").font(textFont(17, .semibold)).accessibilityAddTraits(.isHeader)
                    Text(verbatim: technical.limits).font(textFont(16)).lineSpacing(3)
                }
            }
            Button(action: toOverview) { Label("Back to overview", systemImage: "arrow.up") }
                .buttonStyle(.link).font(textFont(15, .medium))
        }
        .frame(maxWidth: .infinity, alignment: .leading)
    }

    private var summary: some View {
        Text(verbatim: artifact.summary).font(textFont(21, .medium)).lineSpacing(4)
    }

    private func flow(width: CGFloat) -> some View {
        VStack(alignment: .leading, spacing: 13) {
            Text("How it works").font(textFont(20, .semibold)).accessibilityAddTraits(.isHeader)
            diagram(width: width)
        }
        .frame(maxWidth: .infinity, alignment: .leading)
    }

    private func comparisonFlow(horizontal: Bool) -> some View {
        let layout = horizontal ? AnyLayout(HStackLayout(spacing: 0)) : AnyLayout(VStackLayout(spacing: 0))
        return layout {
            comparison("Before", text: artifact.before, tint: .secondary)
            connector(horizontal ? "arrow.right" : "arrow.down")
            comparison("After", text: artifact.after, tint: .accentColor)
        }
    }

    private var takeaway: some View {
        VStack(alignment: .leading, spacing: 6) {
            Label("Takeaway", systemImage: "lightbulb").font(textFont(18, .semibold))
                .accessibilityAddTraits(.isHeader)
            Text(verbatim: artifact.takeaway).font(textFont(17)).lineSpacing(3)
        }
    }

    private func comparison(_ name: String, text: String, tint: Color) -> some View {
        VStack(alignment: .leading, spacing: 7) {
            Text(verbatim: name).font(textFont(16, .semibold)).accessibilityAddTraits(.isHeader)
            Text(verbatim: text).font(textFont(17)).lineSpacing(3)
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .padding(12)
        .background(tint.opacity(0.08), in: RoundedRectangle(cornerRadius: 8))
    }

    private func connector(_ symbol: String) -> some View {
        Image(systemName: symbol).font(.system(size: 15, weight: .semibold))
            .foregroundStyle(Color.accentColor)
            .frame(width: 25, height: 25).accessibilityHidden(true)
    }

    private func diagram(width: CGFloat) -> some View {
        let count = artifact.steps.count
        let fit = Int((width + 25) / (195 * scale + 25))
        let columns = max(1, min(fit, count == 4 ? 2 : min(3, count)))
        let nodeWidth = (width - 25 * CGFloat(columns - 1)) / CGFloat(columns)
        let rows = (count + columns - 1) / columns
        return Grid(horizontalSpacing: 0, verticalSpacing: 0) {
            ForEach(0..<rows, id: \.self) { row in
                let backwards = !row.isMultiple(of: 2)
                let start = row * columns
                GridRow {
                    ForEach(0..<columns, id: \.self) { column in
                        let index = start + (backwards ? columns - 1 - column : column)
                        if column > 0 {
                            if index < count && (!backwards || index + 1 < count) {
                                connector(backwards ? "arrow.left" : "arrow.right")
                            } else {
                                Color.clear.frame(width: 25, height: 1).accessibilityHidden(true)
                            }
                        }
                        if index < count {
                            node(index).frame(width: nodeWidth)
                        } else {
                            Color.clear.gridCellUnsizedAxes([.horizontal, .vertical]).accessibilityHidden(true)
                        }
                    }
                }
                if row + 1 < rows {
                    GridRow {
                        ForEach(0..<(columns * 2 - 1), id: \.self) { cell in
                            if cell == (backwards ? 0 : (columns - 1) * 2) {
                                connector("arrow.down")
                            } else {
                                Color.clear.gridCellUnsizedAxes([.horizontal, .vertical]).accessibilityHidden(true)
                            }
                        }
                    }
                }
            }
        }
        .accessibilityElement(children: .contain)
    }

    private func node(_ index: Int) -> some View {
        let step = artifact.steps[index]
        return VStack(alignment: .leading, spacing: 7) {
            HStack(alignment: .firstTextBaseline, spacing: 6) {
                Text("\(index + 1)").font(textFont(14, .bold).monospacedDigit())
                    .foregroundStyle(Color.accentColor)
                Text(verbatim: step.title).font(textFont(17, .semibold))
                    .fixedSize(horizontal: false, vertical: true)
            }
            Text(verbatim: step.detail).font(textFont(16)).lineSpacing(3)
                .fixedSize(horizontal: false, vertical: true)
        }
        .fixedSize(horizontal: false, vertical: true)
        .padding(13)
        .frame(maxWidth: .infinity, alignment: .topLeading)
        .background(Color.accentColor.opacity(0.055), in: RoundedRectangle(cornerRadius: 8))
        .overlay { RoundedRectangle(cornerRadius: 8).strokeBorder(Color.accentColor.opacity(0.4)) }
        .accessibilityElement(children: .ignore)
        .accessibilityLabel("Step \(index + 1) of \(artifact.steps.count). \(step.title). \(step.detail)")
        .accessibilitySortPriority(Double(artifact.steps.count - index))
    }
}
