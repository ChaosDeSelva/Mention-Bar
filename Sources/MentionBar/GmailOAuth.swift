import AppKit
import CryptoKit
import Darwin
import Foundation
import Security

struct GmailGrant: Codable {
    let clientID: String
    let clientSecret: String?
    let refreshToken: String
}

enum GmailOAuth {
    static let scope = "https://www.googleapis.com/auth/gmail.readonly"
    typealias Transport = (URLRequest) async throws -> (Data, URLResponse)

    private struct ClientFile: Decodable {
        struct Desktop: Decodable {
            let client_id: String
            let client_secret: String?
        }
        let installed: Desktop
    }

    private struct Tokens: Decodable {
        let access_token: String?
        let refresh_token: String?
        let scope: String?
        let error: String?
    }

    private final class NoRedirects: NSObject, URLSessionTaskDelegate {
        func urlSession(_ session: URLSession, task: URLSessionTask,
                        willPerformHTTPRedirection response: HTTPURLResponse,
                        newRequest request: URLRequest, completionHandler: @escaping (URLRequest?) -> Void) {
            completionHandler(nil)
        }
    }

    private static let session = URLSession(configuration: .ephemeral, delegate: NoRedirects(), delegateQueue: nil)

    static func authorize(clientFile: URL,
                          openBrowser: @MainActor (URL) -> Bool = { NSWorkspace.shared.open($0) },
                          transport: Transport = { try await session.data(for: $0) }) async throws -> GmailGrant {
        try Task.checkCancellation()
        let client = try readClient(clientFile)
        let verifier = try randomString()
        let state = try randomString()
        let listener = try Loopback()
        let redirect = "http://127.0.0.1:\(listener.port)/"
        var url = URLComponents(string: "https://accounts.google.com/o/oauth2/v2/auth")!
        url.queryItems = [
            URLQueryItem(name: "client_id", value: client.client_id),
            URLQueryItem(name: "redirect_uri", value: redirect),
            URLQueryItem(name: "response_type", value: "code"),
            URLQueryItem(name: "scope", value: scope),
            URLQueryItem(name: "code_challenge", value: challenge(verifier)),
            URLQueryItem(name: "code_challenge_method", value: "S256"),
            URLQueryItem(name: "state", value: state),
            URLQueryItem(name: "access_type", value: "offline"),
            URLQueryItem(name: "prompt", value: "select_account consent")
        ]
        guard let authURL = url.url, await openBrowser(authURL) else {
            throw ProviderFailure("Could not open Google sign-in in your default browser.")
        }
        let waiting = Task.detached(priority: .userInitiated) { try listener.code(state: state) }
        let code = try await withTaskCancellationHandler {
            try await waiting.value
        } onCancel: { waiting.cancel() }
        try Task.checkCancellation()
        var fields = ["code": code, "code_verifier": verifier, "client_id": client.client_id,
                      "grant_type": "authorization_code", "redirect_uri": redirect]
        fields["client_secret"] = client.client_secret
        let result = try await exchange(fields, transport: transport)
        guard let refresh = result.refresh_token, !refresh.isEmpty else {
            throw ProviderFailure("Google did not grant offline access. Reconnect Gmail and approve access.")
        }
        return GmailGrant(clientID: client.client_id, clientSecret: client.client_secret, refreshToken: refresh)
    }

    static func accessToken(for grant: GmailGrant,
                            transport: Transport = { try await session.data(for: $0) }) async throws -> String {
        var fields = ["grant_type": "refresh_token", "client_id": grant.clientID, "refresh_token": grant.refreshToken]
        fields["client_secret"] = grant.clientSecret
        let result = try await exchange(fields, transport: transport)
        guard let token = result.access_token, !token.isEmpty else {
            throw ProviderFailure("Google returned no Gmail access token. Reconnect Gmail.")
        }
        return token
    }

