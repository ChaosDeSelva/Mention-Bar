import SwiftUI

private extension Source {
    var glyph: String {
        switch self {
        case .github: return "arrow.triangle.pull"
        case .slack: return "number"
        case .linear: return "chart.line.uptrend.xyaxis"
        case .email: return "envelope"
        }
    }

    var tint: Color {
        switch self {
        case .github: return .primary
        case .slack: return .teal
        case .linear: return .indigo
        case .email: return .blue
        }
    }
}

private struct SourceIcon: View {
    let source: Source

    var body: some View {
        Image(systemName: source.glyph)
            .font(.system(size: 15, weight: .semibold))
            .foregroundStyle(source.tint)
            .frame(width: 32, height: 32)
            .background(source.tint.opacity(0.09), in: RoundedRectangle(cornerRadius: 8))
            .accessibilityHidden(true)
    }
}

struct InboxView: View {
    @ObservedObject var model: Monitor
    @ObservedObject private var drafts: DraftInbox

    init(model: Monitor) {
        self.model = model
        self.drafts = model.drafts
    }

    @State private var onlyUnread = false
    @State private var activityFilter = ActivityFilter.all
    @State private var source: Source?

    private var filtered: [Mention] {
        onlyUnread ? selectedItems.filter { model.unreadIDs.contains($0.id) } : selectedItems
    }

    private var needsConnection: [Source] {
        Source.allCases.filter { model.states[$0]?.kind == .needsAttention }
    }

    private func sourceName(_ source: Source?) -> String {
        guard let source else { return "All items" }
        return source == .email && model.gmailConfigured ? "Gmail" : source.name
    }

    private var selectedItems: [Mention] {
        model.rows.filter { (source == nil || $0.source == source) && activityFilter.includes($0, review: drafts.review(for: $0)) }
    }

    var body: some View {
        HStack(spacing: 0) {
            VStack(alignment: .leading, spacing: 4) {
                Text("Inbox")
                    .font(.headline)
                    .padding(.horizontal, 8)
                    .padding(.bottom, 8)
                sourceButton(nil, count: model.rows.count)
                Divider().padding(.vertical, 5)
                ForEach(Source.allCases) { candidate in
                    sourceButton(candidate, count: model.rows.lazy.filter { $0.source == candidate }.count)
                }
                Spacer()
                Button { model.showConnections() } label: {
                    Label("Connections…", systemImage: "gearshape")
                        .frame(maxWidth: .infinity, alignment: .leading)
                }
                .buttonStyle(.plain)
                .padding(8)
            }
            .padding(.horizontal, 10)
            .padding(.vertical, 16)
            .frame(width: 166)
            .frame(maxHeight: .infinity)
            .background(.regularMaterial)
            Divider()
            itemList
        }
        .frame(minWidth: 640, idealWidth: 840, maxWidth: .infinity,
               minHeight: 400, idealHeight: 600, maxHeight: .infinity)
    }

