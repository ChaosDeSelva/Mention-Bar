import AppKit
import SwiftUI

@MainActor
final class PRExplainerLibrary {
    private var worker: Process?
    private var rescan = false
    private var shuttingDown = false

    static func pullRequest(_ row: Mention) -> URL? {
        guard row.source == .github, let url = row.url,
              url.absoluteString.range(of: #"^https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/pull/[1-9][0-9]*$"#,
                                       options: [.regularExpression, .caseInsensitive]) != nil else { return nil }
        return url
    }

    func sync() {
        guard !shuttingDown, let url = Bundle.main.url(forResource: "mentionbar_artifact_queue", withExtension: "py") else { return }
        if worker != nil { rescan = true; return }
        let process = Process()
        process.executableURL = URL(fileURLWithPath: "/usr/bin/python3")
        process.arguments = ["-IB", url.path, "sync"]
        process.standardInput = FileHandle.nullDevice
        process.standardOutput = FileHandle.nullDevice
        process.standardError = FileHandle.nullDevice
        process.qualityOfService = .utility
        process.terminationHandler = { [weak self] _ in
            Task { @MainActor in
                guard let self else { return }
                self.worker = nil
                if self.rescan { self.rescan = false; self.sync() }
            }
        }
        worker = process
        do { try process.run() } catch { worker = nil }
    }

    func stop() {
        shuttingDown = true
        if worker?.isRunning == true { worker?.terminate() }
    }

    nonisolated static func read(_ url: URL, cached: Bool) async throws -> PRExplainer? {
        guard let helper = Bundle.main.url(forResource: "mentionbar_artifacts", withExtension: "py") else {
            throw ProviderFailure("MentionBar’s private explainer helper is missing.")
        }
        let result = try await GitHubMail.run("/usr/bin/python3", ["-IB", helper.path, cached ? "cached" : "get", url.absoluteString],
                                             timeout: cached ? 15 : 360)
        let bytes = Data(result.output.utf8)
        if let artifact = try? JSONDecoder().decode(PRExplainer.self, from: bytes),
           artifact.url.absoluteString.lowercased() == url.absoluteString.lowercased() { return artifact }
        if cached, result.status == 0, (try? JSONDecoder().decode([String:String].self, from: bytes))?.isEmpty == true { return nil }
        let reason = try? JSONDecoder().decode([String:String].self, from: bytes)
        throw ProviderFailure(reason?["error"] ?? "Could not load the private explainer. Try again when GitHub and Claude Code are available.")
    }
}

struct PRExplainerReader: View {
    let url: URL
    let revision: ReviewRevision?
    let close: () -> Void
    @State private var artifact: PRExplainer?
    @State private var error: String?
    @State private var attempt = 0

    var body: some View {
        Group {
            if let artifact {
                VStack(spacing: 0) {
                    if let error {
                        HStack {
                            Text(error).font(.callout)
                            Spacer()
                            Button("Retry") { attempt += 1 }
                        }.padding()
                    }
                    PRExplainerView(artifact: artifact, onClose: close)
                }
            } else {
                VStack(spacing: 12) {
                    if error == nil { ProgressView().controlSize(.regular) }
                    Label("Private explainer", systemImage: "lock").font(.headline)
                    Text(error ?? "Claude is preparing the explanation and diagram for this PR.")
                        .foregroundStyle(.secondary).multilineTextAlignment(.center)
                    HStack {
                        if error != nil { Button("Retry") { attempt += 1 } }
                        Button("Close", action: close).keyboardShortcut(.cancelAction)
                    }
                }
                .padding(32).frame(maxWidth: .infinity, maxHeight: .infinity)
            }
        }
        .task(id: attempt) { await load() }
    }

    @MainActor private func load() async {
        error = nil
        var saved: PRExplainer?
        do {
            saved = try await PRExplainerLibrary.read(url, cached: true)
            try Task.checkCancellation()
            if let saved {
                artifact = saved
                let current = revision == nil || (saved.head == revision?.head && saved.base == revision?.base)
                if current && saved.technical != nil { return }
            }
            let result = try await PRExplainerLibrary.read(url, cached: false)
            try Task.checkCancellation()
            artifact = result
        } catch {
            guard !Task.isCancelled else { return }
            artifact = saved
            if let saved {
                let message = saved.technical == nil ? "Showing the saved overview while the technical deep dive is unavailable." : "Showing the saved revision."
                self.error = message + " " + error.localizedDescription
            } else {
                self.error = error.localizedDescription
            }
        }
    }
}
