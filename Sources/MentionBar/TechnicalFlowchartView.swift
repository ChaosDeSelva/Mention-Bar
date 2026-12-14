import SwiftUI

struct PRFlowchart: Decodable {
    struct Node: Decodable, Identifiable {
        let id: String
        let label: String
        let kind: String
    }
    struct Edge: Decodable {
        let from: String
        let to: String
        let label: String
    }
    let title: String
    let nodes: [Node]
    let edges: [Edge]
}

struct TechnicalGraphLayout {
    struct Route: Identifiable {
        let id: Int
        let points: [CGPoint]
        let label: CGRect
        let spoken: String
    }
    let frames: [String: CGRect]
    let routes: [Route]
    let size: CGSize

    init(_ chart: PRFlowchart, available: CGFloat, scale: CGFloat) {
        let byID = Dictionary(chart.nodes.map { ($0.id, $0.label) }, uniquingKeysWith: { first, _ in first })
        let edges = chart.edges.enumerated().filter { byID[$0.element.from] != nil && byID[$0.element.to] != nil }
        var remaining = chart.nodes
        var ranks: [String: Int] = [:]
        while !remaining.isEmpty {
            let next = remaining.firstIndex { n in
                edges.allSatisfy { $0.element.to != n.id || ranks[$0.element.from] != nil }
            } ?? 0
            // The first remaining node breaks a cycle. A return lane carries its incoming back edge.
            let node = remaining.remove(at: next)
            let parents = edges.compactMap { $0.element.to == node.id ? ranks[$0.element.from] : nil }
            ranks[node.id] = (parents.max() ?? -1) + 1
        }
        let count = (ranks.values.max() ?? -1) + 1
        let levels = (0..<count).map { rank in chart.nodes.filter { ranks[$0.id] == rank } }
        let columns = levels.map(\.count).max() ?? 1
        let sideEdges = edges.filter { ranks[$0.element.to]! != ranks[$0.element.from]! + 1 }.map(\.offset)
        let gutter = CGFloat(sideEdges.count) * 17 * scale
        let padding = 18 * scale, spacing = 27 * scale
        let minBox = (available / scale < 460 ? 137 : 174) * scale
        let width = max(available, 2 * padding + gutter + CGFloat(columns) * minBox + CGFloat(columns - 1) * spacing)
        let usable = width - gutter - 2 * padding
        let labelWidth = min(188 * scale, max(108 * scale, usable / CGFloat(columns) * 0.85))
        var tracks = Array(repeating: [(edge: Int, returning: Bool)](), count: count + 1)
        for (id, edge) in edges {
            tracks[ranks[edge.from]! + 1].append((id, false))
            if sideEdges.contains(id) { tracks[ranks[edge.to]!].append((id, true)) }
        }
        var nodes: [String: CGRect] = [:], exits: [Int: CGFloat] = [:], entries: [Int: CGFloat] = [:]
        var captions: [Int: CGSize] = [:]
        var y = padding
        for level in tracks.indices {
            for track in tracks[level] {
                if track.returning {
                    entries[track.edge] = y + 7 * scale
                    y += 14 * scale
                } else {
                    let label = chart.edges[track.edge].label
                    let box = Self.textSize(label, width: labelWidth - 14 * scale, points: 13 * scale, weight: .medium)
                    let size = CGSize(width: min(labelWidth, box.width + 14 * scale), height: box.height + 6 * scale)
                    captions[track.edge] = size
                    exits[track.edge] = y + 8 * scale + size.height / 2
                    y += size.height + 16 * scale
                }
            }
            guard level < count else { continue }
            let row = levels[level]
            let boxWidth = min(285 * scale, (usable - CGFloat(row.count - 1) * spacing) / CGFloat(row.count))
            let heights = row.map { node in
                let labelWidth = Self.nodeLabelWidth(boxWidth, decision: node.kind == "decision", scale: scale)
                let label = Self.textSize(node.label, width: labelWidth, points: 16 * scale, weight: .semibold)
                return node.kind == "decision" ? max(82 * scale, (label.height + 12 * scale) * 2.15)
                                               : max(56 * scale, label.height + 27 * scale)
            }
            let height = heights.max() ?? 0
            let span = CGFloat(row.count) * boxWidth + CGFloat(row.count - 1) * spacing
            for (col, node) in row.enumerated() {
                let x = padding + (usable - span) / 2 + CGFloat(col) * (boxWidth + spacing)
                nodes[node.id] = CGRect(x: x, y: y + (height - heights[col]) / 2, width: boxWidth, height: heights[col])
            }
            y += height
        }
        var paths: [Route] = []
        for (id, edge) in edges {
            guard let a = nodes[edge.from], let b = nodes[edge.to], let track = exits[id], let label = captions[id] else { continue }
            let start = CGPoint(x: a.midX, y: a.maxY), end = CGPoint(x: b.midX, y: b.minY - 1)
            var points = [start, CGPoint(x: start.x, y: track)]
            var toX = end.x
            if let index = sideEdges.firstIndex(of: id), let entry = entries[id] {
                toX = width - padding - CGFloat(index) * 17 * scale
                points += [CGPoint(x: toX, y: track), CGPoint(x: toX, y: entry), CGPoint(x: end.x, y: entry)]
            } else {
                points.append(CGPoint(x: end.x, y: track))
            }
            points.append(end)
            let middle = (start.x + toX) / 2
            let cx = start.x == toX ? middle + label.width / 2 + 10 * scale : middle
            let margin = 4 * scale
            let left = min(max(margin, cx - label.width / 2), width - margin - label.width)
            let rect = CGRect(x: left, y: track - label.height / 2,
                              width: label.width, height: label.height)
            paths.append(Route(id: id, points: points, label: rect,
                               spoken: "\(byID[edge.from]!) → \(byID[edge.to]!). \(edge.label)"))
        }
        frames = nodes
        routes = paths
        size = CGSize(width: width, height: y + padding)
    }