    private func sourceButton(_ candidate: Source?, count: Int) -> some View {
        let selected = source == candidate
        return Button { source = candidate } label: {
            HStack(spacing: 9) {
                Image(systemName: candidate?.glyph ?? "tray.full")
                    .frame(width: 17)
                    .foregroundStyle(selected ? Color.white : candidate?.tint ?? .accentColor)
                Text(sourceName(candidate))
                    .fontWeight(selected ? .semibold : .regular)
                Spacer(minLength: 5)
                Text(count, format: .number)
                    .font(.callout.monospacedDigit())
                    .foregroundStyle(selected ? Color.white : Color.secondary)
            }
            .padding(.horizontal, 8)
            .frame(height: 32)
            .foregroundStyle(selected ? Color.white : Color.primary)
            .background(selected ? Color.accentColor : .clear,
                        in: RoundedRectangle(cornerRadius: 6))
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .accessibilityLabel(sourceName(candidate))
        .accessibilityValue("\(count) items")
        .accessibilityAddTraits(selected ? .isSelected : [])
    }

    private var itemList: some View {
        VStack(alignment: .leading, spacing: 0) {
            HStack(spacing: 10) {
                Text(sourceName(source)).font(.title2.weight(.semibold))
                Spacer()
                if source == nil || source == .github {
                    AutoPostToggle(drafts: drafts).toggleStyle(.switch).controlSize(.small)
                }
                Menu {
                    if !model.unreadIDs.isEmpty {
                        Button("Mark entire inbox as read") { model.markAllRead() }
                    }
                    Button("Connections…") { model.showConnections() }
                    Divider()
                    Button("Quit MentionBar") { model.quit() }
                } label: {
                    Image(systemName: "ellipsis.circle").font(.title3)
                }
                .menuStyle(.borderlessButton)
                .menuIndicator(.hidden)
                .fixedSize()
                .accessibilityLabel("More options")
            }
            .padding(.horizontal, 18)
            .padding(.top, 16)

            HStack {
                Picker("Read status", selection: $onlyUnread) {
                    Text("All (\(selectedItems.count))").tag(false)
                    Text("Unread (\(selectedItems.filter { model.unreadIDs.contains($0.id) }.count))").tag(true)
                }
                .pickerStyle(.segmented)
                .labelsHidden()
                .fixedSize()
                Spacer()
                Picker("Activity", selection: $activityFilter) {
                    ForEach(ActivityFilter.allCases, id: \.self) { Text($0.rawValue).tag($0) }
                }
                .labelsHidden().pickerStyle(.menu).fixedSize()
                .accessibilityLabel("Filter by response or bot activity")
            }
            .padding(.horizontal, 18)
            .padding(.vertical, 12)
            Divider()

            if !needsConnection.isEmpty {
                Button { model.showConnections() } label: {
                    HStack(spacing: 8) {
                        Image(systemName: "exclamationmark.circle.fill")
                            .foregroundStyle(.orange)
                        Text(needsConnection.count == 1
                             ? "\(needsConnection[0].name) needs attention"
                             : "\(needsConnection.count) connections need attention")
                        Spacer()
                        Image(systemName: "chevron.right")
                            .font(.caption.weight(.semibold))
                            .foregroundStyle(.secondary)
                    }
                    .font(.callout)
                    .padding(.horizontal, 18)
                    .padding(.vertical, 9)
                    .contentShape(Rectangle())
                }
                .buttonStyle(.plain)
                .background(Color.orange.opacity(0.07))
                .help("Show connection details")
                Divider()
            }

            if let message = drafts.message {
                HStack {
                    Text(message).font(.callout)
                    Spacer()
                    Button { drafts.message = nil } label: { Image(systemName: "xmark") }
                        .buttonStyle(.borderless).accessibilityLabel("Dismiss")
                }.padding(.horizontal, 18).padding(.vertical, 8)
                Divider()
            }

            if filtered.isEmpty {
                emptyState.frame(maxWidth: .infinity, maxHeight: .infinity)
            } else {
                ScrollView {
                    LazyVStack(alignment: .leading, spacing: 0) {
                        ForEach(filtered) { mention in
                            let pr = PRExplainerLibrary.pullRequest(mention)
                            MentionRow(mention: mention, unread: model.unreadIDs.contains(mention.id),
                                       checking: model.activityChecks.contains(mention.source),
                                       review: drafts.review(for: mention),
                                       prNumber: pr?.lastPathComponent,
                                       grades: drafts.grades(for: mention),
                                       history: drafts.gradeHistory(for: mention),
                                       openGrade: { summary, dimension in model.presentGrades?(mention, summary, dimension) },
                                       openSlackLink: { model.openSlackTarget($0, for: mention) },
                                       acknowledge: { model.markRead(mention.id) },
                                       explain: pr == nil ? nil : { model.presentExplainer?(mention) }) {
                                model.openAlert(mention)
                            }
                            .contextMenu {
                                if model.unreadIDs.contains(mention.id) {
                                    Button("Mark as read") { model.markRead(mention.id) }
                                }
                                if mention.url != nil {
                                    Button("Open in \(mention.source.name)") { model.open(mention) }
                                }
                            }
                            Divider().padding(.leading, 61)
                        }
                    }
                }
            }

            Divider()
            HStack(spacing: 8) {
                if model.isChecking {
                    ProgressView().controlSize(.small).scaleEffect(0.78).frame(width: 14)
                    Text("Checking…")
                } else {
                    Image(systemName: "clock")
                    if let next = source == .slack ? model.nextSlackCheck : model.nextCheck {
                        Text("Next check \(next.formatted(date: .omitted, time: .shortened))")
                    } else {
                        Text(source == .slack ? "Checks every 3 minutes" : "Checks every 15 minutes")
                    }
                }
                Spacer()
                Button { model.refresh() } label: { Label("Check now", systemImage: "arrow.clockwise") }
                    .disabled(model.isChecking)
            }
            .buttonStyle(.borderless)
            .foregroundStyle(.secondary)
            .font(.callout)
            .padding(.horizontal, 18)
            .frame(height: 39)
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity)
    }

    private var emptyState: some View {
        let filteredOut = !model.rows.isEmpty && (onlyUnread || source != nil || activityFilter != .all)
        let connected = model.states.values.contains { $0.kind == .healthy }
        let heading = activityFilter != .all ? "No items match this activity filter" : filteredOut
            ? (onlyUnread ? "No unread mentions" : "No mentions from \(source?.name ?? "this source")")
            : (model.isChecking ? "Checking for mentions…" : "No mentions yet")
        return VStack(spacing: 10) {
            Image(systemName: filteredOut && onlyUnread ? "checkmark.circle" : "tray")
                .font(.system(size: 30, weight: .light))
                .foregroundStyle(.secondary)
                .accessibilityHidden(true)
            Text(heading).font(.headline)
            if !filteredOut && !model.isChecking {
                if !connected && !needsConnection.isEmpty {
                    Button("Set up connections…") { model.showConnections() }
                } else {
                    Text("New mentions and review requests appear here.")
                        .font(.callout).foregroundStyle(.secondary)
                }
            }
        }
        .multilineTextAlignment(.center)
        .padding(20)
    }
}

private struct MentionRow: View {
    let mention: Mention
    let unread: Bool
    let checking: Bool
    let review: LocalReview?
    let prNumber: String?
    let grades: PRReviewGradeSummary?
    let history: PRReviewGradeSummary?
    let openGrade: (PRReviewGradeSummary, String) -> Void
    let openSlackLink: (URL) -> Void
    let acknowledge: () -> Void
    let explain: (() -> Void)?
    let action: () -> Void
    @State private var hovering = false

