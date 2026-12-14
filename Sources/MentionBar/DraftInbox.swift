import Foundation
import Combine

struct ReviewRevision: Codable, Equatable {
    let head: String
    let base: String
    let viewer: String
    let isDraft: Bool
}

struct LocalReview: Decodable, Equatable {
    let id: String
    let url: URL
    let head: String
    let base: String
    let viewer: String
    let isDraft: Bool
    let inHerdr: Bool
    let state: State
    var alertID: String? = nil
    var isLatest: Bool? = nil

    enum State: String, Decodable {
        case ready, posted, reviewing, failed
        case noFindings = "no_findings"

        var label: String {
            switch self {
            case .ready: return "Draft ready"
            case .posted: return "Feedback posted"
            case .reviewing: return "Claude is reviewing"
            case .noFindings: return "No findings"
            case .failed: return "Review needs attention"
            }
        }

        var symbol: String {
            switch self {
            case .ready: return "text.bubble"
            case .posted: return "checkmark.bubble"
            case .reviewing: return "ellipsis.bubble"
            case .noFindings: return "checkmark.circle"
            case .failed: return "exclamationmark.circle"
            }
        }
    }

    func applies(to mention: Mention) -> Bool {
        guard mention.source == .github, mention.url?.absoluteString.lowercased() == url.absoluteString.lowercased() else { return false }
        if let revision = mention.activity?.reviewRevision {
            guard revision.viewer.caseInsensitiveCompare(viewer) == .orderedSame else { return false }
            if state == .ready || state == .reviewing {
                guard revision.head == head, revision.base == base, revision.isDraft == isDraft else { return false }
            }
        }
        if state == .ready || state == .reviewing {
            return !["Closed", "Merged"].contains(mention.activity?.context)
        }
        return true
    }
}

@MainActor
final class DraftInbox: ObservableObject {
    @Published private var byURL: [String: [LocalReview]] = [:]
    @Published private var gradesByURL: [String: [PRReviewGradeSummary]] = [:]
    @Published private(set) var opening: String?
    @Published var message: String?
    @Published private(set) var routingEnabled: Bool?
    @Published private(set) var autoPost: Bool?
    @Published private(set) var changingRouting = false
    private var settingsVersion = 0
    @Published private(set) var routingMessage: String?

    private struct Snapshot: Decodable {
        let drafts: [LocalReview]
        let watchPaths: [String]
        let enabled: Bool
        let autoPost: Bool
    }
    private struct GradeSnapshot: Decodable {
        let reports: [PRReviewGradeSummary]
        let watchPaths: [String]
    }
    private struct Reply: Decodable {
        let ok: Bool?
        let enabled: Bool?
        let autoPost: Bool?
        let message: String?
        let error: String?
        let failed: Int?
    }
    private struct Stamp: Equatable { let modified: Date?; let size: Int?; let inode: UInt64? }
    private var paths: [String] = []
    private var gradePaths: [String] = []
    private var stamps: [String: Stamp] = [:]
    private var lastRead = Date.distantPast
    private var reading = false
    private var dispatching = false
    private var timer: Timer?

