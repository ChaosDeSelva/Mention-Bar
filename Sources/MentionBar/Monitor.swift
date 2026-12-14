import AppKit
import Combine
import ServiceManagement
import UserNotifications

private struct GmailAccount: Codable {
    let address: String
    let grant: GmailGrant?
    let appPassword: String?

    static func saved() throws -> Self? {
        guard let entry = try Credentials.token(for: .email) else { return nil }
        guard let account = try? JSONDecoder().decode(Self.self, from: Data(entry.utf8)) else {
            throw ProviderFailure("Reconnect Gmail to replace its unreadable saved authorization.")
        }
        return account
    }

    func save() throws {
        try Credentials.save(String(decoding: try JSONEncoder().encode(self), as: UTF8.self), for: .email)
    }
}

@MainActor
final class Monitor: ObservableObject {
    let drafts = DraftInbox()
    let explainers = PRExplainerLibrary()
    @Published private var inbox: Inbox
    @Published private(set) var nextCheck: Date?
    @Published private(set) var nextSlackCheck: Date?
    @Published private(set) var launchAtLogin = false
    @Published private(set) var loginError: String?
    @Published private(set) var notifications = "Checking permission…"
    @Published private(set) var storageError: String?
    @Published private(set) var githubBotLogin = UserDefaults.standard.string(forKey: "githubActivityBotLogin") ?? ""
    @Published private(set) var activityChecks: Set<Source> = []

    @Published private(set) var gmailConfigured = false
    @Published private(set) var isConnectingGmail = false
    @Published private(set) var gmailSignInError: String?
    @Published var gmailSetupPresented = false
    private var gmailSignIn: Task<Void, Never>?
    private var continueWithMail = false

    var rows: [Mention] { inbox.rows }
    var unreadIDs: Set<String> { inbox.unreadIDs }
    var states: [Source: SourceStatus] { inbox.states }
    var isChecking: Bool { !activeChecks.isEmpty }

    var presentConnections: (() -> Void)?
    var presentInbox: (() -> Void)?
    var presentExplainer: ((Mention) -> Void)?
    var presentGrades: ((Mention, PRReviewGradeSummary, String) -> Void)?
    private var activeChecks: [Source: UUID] = [:]
    private var timer: Timer?
    private var slackTimer: Timer?
    private var wakeObserver: NSObjectProtocol?
    private let stateFile: URL
    private let interval: TimeInterval = 15 * 60
    private var canSave = true

