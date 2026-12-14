import Darwin
import Foundation
import Testing
@testable import MentionBar

struct GmailIMAPTests {
    private func withHelper(_ script: String, perform: (URL) async throws -> Void) async throws {
        let folder = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(at: folder, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: folder) }
        let helper = folder.appendingPathComponent("fixture.py")
        try script.write(to: helper, atomically: true, encoding: .utf8)
        try await perform(helper)
    }

    private let waitingHelper = """
    import os, pathlib, sys, time
    sys.stdin.read()
    pathlib.Path(__file__).with_suffix('.pid').write_text(str(os.getpid()))
    time.sleep(20)
    """

    @Test func helperReceivesCredentialOnlyOnStdin() async throws {
        try await withHelper("""
        import json, os, sys
        request = json.load(sys.stdin)
        assert request == {"mode": "verify", "address": "user@example.com", "password": "fixture-only", "since": 0}
        assert len(sys.argv) == 1 and request["password"] not in os.environ.values()
        print('{"ok":true}')
        """) { helper in
            try await GmailIMAP.verify(address: "user@example.com", appPassword: "fixture-only",
                                       helper: helper, timeout: .seconds(5))
        }
    }

    @Test func deadlineTerminatesAndReapsTheHelper() async throws {
        try await withHelper(waitingHelper) { helper in
            let start = ContinuousClock.now
            do {
                try await GmailIMAP.verify(address: "user@example.com", appPassword: "fixture-only",
                                           helper: helper, timeout: .seconds(1))
                Issue.record("Expected a timed-out connection")
            } catch {
                #expect(error.localizedDescription.contains("too long"))
            }
            let pidFile = helper.deletingPathExtension().appendingPathExtension("pid")
            let pid = try #require(Int32(String(contentsOf: pidFile, encoding: .utf8)))
            #expect(kill(pid, 0) == -1 && errno == ESRCH)
            #expect(start.duration(to: .now) < .seconds(5))
        }
    }

    @Test func cancellingVerificationStopsItsHelper() async throws {
        try await withHelper(waitingHelper) { helper in
            let task = Task {
                try await GmailIMAP.verify(address: "user@example.com", appPassword: "fixture-only",
                                           helper: helper, timeout: .seconds(15))
            }
            defer { task.cancel() }
            let pidFile = helper.deletingPathExtension().appendingPathExtension("pid")
            let deadline = ContinuousClock.now.advanced(by: .seconds(5))
            while !FileManager.default.fileExists(atPath: pidFile.path), ContinuousClock.now < deadline {
                try await Task.sleep(for: .milliseconds(20))
            }
            let pid = try #require(Int32(String(contentsOf: pidFile, encoding: .utf8)))
            task.cancel()
            await #expect(throws: CancellationError.self) { try await task.value }
            #expect(kill(pid, 0) == -1 && errno == ESRCH)
        }
    }
}
