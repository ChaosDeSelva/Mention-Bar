import Foundation
import Testing
@testable import MentionBar

struct GmailOAuthTests {
    private func clientFile() throws -> URL {
        let file = FileManager.default.temporaryDirectory.appendingPathComponent("mentionbar-oauth-test-\(UUID()).json")
        let json = #"{"installed":{"client_id":"123-test.apps.googleusercontent.com","client_secret":"test+&=","auth_uri":"https://wrong.invalid","token_uri":"https://wrong.invalid"}}"#
        try Data(json.utf8).write(to: file)
        return file
    }

    private func tokenResponse(_ json: String, status: Int = 200) -> (Data, URLResponse) {
        let url = URL(string: "https://oauth2.googleapis.com/token")!
        return (Data(json.utf8), HTTPURLResponse(url: url, statusCode: status, httpVersion: nil, headerFields: nil)!)
    }

    @Test func matchesRFC7636PKCEExample() {
        let verifier = "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"
        #expect(GmailOAuth.challenge(verifier) == "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM")
    }

    @Test func browserSignInRequiresMatchingStateAndExchangesCodeAtGoogle() async throws {
        let file = try clientFile()
        defer { try? FileManager.default.removeItem(at: file) }
        var sentChallenge = ""
        let result = try await GmailOAuth.authorize(clientFile: file, openBrowser: { url in
            #expect(url.host == "accounts.google.com")
            let query = URLComponents(url: url, resolvingAgainstBaseURL: false)!.queryItems!
            func value(_ name: String) -> String { query.first(where: { $0.name == name })?.value ?? "" }
            #expect(value("scope") == GmailOAuth.scope)
            #expect(value("access_type") == "offline")
            #expect(value("code_challenge_method") == "S256")
            sentChallenge = value("code_challenge")
            let state = value("state")
            var redirect = URLComponents(string: value("redirect_uri"))!
            #expect(redirect.host == "127.0.0.1")
            #expect(redirect.port != nil && !state.isEmpty)
            Task {
                let session = URLSession(configuration: .ephemeral)
                for (token, expected) in [("wrong", 400), (state, 200)] {
                    redirect.queryItems = [URLQueryItem(name: "state", value: token), URLQueryItem(name: "code", value: "code+&=")]
                    let (_, response) = try await session.data(from: redirect.url!)
                    #expect((response as? HTTPURLResponse)?.statusCode == expected)
                }
            }
            return true
        }, transport: { request in
            #expect(request.url?.absoluteString == "https://oauth2.googleapis.com/token")
            #expect(request.httpMethod == "POST")
            var encoded = URLComponents()
            encoded.percentEncodedQuery = String(decoding: request.httpBody!, as: UTF8.self)
            let fields = Dictionary(uniqueKeysWithValues: encoded.queryItems!.map { ($0.name, $0.value ?? "") })
            #expect(fields["code"] == "code+&=")
            #expect(fields["client_secret"] == "test+&=")
            #expect(GmailOAuth.challenge(fields["code_verifier"] ?? "") == sentChallenge)
            return tokenResponse(#"{"access_token":"access","refresh_token":"refresh","scope":"https://www.googleapis.com/auth/gmail.readonly"}"#)
        })
        #expect(result.refreshToken == "refresh")
    }

    @Test func revokedRefreshAndMissingScopeSurfaceActionableErrors() async throws {
        let grant = GmailGrant(clientID: "example", clientSecret: "secret", refreshToken: "ref+resh")
        for (response, status, message) in [
            (#"{"error":"invalid_grant"}"#, 400, "Reconnect Gmail"),
            (#"{"access_token":"test","scope":"openid"}"#, 200, "permission to read Gmail")
        ] {
            do {
                _ = try await GmailOAuth.accessToken(for: grant) { request in
                    #expect(String(decoding: request.httpBody!, as: UTF8.self).contains("refresh_token=ref%2Bresh"))
                    return tokenResponse(response, status: status)
                }
                Issue.record("The rejected Gmail grant was accepted.")
            } catch {
                #expect(error.localizedDescription.contains(message))
            }
        }
    }

    @Test func cancellingSignInClosesLocalListener() async throws {
        let file = try clientFile()
        defer { try? FileManager.default.removeItem(at: file) }
        let (stream, continuation) = AsyncStream<URL>.makeStream()
        let signIn = Task {
            try await GmailOAuth.authorize(clientFile: file, openBrowser: { url in
                continuation.yield(url)
                continuation.finish()
                return true
            }, transport: { _ in
                Issue.record("Cancellation should finish before token exchange.")
                throw CancellationError()
            })
        }
        for await _ in stream { break }
        signIn.cancel()
        do {
            _ = try await signIn.value
            Issue.record("Waiting for Google should respect cancellation.")
        } catch is CancellationError {}
    }
}