    var body: some View {
        VStack(alignment: .leading, spacing: 4) {
            HStack(alignment: .top, spacing: 10) {
                openButton
                if unread {
                    Button("Acknowledge", action: acknowledge)
                        .buttonStyle(.bordered)
                        .controlSize(.small)
                        .fixedSize()
                        .help("Mark this alert as read in MentionBar")
                        .accessibilityHint("Marks this alert as read in MentionBar.")
                } else {
                    Label("Read", systemImage: "checkmark")
                        .font(.caption)
                        .foregroundStyle(.secondary)
                        .fixedSize()
                }
            }
            if let requests = mention.slackRequests {
                VStack(alignment: .leading, spacing: 5) {
                    ForEach(requests.indices, id: \.self) { index in
                        let item = requests[index]
                        if let url = item.url {
                            Button { openSlackLink(url) } label: {
                                HStack(spacing: 5) {
                                    Image(systemName: item.action == .review ? "text.bubble" : "arrow.up.right.square")
                                    Text(verbatim: item.label + " · " + (item.title ?? item.reference))
                                        .lineLimit(2)
                                    if let status = item.status {
                                        Text(verbatim: status).foregroundStyle(.secondary)
                                    } else if item.title == nil {
                                        Text("Details unavailable").foregroundStyle(.secondary)
                                    }
                                }.font(.callout)
                            }
                            .buttonStyle(.borderless)
                            .help("Open " + item.reference)
                        }
                    }
                }.padding(.leading, 43)
            }
            HStack(spacing: 8) {
                if let review {
                    let tint: Color = review.state == .failed ? .orange : .accentColor
                    let badge = HStack(spacing: 4) {
                        Label(review.state.label, systemImage: review.state.symbol)
                        if review.inHerdr {
                            Image(systemName: "arrow.up.right").font(.system(size: 9, weight: .semibold))
                        }
                    }
                    .font(.caption.weight(.semibold))
                    .foregroundStyle(tint)
                    .padding(.horizontal, 7).padding(.vertical, 3)
                    .background(tint.opacity(0.10), in: RoundedRectangle(cornerRadius: 5))
                    if review.inHerdr {
                        Button(action: action) { badge }
                            .buttonStyle(.plain)
                            .help("Open this PR’s Claude tab in Herdr")
                            .accessibilityLabel(review.state.label + ". Open in Herdr")
                    } else { badge }
                }
                if review == nil || mention.activity?.actions.isEmpty == false {
                    ActivityBadge(mention: mention, checking: checking)
                } else if let context = mention.activity?.context {
                    Text(context).font(.caption).foregroundStyle(.secondary)
                }
                if let explain {
                    Button(action: explain) {
                        Label("Private explainer", systemImage: "lock.doc")
                            .font(.caption.weight(.medium))
                    }
                    .buttonStyle(.borderless)
                    .help("Read Claude’s private explanation and diagram for this PR")
                }
            }.padding(.leading, 43)
            if let summary = grades ?? history {
                VStack(alignment: .leading, spacing: 4) {
                    HStack(spacing: 8) {
                        if grades != nil {
                            Text("Review grades").font(.caption.weight(.medium)).foregroundStyle(.secondary)
                        }
                        Button {
                            openGrade(summary, summary.weakestPass?.dimension ?? "")
                        } label: {
                            Label("Grade history", systemImage: "clock.arrow.circlepath")
                        }
                        .font(.caption.weight(.medium)).buttonStyle(.borderless)
                        if grades == nil {
                            Text("Last graded commit " + summary.head.prefix(8)).font(.caption).foregroundStyle(.secondary)
                        }
                    }
                    if let grades {
                        ViewThatFits(in: .horizontal) {
                            HStack(spacing: 6) { gradeButtons(grades) }.fixedSize(horizontal: true, vertical: false)
                            LazyVGrid(columns: [GridItem(.adaptive(minimum: 122), spacing: 6, alignment: .leading)],
                                      alignment: .leading, spacing: 4) { gradeButtons(grades) }
                        }
                    }
                }
                .padding(.leading, 43).padding(.top, 3)
            }
        }
        .padding(.horizontal, 18).padding(.vertical, 9)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(hovering ? Color.primary.opacity(0.05) : .clear)
        .onHover { hovering = $0 }
    }