    init() {
        let support = FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask)[0]
        stateFile = support.appendingPathComponent("MentionBar/inbox.json")
        do {
            inbox = try JSONDecoder().decode(Inbox.self, from: Data(contentsOf: stateFile))
        } catch {
            inbox = Inbox()
            if (error as NSError).code != NSFileReadNoSuchFileError {
                storageError = "Could not read the saved inbox. Your existing file has been preserved."
                canSave = false
            }
        }
        gmailConfigured = Credentials.exists(.email)
        let defaults = UserDefaults.standard
        if defaults.object(forKey: "continueWithAppleMail") == nil {
            defaults.set(!gmailConfigured && inbox.states[.email]?.lastSuccess != nil, forKey: "continueWithAppleMail")
        }
        continueWithMail = defaults.bool(forKey: "continueWithAppleMail")
    }

    func start() {
        drafts.start()
        explainers.sync()
        launchAtLogin = SMAppService.mainApp.status == .enabled
        if !UserDefaults.standard.bool(forKey: "didSetUpLogin") {
            do { try setLaunchAtLogin(true) } catch { loginError = error.localizedDescription }
            UserDefaults.standard.set(true, forKey: "didSetUpLogin")
        }
        requestNotifications(openSettings: false)
        wakeObserver = NSWorkspace.shared.notificationCenter.addObserver(
            forName: NSWorkspace.didWakeNotification, object: nil, queue: .main
        ) { [weak self] _ in
            Task { @MainActor in
                guard let self else { return }
                if self.nextCheck.map({ $0 <= Date() }) ?? true { self.refresh() }
                else if self.nextSlackCheck.map({ $0 <= Date() }) ?? true { self.refreshSlack() }
            }
        }
        refresh()
    }

    func refresh() {
        timer?.invalidate()
        let now = Date()
        nextCheck = now.addingTimeInterval(interval)
        let checkTimer = Timer(timeInterval: interval, repeats: false) { [weak self] _ in
            Task { @MainActor in self?.refresh() }
        }
        RunLoop.main.add(checkTimer, forMode: .common)
        timer = checkTimer
        scheduleSlack(from: now)
        for source in Source.allCases where activeChecks[source] == nil { check(source, at: now) }
    }

    private func scheduleSlack(from now: Date) {
        slackTimer?.invalidate()
        let delay: TimeInterval = 3 * 60
        nextSlackCheck = now.addingTimeInterval(delay)
        let timer = Timer(timeInterval: delay, repeats: false) { [weak self] _ in
            Task { @MainActor in self?.refreshSlack() }
        }
        RunLoop.main.add(timer, forMode: .common)
        slackTimer = timer
    }

    private func refreshSlack() {
        let now = Date()
        scheduleSlack(from: now)
        if activeChecks[.slack] == nil { check(.slack, at: now, recheckActivity: false) }
    }

    private func check(_ source: Source, at started: Date, recheckActivity: Bool = true) {
        let checkID = UUID()
        activeChecks[source] = checkID
        let since = inbox.since(source, at: started)
        inbox.states[source, default: SourceStatus()].kind = .checking
        inbox.states[source]?.message = "Checking…"
        let allowMail = continueWithMail
        Task {
            do {
                let (fetched, via) = try await Self.fetch(source, since: since, allowMail: allowMail)
                guard activeChecks[source] == checkID else { return }
                let mentions: [Mention]
                if source == .slack {
                    mentions = await SlackDMTriage.alerts(from: fetched, previous: inbox.rows, now: started) { urls in
                        let key = urls.contains(where: { $0.host == "linear.app" }) ? try? Credentials.token(for: .linear) : nil
                        return await SlackLinkLookup.resolve(urls, linearToken: key)
                    }
                } else { mentions = fetched }
                guard activeChecks[source] == checkID else { return }
                _ = inbox.receive(mentions, from: source, started: started, via: via)
                if source == .github, persist() {
                    explainers.sync()
                    Task { await drafts.dispatch() }
                }
            } catch {
                guard activeChecks[source] == checkID else { return }
                inbox.states[source, default: SourceStatus()].kind = .needsAttention
                inbox.states[source]?.message = error.localizedDescription
            }
            inbox.prunePendingNotifications(at: started)
            if persist(), source == .slack { await notifyPending(source, checkID: checkID) }
            while activeChecks[source] == checkID {
                let candidates = inbox.activityCandidates(for: source).filter { recheckActivity || $0.activity == nil }
                guard !candidates.isEmpty else { break }
                activityChecks.insert(source)
                let bot = githubBotLogin
                let statuses = (try? await Self.fetchActivity(source, rows: candidates, bot: bot.isEmpty ? nil : bot)) ?? [:]
                guard activeChecks[source] == checkID else { return }
                if (source == .github || source == .linear) && bot != githubBotLogin { continue }
                inbox.applyActivity(statuses, checkedIDs: Set(candidates.map(\.id)), at: Date())
                break
            }
            guard activeChecks[source] == checkID else { return }
            if persist() { await notifyPending(source, checkID: checkID) }
            guard activeChecks[source] == checkID else { return }
            activeChecks[source] = nil
            activityChecks.remove(source)
        }
    }

    nonisolated private static func fetchActivity(_ source: Source, rows: [Mention],
                                                 bot: String?) async throws -> [String: AlertActivity] {
        switch source {
        case .github:
            return try await GitHubActivity.resolve(rows, botLogin: bot)
        case .email:
            guard let account = try GmailAccount.saved() else { return [:] }
            if let password = account.appPassword {
                return try await GmailIMAP.activities(rows, address: account.address, appPassword: password)
            }
            if let grant = account.grant {
                let token = try await GmailOAuth.accessToken(for: grant)
                return try await Gmail.activities(rows, accessToken: token)
            }
            return [:]
        case .linear, .slack:
            if let token = try Credentials.token(for: source) {
                return try await SlackLinear.activities(rows, source: source, token: token, botLogin: bot)
            }
            return try await ClaudeFeed.activities(rows, source: source, botLogin: bot)
        }
    }

    func saveBotLogin(_ input: String) throws {
        var login = input.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        if login.hasPrefix("@") { login.removeFirst() }
        guard login.isEmpty || (login.count <= 100 && login.range(of: #"^[a-z0-9][a-z0-9_-]*(\[bot\])?$"#, options: .regularExpression) != nil) else {
            throw ProviderFailure("Enter the bot’s GitHub login, including [bot] if GitHub shows it.")
        }
        guard login != githubBotLogin else { return }
        githubBotLogin = login
        UserDefaults.standard.set(login, forKey: "githubActivityBotLogin")
        inbox.invalidateReviewActivity()
        persist()
        for source in [Source.github, .linear] where activeChecks[source] == nil { check(source, at: Date()) }
    }

    nonisolated private static func fetch(_ source: Source, since: Date, allowMail: Bool) async throws -> ([Mention], String) {
        switch source {
        case .github:
            return (try await GitHubMail.github(since: since), "Connected via GitHub CLI")
        case .email:
            if let account = try GmailAccount.saved() {
                if let password = account.appPassword {
                    let messages = try await GmailIMAP.fetch(since: since, address: account.address, appPassword: password)
                    return (messages, "Connected via Gmail IMAP · \(account.address)")
                }
                if let grant = account.grant {
                    let token = try await GmailOAuth.accessToken(for: grant)
                    return (try await Gmail.fetch(since: since, accessToken: token), "Connected to Gmail · \(account.address)")
                }
                throw ProviderFailure("Reconnect Gmail to replace the saved credential.")
            }
            if allowMail { return (try await GitHubMail.email(since: since), "Connected via Apple Mail") }
            throw ProviderFailure("Connect Gmail to check unread messages addressed to you.")
        case .slack, .linear:
            if let token = try Credentials.token(for: source) {
                return (try await SlackLinear.fetch(source, since: since, token: token), "Connected via saved credential")
            }
            return (try await ClaudeFeed.fetch(source, since: since), "Connected via Claude Code")
        }
    }

    @discardableResult
    private func persist() -> Bool {
        guard canSave else { return false }
        do {
            try FileManager.default.createDirectory(at: stateFile.deletingLastPathComponent(),
                withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
            try JSONEncoder().encode(inbox).write(to: stateFile, options: .atomic)
            try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: stateFile.path)
            storageError = nil
            return true
        } catch {
            storageError = "Could not save your inbox. Check the available disk space and folder permissions."
            return false
        }
    }

    func markRead(_ id: String) {
        guard inbox.unreadIDs.contains(id) else { return }
        inbox.markRead(id)
        persist()
    }

    func markAllRead() {
        inbox.markAllRead()
        persist()
    }

    func open(_ mention: Mention) {
        if let url = mention.url {
            let allowed = url.scheme?.lowercased() == "https" ||
                (mention.source == .email && url.scheme?.lowercased() == "message")
            guard allowed, NSWorkspace.shared.open(url) else { return }
        }
        markRead(mention.id)
    }

    func openAlert(_ mention: Mention) {
        if let review = drafts.review(for: mention), review.inHerdr {
            drafts.open(review) { self.markRead(mention.id) }
        } else {
            open(mention)
        }
    }

    func openSlackTarget(_ url: URL, for mention: Mention) {
        guard mention.source == .slack, mention.slackRequests?.contains(where: { $0.url == url }) == true,
              let target = SlackDMIntent.targetURL(url.absoluteString), NSWorkspace.shared.open(target) else { return }
        markRead(mention.id)
    }

    func connectGmail(address: String, appPassword: String) {
        let email = address.trimmingCharacters(in: .whitespacesAndNewlines)
        let password = appPassword.filter { !$0.isWhitespace }
        guard email.utf8.count <= 254, email.range(of: #"^[^\s@]+@[^\s@]+\.[^\s@]+$"#, options: .regularExpression) != nil,
              !email.unicodeScalars.contains(where: CharacterSet.controlCharacters.contains) else {
            gmailSignInError = "Enter your full Gmail or Google Workspace email address."
            return
        }
        guard password.count == 16, password.utf8.allSatisfy({ (65...90).contains($0) || (97...122).contains($0) || (48...57).contains($0) }) else {
            gmailSignInError = "Enter the 16-character app password generated by Google."
            return
        }
        verifyAndSaveGmail {
            try await GmailIMAP.verify(address: email, appPassword: password)
            return GmailAccount(address: email, grant: nil, appPassword: password)
        }
    }

    func connectGmail(clientFile: URL) {
        verifyAndSaveGmail {
            let grant = try await GmailOAuth.authorize(clientFile: clientFile)
            let token = try await GmailOAuth.accessToken(for: grant)
            let address = try await Gmail.emailAddress(accessToken: token)
            return GmailAccount(address: address, grant: grant, appPassword: nil)
        }
    }

    private func verifyAndSaveGmail(_ verify: @escaping () async throws -> GmailAccount) {
        guard !isConnectingGmail else { return }
        gmailSignInError = nil
        isConnectingGmail = true
        gmailSignIn = Task {
            defer {
                isConnectingGmail = false
                gmailSignIn = nil
            }
            do {
                let account = try await verify()
                try Task.checkCancellation()
                let prior = try? GmailAccount.saved()
                try account.save()
                gmailConfigured = true
                continueWithMail = false
                UserDefaults.standard.set(false, forKey: "continueWithAppleMail")
                if prior?.address.caseInsensitiveCompare(account.address) == .orderedSame {
                    check(.email, at: Date())
                } else {
                    resetAndCheck(.email)
                }
                gmailSetupPresented = false
                showInbox()
            } catch {
                if !Task.isCancelled { gmailSignInError = error.localizedDescription }
            }
        }
    }

    func cancelGmailSignIn() { gmailSignIn?.cancel() }

    func disconnectGmail() throws {
        cancelGmailSignIn()
        try Credentials.remove(.email)
        gmailConfigured = false
        gmailSignInError = nil
        resetAndCheck(.email)
    }

    func showConnections() { presentConnections?() }
    func showInbox() { presentInbox?() }
    func quit() { NSApp.terminate(nil) }
    func hasToken(for source: Source) -> Bool { Credentials.exists(source) }

    func saveToken(_ token: String, for source: Source) throws {
        try Credentials.save(token, for: source)
        resetAndCheck(source)
    }

    func removeToken(for source: Source) throws {
        try Credentials.remove(source)
        resetAndCheck(source)
    }

    private func resetAndCheck(_ source: Source) {
        inbox.reset(source)
        persist()
        check(source, at: Date())
    }

    func setLaunchAtLogin(_ enable: Bool) throws {
        loginError = nil
        if enable {
            if SMAppService.mainApp.status != .enabled { try SMAppService.mainApp.register() }
            if SMAppService.mainApp.status == .requiresApproval {
                throw ProviderFailure("Allow MentionBar under System Settings → General → Login Items & Extensions.")
            }
        } else {
            try SMAppService.mainApp.unregister()
        }
        launchAtLogin = SMAppService.mainApp.status == .enabled
    }

    func requestNotifications() { requestNotifications(openSettings: true) }

    private func requestNotifications(openSettings: Bool) {
        Task {
            let center = UNUserNotificationCenter.current()
            let settings = await center.notificationSettings()
            if settings.authorizationStatus == .notDetermined {
                do { _ = try await center.requestAuthorization(options: [.alert, .sound]) }
                catch { notifications = error.localizedDescription; return }
            } else if openSettings {
                if let url = URL(string: "x-apple.systempreferences:com.apple.Notifications-Settings.extension?id=local.mentionbar.desktop") {
                    NSWorkspace.shared.open(url)
                }
            }
            let updated = await center.notificationSettings()
            switch updated.authorizationStatus {
            case .authorized, .provisional, .ephemeral: notifications = "Allowed"
            case .denied: notifications = "Off in System Settings"
            default: notifications = "Permission pending"
            }
        }
    }

    private func notifyPending(_ source: Source, checkID: UUID) async {
        let batches = inbox.pendingNotifications.filter { $0.source == source }
        guard !batches.isEmpty else { return }
        let center = UNUserNotificationCenter.current()
        let status = await center.notificationSettings().authorizationStatus
        guard activeChecks[source] == checkID else { return }
        if status == .denied {
            inbox.pendingNotifications.removeAll { $0.source == source }
            persist()
            return
        }
        guard status == .authorized || status == .provisional else { return }
        // The app may have quit after Notification Center accepted a batch but before its receipt reached disk.
        let delivered = await center.deliveredNotifications().map { $0.request.identifier }
        let scheduled = await center.pendingNotificationRequests().map(\.identifier)
        let submitted = Set(delivered + scheduled)
        for batch in batches {
            guard activeChecks[source] == checkID else { return }
            guard let current = inbox.pendingNotifications.first(where: { $0.id == batch.id }) else { continue }
            if !submitted.contains(batch.id.uuidString) {
                let additions = inbox.rows.filter { current.mentionIDs.contains($0.id) }
                guard !additions.isEmpty else { continue }
                do {
                    try await center.add(notificationRequest(for: additions, source: source, id: batch.id))
                } catch {
                    notifications = "Delivery failed: \(error.localizedDescription)"
                    return
                }
            }
            inbox.pendingNotifications.removeAll { $0.id == batch.id }
            if !persist() { return }
        }
    }

    private func notificationRequest(for additions: [Mention], source: Source, id: UUID) -> UNNotificationRequest {
        let content = UNMutableNotificationContent()
        content.sound = .default
        content.threadIdentifier = source.rawValue
        MentionNotificationAction.configure(content, mentionIDs: additions.map(\.id))
        if additions.count == 1, let mention = additions.first {
            if let requests = mention.slackRequests, !requests.isEmpty {
                content.title = mention.title
                content.subtitle = "Slack direct message"
                let links = requests.compactMap { $0.title ?? ($0.url == nil ? nil : $0.reference) }
                content.body = links.isEmpty ? mention.detail : links.joined(separator: " · ")
            } else {
                content.title = source.name
                content.subtitle = drafts.review(for: mention)?.state.label ?? mention.activity?.summary ?? "Status pending"
                content.body = [mention.title, mention.activity?.context].compactMap { $0 }.joined(separator: "\n")
            }
        } else {
            content.title = "\(additions.count) new items from \(source.name)"
            let requested = additions.filter { $0.slackRequests?.isEmpty == false }
            if requested.isEmpty {
                let counts = Dictionary(grouping: additions) { drafts.review(for: $0)?.state.label ?? $0.activity?.summary ?? "Status pending" }
                content.body = counts.keys.sorted().map { "\(counts[$0]?.count ?? 0) · \($0)" }.joined(separator: "\n")
            } else {
                content.subtitle = "\(requested.count) direct \(requested.count == 1 ? "request" : "requests")"
                content.body = requested.prefix(3).map { item in
                    let title = item.slackRequests?.first.flatMap { $0.title ?? ($0.url == nil ? nil : $0.reference) }
                    return [item.title, title].compactMap { $0 }.joined(separator: " · ")
                }.joined(separator: "\n")
            }
        }
        return UNNotificationRequest(identifier: id.uuidString, content: content, trigger: nil)
    }

    func handleNotification(_ action: MentionNotificationAction) {
        switch action {
        case .acknowledge(let ids):
            let unread = inbox.unreadIDs.intersection(ids)
            guard !unread.isEmpty else { return }
            for id in unread { inbox.markRead(id) }
            persist()
        case .open(let id):
            openNotification(id: id)
        }
    }

    private func openNotification(id: String?) {
        guard let id, let mention = rows.first(where: { $0.id == id }) else { presentInbox?(); return }
        if let requests = mention.slackRequests, requests.count == 1, let url = requests[0].url {
            openSlackTarget(url, for: mention)
            return
        }
        Task {
            await drafts.refresh(force: true)
            openAlert(mention)
        }
    }
}

enum MentionNotificationAction: Equatable, Sendable {
    case acknowledge([String])
    case open(String?)

    static let acknowledgeIdentifier = "mentionbar.acknowledge"
    private static let singleCategory = "mentionbar.mention"
    private static let batchCategory = "mentionbar.batch"

    static var categories: Set<UNNotificationCategory> {
        func category(_ id: String, title: String) -> UNNotificationCategory {
            let action = UNNotificationAction(identifier: acknowledgeIdentifier, title: title, options: [])
            return UNNotificationCategory(identifier: id, actions: [action], intentIdentifiers: [], options: [])
        }
        return [category(singleCategory, title: "Acknowledge"), category(batchCategory, title: "Acknowledge these items")]
    }

    static func configure(_ content: UNMutableNotificationContent, mentionIDs: [String]) {
        content.categoryIdentifier = mentionIDs.count == 1 ? singleCategory : batchCategory
        content.userInfo = ["mentionIDs": mentionIDs]
    }

    init?(identifier: String, userInfo: [AnyHashable: Any]) {
        let ids = userInfo["mentionIDs"] as? [String] ?? (userInfo["mentionID"] as? String).map { [$0] } ?? []
        switch identifier {
        case Self.acknowledgeIdentifier:
            guard !ids.isEmpty else { return nil }
            self = .acknowledge(ids)
        case UNNotificationDefaultActionIdentifier:
            self = .open(ids.count == 1 ? ids.first : nil)
        default:
            return nil
        }
    }
}