    static func nodeLabelWidth(_ width: CGFloat, decision: Bool, scale: CGFloat) -> CGFloat {
        decision ? width * 0.5 : width - 36 * scale
    }

    private static func textSize(_ value: String, width: CGFloat, points: CGFloat, weight: NSFont.Weight) -> CGSize {
        let text = value as NSString
        let size = text.boundingRect(with: CGSize(width: max(1, width - 2), height: .greatestFiniteMagnitude),
                                     options: [.usesLineFragmentOrigin, .usesFontLeading],
                                     attributes: [.font: NSFont.systemFont(ofSize: points, weight: weight)])
        return CGSize(width: ceil(size.width) + 2, height: ceil(size.height) + 3)
    }
}

private struct FlowNodeShape: Shape {
    let kind: String
    func path(in rect: CGRect) -> Path {
        var path = Path()
        if kind == "decision" {
            path.move(to: CGPoint(x: rect.midX, y: rect.minY))
            path.addLine(to: CGPoint(x: rect.maxX, y: rect.midY))
            path.addLine(to: CGPoint(x: rect.midX, y: rect.maxY))
            path.addLine(to: CGPoint(x: rect.minX, y: rect.midY))
            path.closeSubpath()
        } else if kind == "data" {
            let slant = min(18, rect.width * 0.08)
            path.move(to: CGPoint(x: rect.minX + slant, y: rect.minY))
            path.addLine(to: CGPoint(x: rect.maxX, y: rect.minY))
            path.addLine(to: CGPoint(x: rect.maxX - slant, y: rect.maxY))
            path.addLine(to: CGPoint(x: rect.minX, y: rect.maxY))
            path.closeSubpath()
        } else {
            return Path(roundedRect: rect, cornerRadius: kind == "code" ? 3 : 12)
        }
        return path
    }
}

struct TechnicalFlowchartView: View {
    let chart: PRFlowchart
    let width: CGFloat
    let scale: CGFloat

    var body: some View {
        let graph = TechnicalGraphLayout(chart, available: max(1, width - 2), scale: scale)
        VStack(alignment: .leading, spacing: 10) {
            Text(verbatim: chart.title).font(.system(size: 20 * scale, weight: .semibold))
                .fixedSize(horizontal: false, vertical: true).accessibilityAddTraits(.isHeader)
            ScrollView(.horizontal) {
                ZStack(alignment: .topLeading) {
                    Canvas { context, _ in
                        for route in graph.routes {
                            var line = Path()
                            line.addLines(route.points)
                            context.stroke(line, with: .color(.secondary), style: StrokeStyle(lineWidth: 1.6 * scale, lineJoin: .round))
                            guard let tip = route.points.last else { continue }
                            var arrow = Path()
                            arrow.move(to: tip)
                            arrow.addLine(to: CGPoint(x: tip.x - 4 * scale, y: tip.y - 7 * scale))
                            arrow.addLine(to: CGPoint(x: tip.x + 4 * scale, y: tip.y - 7 * scale))
                            arrow.closeSubpath()
                            context.fill(arrow, with: .color(.secondary))
                        }
                    }
                    .allowsHitTesting(false)
                    ForEach(chart.nodes) { node in
                        if let r = graph.frames[node.id] {
                            let tint: Color = ["decision": .purple, "data": .teal, "code": .indigo][node.kind] ?? .accentColor
                            let shape = FlowNodeShape(kind: node.kind)
                            ZStack {
                                shape.fill(Color(nsColor: .controlBackgroundColor))
                                shape.fill(tint.opacity(0.085))
                                shape.stroke(tint.opacity(0.75), lineWidth: 1.4 * scale)
                                if node.kind == "code" {
                                    HStack {
                                        Rectangle().frame(width: scale)
                                        Spacer()
                                        Rectangle().frame(width: scale)
                                    }
                                    .padding(.horizontal, 7 * scale).foregroundStyle(tint.opacity(0.55))
                                }
                                Text(verbatim: node.label).font(.system(size: 16 * scale, weight: .semibold))
                                    .multilineTextAlignment(.center)
                                    .frame(width: TechnicalGraphLayout.nodeLabelWidth(r.width, decision: node.kind == "decision", scale: scale))
                            }
                            .frame(width: r.width, height: r.height).position(x: r.midX, y: r.midY)
                        }
                    }
                    ForEach(graph.routes) { route in
                        Text(verbatim: chart.edges[route.id].label)
                            .font(.system(size: 13 * scale, weight: .medium))
                            .multilineTextAlignment(.center).padding(.horizontal, 5 * scale)
                            .frame(width: route.label.width, height: route.label.height)
                            .background(Color(nsColor: .windowBackgroundColor), in: RoundedRectangle(cornerRadius: 4))
                            .position(x: route.label.midX, y: route.label.midY)
                    }
                }
                .frame(width: graph.size.width, height: graph.size.height)
            }
            .frame(height: graph.size.height + (graph.size.width > width ? 14 : 0))
            .overlay { RoundedRectangle(cornerRadius: 10).strokeBorder(Color.secondary.opacity(0.22)).allowsHitTesting(false) }
            .accessibilityRepresentation {
                VStack {
                    ForEach(chart.nodes) { node in Text(verbatim: "\(node.kind). \(node.label)") }
                    ForEach(graph.routes) { route in Text(verbatim: route.spoken) }
                }
            }
            if graph.size.width > width {
                Text("Scroll horizontally to see all branches.").font(.system(size: 13 * scale)).foregroundStyle(.secondary)
            }
        }
        .frame(width: width, alignment: .leading)
    }
}