    private var openButton: some View {
        Button(action: action) {
            HStack(alignment: .top, spacing: 11) {
                SourceIcon(source: mention.source)
                    .overlay(alignment: .topLeading) {
                        if unread {
                            Circle().fill(.tint).frame(width: 7, height: 7)
                                .offset(x: -8, y: 3)
                        }
                    }
                VStack(alignment: .leading, spacing: 3) {
                    HStack {
                        Text(mention.source.name).font(.caption.weight(.medium))
                        if let prNumber {
                            Text(verbatim: "#" + prNumber).font(.caption.monospacedDigit())
                        }
                        Spacer()
                        Text(mention.date, format: .relative(presentation: .named, unitsStyle: .abbreviated))
                            .font(.caption)
                            .help(mention.date.formatted())
                    }
                    .foregroundStyle(.secondary)
                    Text(mention.title)
                        .font(.system(size: 13, weight: unread ? .semibold : .regular))
                        .lineLimit(2)
                    if !mention.detail.isEmpty {
                        Text(mention.detail).font(.callout).foregroundStyle(.secondary).lineLimit(2)
                    }
                }
            }
            .frame(maxWidth: .infinity, alignment: .leading)
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .accessibilityValue(unread ? "Unread" : "Read")
        .help(review?.inHerdr == true ? "Open review in Herdr" : mention.url == nil ? "Mark as read" : "Open in \(mention.source.name)")
    }

    private func gradeButtons(_ summary: PRReviewGradeSummary) -> some View {
        ForEach(summary.passes, id: \.dimension) { pass in
            let grade = pass.grade ?? "Ungraded"
            Button {
                openGrade(summary, pass.dimension)
            } label: {
                HStack(spacing: 4) {
                    Text(verbatim: pass.dimension)
                    Text(verbatim: grade).fontWeight(.semibold).foregroundStyle(Color.accentColor)
                }
                .font(.caption)
            }
            .buttonStyle(.bordered).controlSize(.small)
            .accessibilityLabel(pass.dimension + " " + grade)
            .help("Read the " + pass.dimension.lowercased() + " grade in MentionBar")
        }
    }
}

struct ConnectionsView: View {
    @ObservedObject var model: Monitor
    @State private var launchError: String?