    private static func readClient(_ url: URL) throws -> ClientFile.Desktop {
        do {
            let values = try url.resourceValues(forKeys: [.isRegularFileKey, .fileSizeKey])
            guard url.isFileURL, values.isRegularFile == true, (values.fileSize ?? 65537) <= 65536 else {
                throw CocoaError(.fileReadCorruptFile)
            }
            let handle = try FileHandle(forReadingFrom: url)
            defer { try? handle.close() }
            let bytes = try handle.read(upToCount: 65537) ?? Data()
            let client = try JSONDecoder().decode(ClientFile.self, from: bytes).installed
            guard bytes.count <= 65536, client.client_id.utf8.count <= 512,
                  client.client_id.range(of: #"^[a-zA-Z0-9_-]+\.apps\.googleusercontent\.com\z"#,
                                         options: .regularExpression) != nil else {
                throw CocoaError(.fileReadCorruptFile)
            }
            return client
        } catch {
            throw ProviderFailure("Choose the OAuth client JSON downloaded for a Google Desktop app.")
        }
    }

    private static func exchange(_ fields: [String: String], transport: Transport) async throws -> Tokens {
        let unreserved = CharacterSet(charactersIn: "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-._~")
        var request = URLRequest(url: URL(string: "https://oauth2.googleapis.com/token")!)
        request.httpMethod = "POST"
        request.timeoutInterval = 30
        request.setValue("application/x-www-form-urlencoded", forHTTPHeaderField: "Content-Type")
        request.httpBody = Data(fields.sorted { $0.key < $1.key }.map { key, value in
            "\(key)=\(value.addingPercentEncoding(withAllowedCharacters: unreserved)!)"
        }.joined(separator: "&").utf8)
        let (data, response) = try await transport(request)
        guard let http = response as? HTTPURLResponse else { throw ProviderFailure("Google sign-in returned an invalid response.") }
        let tokens = try? JSONDecoder().decode(Tokens.self, from: data)
        if tokens?.error == "invalid_grant" {
            throw ProviderFailure("Google authorization expired or was revoked. Reconnect Gmail.")
        }
        if tokens?.error == "invalid_client" {
            throw ProviderFailure("Google rejected this Desktop OAuth client. Reconnect Gmail with a valid client JSON.")
        }
        guard (200..<300).contains(http.statusCode), let tokens, tokens.error == nil else {
            throw ProviderFailure("Google sign-in failed (HTTP \(http.statusCode)). Try again.")
        }
        if let scopes = tokens.scope, !scopes.split(separator: " ").contains(Substring(scope)) {
            throw ProviderFailure("Google did not grant permission to read Gmail. Reconnect Gmail and allow read access.")
        }
        return tokens
    }

    static func challenge(_ verifier: String) -> String { base64URL(Data(SHA256.hash(data: Data(verifier.utf8)))) }

    private static func randomString() throws -> String {
        var bytes = [UInt8](repeating: 0, count: 32)
        guard SecRandomCopyBytes(kSecRandomDefault, bytes.count, &bytes) == errSecSuccess else {
            throw ProviderFailure("Could not start a secure Google sign-in. Please try again.")
        }
        return base64URL(Data(bytes))
    }

    private static func base64URL(_ data: Data) -> String {
        data.base64EncodedString().replacingOccurrences(of: "+", with: "-")
            .replacingOccurrences(of: "/", with: "_").replacingOccurrences(of: "=", with: "")
    }
}

private final class Loopback {
    private let socketFD: Int32
    let port: UInt16

