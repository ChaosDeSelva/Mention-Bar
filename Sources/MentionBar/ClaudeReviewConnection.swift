import SwiftUI

struct AutoPostToggle: View {
    @ObservedObject var drafts: DraftInbox

    var body: some View {
        Toggle("Auto-post findings", isOn: Binding(
            get: { drafts.autoPost == true }, set: { drafts.set(.autoPost, enabled: $0) }
        ))
        .disabled(drafts.autoPost == nil || drafts.changingRouting)
        .accessibilityIdentifier("auto-post-findings")
        .help("When off, Claude keeps findings in Herdr for you to review before posting.")
    }
}

struct ClaudeReviewConnection: View {
    @ObservedObject var drafts: DraftInbox

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            Toggle("Review new PR requests in Herdr", isOn: Binding(
                get: { drafts.routingEnabled == true }, set: { drafts.set(.routing, enabled: $0) }
            ))
            .disabled(drafts.routingEnabled == nil || drafts.changingRouting)
            Text("Each request opens a Claude tab in the MentionBar workspace. The tab stays open until you close it.")
                .font(.callout).foregroundStyle(.secondary)
            AutoPostToggle(drafts: drafts)
            Text("When on, Claude posts findings as a GitHub comment review. When off, open Draft ready to read the feedback and choose whether to post.")
                .font(.callout).foregroundStyle(.secondary)
            if let message = drafts.routingMessage { Text(message).font(.caption).foregroundStyle(.secondary) }
        }
        .task { await drafts.readRouting() }
    }
}
