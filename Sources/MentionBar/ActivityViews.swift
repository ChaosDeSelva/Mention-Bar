import SwiftUI

enum ActivityFilter: String, CaseIterable {
    case all = "All activity"
    case directRequests = "Slack DM requests"
    case mine = "My responses"
    case bot = "Bot activity"
    case noneFound = "No response found"
    case unverified = "Unverified"

    func includes(_ item: Mention, review: LocalReview? = nil) -> Bool {
        switch self {
        case .all: return true
        case .directRequests: return item.source == .slack && item.slackRequests?.isEmpty == false
        case .mine: return item.activity?.actions.contains(where: { !$0.isBot }) == true
        case .bot: return review != nil || item.activity?.actions.contains(where: \.isBot) == true
        case .noneFound: return review?.state != .posted && item.activity?.isComplete == true && item.activity?.actions.isEmpty == true
        case .unverified: return item.activity?.isComplete != true
        }
    }
}

struct ActivityBadge: View {
    let mention: Mention
    let checking: Bool
    @State private var expanded = false

    private var summary: String {
        mention.activity?.summary ?? (checking ? "Checking activity…" : "Status pending")
    }
    private var tint: Color {
        guard let activity = mention.activity, activity.preservedFrom == nil else { return .secondary }
        switch activity.highlights.first?.kind {
        case .approved: return .green
        case .changesRequested: return .orange
        case .replied, .reviewed, .commented: return .accentColor
        default: return .secondary
        }
    }

    var body: some View {
        Button { expanded = true } label: {
            HStack(spacing: 7) {
                Label(summary, systemImage: mention.activity?.highlights.first?.kind.symbol ?? "clock")
                    .lineLimit(2)
                    .fixedSize(horizontal: false, vertical: true)
                    .font(.caption.weight(.semibold))
                    .padding(.horizontal, 7).padding(.vertical, 3)
                    .foregroundStyle(tint)
                    .background(tint.opacity(0.1), in: RoundedRectangle(cornerRadius: 5))
                if let context = mention.activity?.context {
                    Text(context).font(.caption).foregroundStyle(.secondary).lineLimit(2)
                }
                Image(systemName: "chevron.right").font(.system(size: 8, weight: .semibold)).foregroundStyle(.secondary)
            }
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .help("Show activity and last check")
        .accessibilityLabel("Activity: " + summary + (mention.activity?.context.map { ", " + $0 } ?? ""))
        .popover(isPresented: $expanded) {
            VStack(alignment: .leading, spacing: 10) {
                Text("Activity").font(.headline)
                if let activity = mention.activity {
                    if let context = activity.context { Text(context).font(.subheadline.weight(.medium)) }
                    if activity.actions.isEmpty {
                        Text(activity.isComplete ? "No response found for the tracked accounts." : "The source could not verify a response for this item.")
                            .foregroundStyle(.secondary)
                    } else {
                        ScrollView {
                            VStack(alignment: .leading, spacing: 10) {
                                ForEach(Array(activity.actions.sorted { $0.date > $1.date }.enumerated()), id: \.offset) { _, event in
                                    HStack(alignment: .top) {
                                        Image(systemName: event.kind.symbol).frame(width: 20)
                                        VStack(alignment: .leading, spacing: 2) {
                                            Text(event.label).font(.callout.weight(.medium))
                                            Text("\(event.actor) · \(event.kind == .dismissed ? "Review submitted " : "")\(event.date.formatted(date: .abbreviated, time: .shortened))")
                                                .font(.caption).foregroundStyle(.secondary)
                                        }
                                        Spacer()
                                        if let url = event.url, url.scheme == "https", url.host != nil {
                                            Link(destination: url) { Image(systemName: "arrow.up.right.square") }
                                                .accessibilityLabel("Open recorded action")
                                        }
                                    }
                                }
                            }
                            .frame(maxWidth: .infinity, alignment: .leading)
                        }
                        .frame(height: min(230, CGFloat(activity.actions.count) * 47))
                    }
                    if let verified = activity.preservedFrom {
                        Text("This check was incomplete. Includes activity last verified \(verified.formatted()).").font(.caption).foregroundStyle(.secondary)
                    } else if !activity.isComplete && !activity.actions.isEmpty {
                        Text("Only part of the activity history was available.").font(.caption).foregroundStyle(.secondary)
                    }
                    Text("Last checked \(activity.checkedAt.formatted(date: .abbreviated, time: .shortened))")
                        .font(.caption).foregroundStyle(.secondary)
                } else {
                    Text("This item is queued for an activity check.").foregroundStyle(.secondary)
                }
            }
            .padding(16)
            .frame(width: 360, alignment: .leading)
        }
    }
}

struct BotLoginSetting: View {
    @ObservedObject var model: Monitor
    @State private var login = ""
    @State private var error: String?

    var body: some View {
        VStack(alignment: .leading, spacing: 6) {
            Text("GitHub bot account").font(.headline)
            HStack {
                TextField("Optional GitHub login", text: $login)
                    .textFieldStyle(.roundedBorder)
                    .onSubmit(save)
                    .accessibilityLabel("GitHub bot login")
                Button("Save", action: save).disabled(login == model.githubBotLogin)
            }
            Text("Enter the login your bot uses to post reviews. GitHub attributes automation using your own login to you.")
                .font(.caption).foregroundStyle(.secondary)
            if let error { Text(error).font(.caption).foregroundStyle(.red) }
        }
        .onAppear { login = model.githubBotLogin }
    }

    private func save() {
        do { try model.saveBotLogin(login); login = model.githubBotLogin; error = nil }
        catch { self.error = error.localizedDescription }
    }
}