    func start() {
        guard timer == nil else { return }
        let folder = FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask)[0]
            .appendingPathComponent("MentionBar")
        paths = ["review-listener.sqlite3", "review-posts.sqlite3"].flatMap { [$0, $0 + "-wal"] }
            .map { folder.appendingPathComponent($0).path }
        gradePaths = ["inbox.json", "review-panels", "review-grade-history"].map { folder.appendingPathComponent($0).path }
        let timer = Timer(timeInterval: 3, repeats: true) { [weak self] _ in
            Task { @MainActor in await self?.refresh() }
        }
        timer.tolerance = 1
        RunLoop.main.add(timer, forMode: .common)
        self.timer = timer
        Task { await refresh(force: true) }
        Task { await readRouting() }
    }

    func review(for mention: Mention) -> LocalReview? {
        guard let url = mention.url, let matches = byURL[url.absoluteString.lowercased()] else { return nil }
        return Self.match(mention, among: matches)
    }

    func grades(for mention: Mention) -> PRReviewGradeSummary? {
        guard let url = mention.url else { return nil }
        return Self.matchGrades(mention, among: gradesByURL[url.absoluteString.lowercased()] ?? [])
    }

    func gradeHistory(for mention: Mention) -> PRReviewGradeSummary? {
        guard mention.source == .github, let url = mention.url,
              let viewer = mention.activity?.reviewRevision?.viewer else { return nil }
        return gradesByURL[url.absoluteString.lowercased()]?
            .filter { $0.viewer.caseInsensitiveCompare(viewer) == .orderedSame }
            .max { $0.completedAt < $1.completedAt }
    }

    func updatedSummary(for review: PRReviewGradeSummary) -> PRReviewGradeSummary? {
        gradesByURL[review.url.absoluteString.lowercased()]?.first { $0.requestID == review.requestID }
    }

    static func matchGrades(_ mention: Mention, among reports: [PRReviewGradeSummary]) -> PRReviewGradeSummary? {
        guard mention.source == .github, let revision = mention.activity?.reviewRevision,
              let url = mention.url?.absoluteString.lowercased() else { return nil }
        return reports.filter {
            $0.url.absoluteString.lowercased() == url && $0.head == revision.head && $0.base == revision.base &&
                $0.viewer.caseInsensitiveCompare(revision.viewer) == .orderedSame
        }.max { $0.completedAt < $1.completedAt }
    }

    func loadGrades(_ summary: PRReviewGradeSummary) async throws -> PRReviewGradeReport {
        let report = try await call("mentionbar_grade_status", ["show", summary.requestID], as: PRReviewGradeReport.self)
        guard report.requestID == summary.requestID, report.url == summary.url,
              report.head == summary.head, report.base == summary.base, report.viewer == summary.viewer else {
            throw ProviderFailure("The saved review changed. Reopen its grades from the inbox.")
        }
        return report
    }

    private func refreshGrades() async {
        do {
            let snapshot = try await call("mentionbar_grade_status", ["list"], as: GradeSnapshot.self)
            let reports = Dictionary(grouping: snapshot.reports) { $0.url.absoluteString.lowercased() }
            if reports != gradesByURL { gradesByURL = reports }
            gradePaths = snapshot.watchPaths
        } catch {
            if !gradesByURL.isEmpty { gradesByURL = [:] }
        }
    }

    static func match(_ mention: Mention, among matches: [LocalReview]) -> LocalReview? {
        let exact = matches.filter { $0.alertID == mention.id }
        let candidates = exact.isEmpty ? matches.filter { review in
            guard review.isLatest != false else { return false }
            guard let id = review.alertID, let stamp = id.split(separator: ":").last.flatMap({ Double($0) }) else { return true }
            return mention.date.timeIntervalSince1970 >= stamp
        } : exact
        let eligible = candidates.filter { $0.applies(to: mention) }
        return eligible.count == 1 ? eligible[0] : nil
    }

    private func fingerprint(_ paths: [String]) -> [String: Stamp] {
        var result: [String: Stamp] = [:]
        for path in paths {
            if let attrs = try? FileManager.default.attributesOfItem(atPath: path) {
                result[path] = Stamp(modified: attrs[.modificationDate] as? Date, size: attrs[.size] as? Int,
                                     inode: (attrs[.systemFileNumber] as? NSNumber)?.uint64Value)
            }
        }
        return result
    }

    private func call<T: Decodable>(_ script: String, _ args: [String], as: T.Type) async throws -> T {
        guard let url = Bundle.main.url(forResource: script, withExtension: "py") else {
            throw ProviderFailure("MentionBar’s review helper is missing.")
        }
        let result = try await GitHubMail.run("/usr/bin/python3", ["-IB", url.path] + args)
        let data = Data(result.output.utf8)
        guard result.status == 0 else {
            throw ProviderFailure((try? JSONDecoder().decode(Reply.self, from: data))?.error ?? "MentionBar could not complete the review operation.")
        }
        return try JSONDecoder().decode(T.self, from: data)
    }

    func refresh(force: Bool = false) async {
        guard !reading else { return }
        let before = fingerprint(paths + gradePaths)
        guard force || before != stamps || Date().timeIntervalSince(lastRead) >= 90 else { return }
        reading = true
        defer { reading = false }
        lastRead = Date()
        let version = settingsVersion
        async let grades: Void = refreshGrades()
        do {
            let result = try await call("mentionbar_draft_status", ["snapshot"], as: Snapshot.self)
            if !changingRouting && version == settingsVersion {
                if autoPost != result.autoPost { autoPost = result.autoPost }
                if routingEnabled != result.enabled { routingEnabled = result.enabled }
            }
            let entries = Dictionary(grouping: result.drafts) { $0.url.absoluteString.lowercased() }
            if entries != byURL { byURL = entries }
            paths = Array(Set(paths.filter { !$0.hasSuffix(".jsonl") } + result.watchPaths))
            stamps = before
        } catch {
            if !byURL.isEmpty { byURL = [:] }
            stamps = before
        }
        await grades
    }

    func open(_ review: LocalReview, onOpened: @escaping () -> Void) {
        guard opening == nil else { return }
        opening = review.id
        message = nil
        Task {
            defer { opening = nil }
            do {
                let reply = try await call("mentionbar_draft_status", ["jump", review.id], as: Reply.self)
                if reply.ok == true {
                    onOpened()
                    message = reply.message
                } else { message = reply.error ?? "Could not open the review tab." }
            } catch { message = error.localizedDescription }
            await refresh(force: true)
        }
    }

    func readRouting() async {
        guard !changingRouting else { return }
        let version = settingsVersion
        do {
            let reply = try await call("mentionbar_mcp", ["--routing-status"], as: Reply.self)
            guard version == settingsVersion else { return }
            routingEnabled = reply.enabled
            autoPost = reply.autoPost
        } catch { routingMessage = error.localizedDescription }
    }

    enum Setting: String { case routing; case autoPost = "auto-post" }

    func set(_ setting: Setting, enabled: Bool) {
        guard !changingRouting else { return }
        changingRouting = true
        settingsVersion += 1
        routingMessage = nil
        Task {
            defer { changingRouting = false }
            do {
                let flag = "--" + (enabled ? "enable-" : "disable-") + setting.rawValue
                let reply = try await call("mentionbar_mcp", [flag], as: Reply.self)
                let changed = setting == .autoPost ? reply.autoPost : reply.enabled
                guard changed == enabled else { throw ProviderFailure(reply.error ?? "Could not save the review setting.") }
                if let value = reply.enabled { routingEnabled = value }
                if let value = reply.autoPost { autoPost = value }
                if setting == .routing && enabled { Task { await dispatch() } }
            } catch {
                routingMessage = error.localizedDescription
                message = error.localizedDescription
            }
        }
    }

    func dispatch() async {
        guard !dispatching else { return }
        dispatching = true
        defer { dispatching = false }
        do {
            let reply = try await call("mentionbar_mcp", ["--dispatch-once"], as: Reply.self)
            routingMessage = reply.error ?? reply.message ?? ((reply.failed ?? 0) > 0 ? "A review needs attention. Check its GitHub alert in the inbox." : nil)
        } catch { routingMessage = error.localizedDescription }
        await refresh(force: true)
    }
}