    var body: some View {
        Form {
            Button { model.showInbox() } label: {
                Label("View inbox", systemImage: "tray.full")
            }
            .buttonStyle(.borderedProminent)
            Section("Sources") {
                ForEach(Source.allCases) { source in
                    ConnectionRow(model: model, source: source)
                }
            }

            Section("Activity tracking") { BotLoginSetting(model: model) }

            Section("Claude PR reviews") { ClaudeReviewConnection(drafts: model.drafts) }

            Section("Monitoring") {
                LabeledContent("Check interval") {
                    HStack {
                        Text("Slack every 3 minutes · Other sources every 15 minutes").foregroundStyle(.secondary)
                        Button("Check now") { model.refresh() }
                            .disabled(model.isChecking)
                    }
                }
                if let error = model.storageError {
                    Label(error, systemImage: "exclamationmark.triangle").font(.callout).foregroundStyle(.orange)
                }
                Toggle("Open MentionBar at login", isOn: Binding(
                    get: { model.launchAtLogin },
                    set: { enabled in
                        do {
                            try model.setLaunchAtLogin(enabled)
                            launchError = nil
                        } catch {
                            launchError = error.localizedDescription
                        }
                    }
                ))
                if let error = launchError ?? model.loginError {
                    Label(error, systemImage: "exclamationmark.triangle").font(.callout).foregroundStyle(.orange)
                }
                LabeledContent {
                    Button("Manage…") { model.requestNotifications() }
                } label: {
                    Text("Notifications")
                    Text(model.notifications).font(.callout).foregroundStyle(.secondary)
                }
            }
        }
        .formStyle(.grouped)
        .frame(minWidth: 490, idealWidth: 510, minHeight: 540, idealHeight: 640)
        .sheet(isPresented: $model.gmailSetupPresented) {
            GmailSetupView(model: model)
        }
    }
}

private struct GmailSetupView: View {
    @ObservedObject var model: Monitor
    @State private var address = ""
    @State private var appPassword = ""
    @State private var disconnectError: String?
    @State private var confirmDisconnect = false

    private let appPasswords = URL(string: "https://myaccount.google.com/apppasswords")!

    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            Label(model.gmailConfigured ? "Gmail connection" : "Connect Gmail", systemImage: "envelope")
                .font(.title2.weight(.semibold))
            if model.isConnectingGmail {
                HStack(spacing: 10) {
                    ProgressView().controlSize(.small)
                    Text("Checking your Gmail connection…")
                }
            } else {
                Text("MentionBar reads your inbox through IMAP and stores the app password in this Mac’s Keychain.")
                VStack(alignment: .leading, spacing: 5) {
                    Link("Create a Google app password ↗", destination: appPasswords)
                    Text("Choose your Gmail account, name the app MentionBar, and copy the generated password. Google requires 2-Step Verification. Your organization may restrict app passwords.")
                        .font(.callout).foregroundStyle(.secondary)
                }
                VStack(alignment: .leading, spacing: 5) {
                    Text("Gmail address")
                    TextField("you@example.com", text: $address)
                        .textContentType(.emailAddress)
                        .textFieldStyle(.roundedBorder)
                }
                VStack(alignment: .leading, spacing: 5) {
                    Text("Google app password")
                    SecureField("16-character app password", text: $appPassword)
                        .textFieldStyle(.roundedBorder)
                }
                if let error = disconnectError ?? model.gmailSignInError {
                    Text(error).font(.callout).foregroundStyle(.red).textSelection(.enabled)
                }
            }
            Divider()
            HStack {
                if model.gmailConfigured && !model.isConnectingGmail {
                    Button("Disconnect…") { confirmDisconnect = true }
                }
                Spacer()
                Button(model.isConnectingGmail ? "Cancel" : "Close") {
                    if model.isConnectingGmail { model.cancelGmailSignIn() }
                    model.gmailSetupPresented = false
                }
                .keyboardShortcut(.cancelAction)
                if !model.isConnectingGmail {
                    Button("Connect") {
                        disconnectError = nil
                        model.connectGmail(address: address.trimmingCharacters(in: .whitespacesAndNewlines), appPassword: appPassword)
                        appPassword = ""
                    }
                    .keyboardShortcut(.defaultAction)
                    .disabled(address.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty ||
                              appPassword.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty)
                }
            }
        }
        .fixedSize(horizontal: false, vertical: true)
        .padding(22)
        .frame(width: 430)
        .interactiveDismissDisabled(model.isConnectingGmail)
        .onDisappear { appPassword = "" }
        .alert("Disconnect Gmail from MentionBar?", isPresented: $confirmDisconnect) {
            Button("Cancel", role: .cancel) {}
            Button("Disconnect", role: .destructive) {
                do {
                    try model.disconnectGmail()
                    model.gmailSetupPresented = false
                } catch { disconnectError = error.localizedDescription }
            }
        } message: {
            Text("This removes the saved Gmail sign-in from this Mac.")
        }
    }
}