    init() throws {
        let fd = socket(AF_INET, SOCK_STREAM, 0)
        guard fd >= 0 else { throw ProviderFailure("Could not open a local port for Google sign-in.") }
        var address = sockaddr_in()
        address.sin_len = UInt8(MemoryLayout<sockaddr_in>.size)
        address.sin_family = sa_family_t(AF_INET)
        address.sin_addr = in_addr(s_addr: inet_addr("127.0.0.1"))
        var length = socklen_t(MemoryLayout<sockaddr_in>.size)
        let ready = withUnsafeMutablePointer(to: &address) { pointer in
            pointer.withMemoryRebound(to: sockaddr.self, capacity: 1) {
                Darwin.bind(fd, $0, length) == 0 && listen(fd, 8) == 0 && getsockname(fd, $0, &length) == 0
            }
        }
        guard ready else {
            close(fd)
            throw ProviderFailure("Could not listen for Google's sign-in response on this Mac.")
        }
        socketFD = fd
        port = UInt16(bigEndian: address.sin_port)
    }

    deinit { close(socketFD) }

    func code(state: String) throws -> String {
        let deadline = ProcessInfo.processInfo.systemUptime + 300
        while ProcessInfo.processInfo.systemUptime < deadline {
            try Task.checkCancellation()
            guard try readable(socketFD) else { continue }
            let client = accept(socketFD, nil, nil)
            guard client >= 0 else { continue }
            defer { close(client) }
            var noSIGPIPE: Int32 = 1
            setsockopt(client, SOL_SOCKET, SO_NOSIGPIPE, &noSIGPIPE, socklen_t(MemoryLayout<Int32>.size))
            guard let target = try requestTarget(client),
                  let callback = URLComponents(string: target), callback.scheme == nil,
                  callback.host == nil, callback.path == "/" else { continue }
            let items = callback.queryItems ?? []
            func value(_ key: String) -> String? {
                let matches = items.filter { $0.name == key }
                return matches.count == 1 ? matches.first?.value : nil
            }
            guard value("state") == state else {
                respond(client, status: "400 Bad Request", text: "This request does not belong to the current sign-in.")
                continue
            }
            if value("error") != nil {
                respond(client, status: "200 OK", text: "Google sign-in was not completed. You can return to MentionBar.")
                throw ProviderFailure("Google sign-in was canceled or denied. Reconnect Gmail when ready.")
            }
            guard let code = value("code"), !code.isEmpty else {
                respond(client, status: "400 Bad Request", text: "The sign-in response is incomplete.")
                continue
            }
            respond(client, status: "200 OK", text: "Google sign-in received. Return to MentionBar to see your connection.")
            return code
        }
        throw ProviderFailure("Google sign-in timed out. Connect Gmail again to continue.")
    }

    private func readable(_ fd: Int32) throws -> Bool {
        var descriptor = pollfd(fd: fd, events: Int16(POLLIN), revents: 0)
        let result = poll(&descriptor, 1, 200)
        if result < 0 && errno != EINTR { throw ProviderFailure("Could not receive Google's sign-in response.") }
        return result > 0
    }

    private func requestTarget(_ fd: Int32) throws -> String? {
        let deadline = ProcessInfo.processInfo.systemUptime + 2
        var buffer = [UInt8](repeating: 0, count: 1024)
        var request = Data()
        while request.count < 16384 && ProcessInfo.processInfo.systemUptime < deadline {
            try Task.checkCancellation()
            guard try readable(fd) else { continue }
            let count = recv(fd, &buffer, buffer.count, 0)
            guard count > 0 else { return nil }
            request.append(contentsOf: buffer.prefix(count))
            if let end = request.range(of: Data([13, 10])) {
                let line = String(decoding: request[..<end.lowerBound], as: UTF8.self).split(separator: " ")
                return line.count == 3 && line[0] == "GET" ? String(line[1]) : nil
            }
        }
        return nil
    }

    private func respond(_ fd: Int32, status: String, text: String) {
        let response = "HTTP/1.1 \(status)\r\nContent-Type: text/plain; charset=utf-8\r\nCache-Control: no-store\r\nReferrer-Policy: no-referrer\r\nContent-Length: \(text.utf8.count)\r\nConnection: close\r\n\r\n\(text)"
        _ = response.withCString { send(fd, $0, response.utf8.count, 0) }
    }
}