private struct ConnectionRow: View {
    @ObservedObject var model: Monitor
    let source: Source
    @State private var editingToken = false
    @State private var token = ""
    @State private var saved = false
    @State private var errorText: String?

    private var supportsToken: Bool { source == .linear || source == .slack }
    private var status: SourceStatus? { model.states[source] }

    var body: some View {
        VStack(alignment: .leading, spacing: 9) {
            HStack(alignment: .top, spacing: 11) {
                SourceIcon(source: source)
                VStack(alignment: .leading, spacing: 3) {
                    Text(source.name).font(.headline)
                    HStack(alignment: .firstTextBaseline, spacing: 5) {
                        statusIcon
                        Text(status?.message ?? "Waiting for first check")
                            .font(.callout)
                            .foregroundStyle(.secondary)
                            .fixedSize(horizontal: false, vertical: true)
                            .textSelection(.enabled)
                    }
                    if supportsToken {
                        Text(saved ? "Using a saved token" : "Using the connection in Claude Code")
                            .font(.caption).foregroundStyle(.secondary)
                    }
                    if let date = status?.lastSuccess {
                        Text("Last successful check \(date.formatted(date: .abbreviated, time: .shortened))")
                            .font(.caption).foregroundStyle(.secondary)
                    }
                }
                Spacer(minLength: 3)
                if source == .email {
                    Button(model.gmailConfigured ? "Manage Gmail…" : "Connect Gmail…") {
                        model.gmailSetupPresented = true
                    }
                }
                if supportsToken && !editingToken {
                    Button(saved ? "Edit token…" : "Use token…") {
                        editingToken = true
                        errorText = nil
                    }
                }
            }
            if editingToken {
                VStack(alignment: .leading, spacing: 7) {
                    Text(source == .slack ? "Slack user token" : "Linear personal API key")
                        .font(.callout.weight(.medium))
                    SecureField(saved ? "Enter a replacement" : "Paste token", text: $token)
                        .textFieldStyle(.roundedBorder)
                        .onSubmit(save)
                    Text(source == .slack
                         ? "Mention search uses search:read. For reply status, grant history access for the conversations you track: channels:history, groups:history, im:history, or mpim:history."
                         : "A saved API key overrides the Claude connection. Create a read-only key in Linear’s Security & access settings. MentionBar stores it in your Mac keychain.")
                        .font(.caption).foregroundStyle(.secondary)
                        .fixedSize(horizontal: false, vertical: true)
                    HStack {
                        if saved {
                            Button("Use default connection") {
                                do {
                                    try model.removeToken(for: source)
                                    saved = false
                                    dismissEditor()
                                } catch { errorText = error.localizedDescription }
                            }
                        }
                        Spacer()
                        Button("Cancel", action: dismissEditor)
                        Button("Save", action: save)
                            .buttonStyle(.borderedProminent)
                            .disabled(token.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty)
                    }
                }
                .padding(.leading, 43)
            }
            if let errorText {
                Text(errorText).font(.callout).foregroundStyle(.red)
                    .fixedSize(horizontal: false, vertical: true)
            }
        }
        .padding(.vertical, 4)
        .onAppear { if supportsToken { saved = model.hasToken(for: source) } }
    }

    @ViewBuilder private var statusIcon: some View {
        switch status?.kind {
        case .healthy: Image(systemName: "checkmark.circle.fill").foregroundStyle(.green)
        case .needsAttention: Image(systemName: "exclamationmark.circle.fill").foregroundStyle(.orange)
        case .checking: Image(systemName: "arrow.clockwise").foregroundStyle(.secondary)
        default: Image(systemName: "clock").foregroundStyle(.secondary)
        }
    }

    private func save() {
        let input = token.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !input.isEmpty else { return }
        do {
            try model.saveToken(input, for: source)
            saved = true
            dismissEditor()
        } catch { errorText = error.localizedDescription }
    }

    private func dismissEditor() {
        token = ""
        errorText = nil
        editingToken = false
    }
}
