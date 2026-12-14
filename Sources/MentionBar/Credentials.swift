import Foundation
import Security

enum Credentials {
    private static let service = "local.mentionbar.accounts"

    private static func query(_ service: String, _ account: String) -> [String: Any] {
        [kSecClass as String: kSecClassGenericPassword, kSecAttrService as String: service,
         kSecAttrAccount as String: account]
    }

    private static func check(_ status: OSStatus) throws {
        guard status == errSecSuccess else {
            let detail = SecCopyErrorMessageString(status, nil) as String? ?? String(status)
            throw ProviderFailure("Keychain: \(detail)")
        }
    }

    private static func read(service: String, account: String) throws -> String? {
        var lookup = query(service, account)
        lookup[kSecReturnData as String] = true
        var value: CFTypeRef?
        let status = SecItemCopyMatching(lookup as CFDictionary, &value)
        if status == errSecItemNotFound { return nil }
        try check(status)
        guard let data = value as? Data, let secret = String(data: data, encoding: .utf8), !secret.isEmpty else {
            throw ProviderFailure("The saved credential is empty. Replace it in Connections.")
        }
        return secret
    }

    static func token(for source: Source) throws -> String? {
        try read(service: service, account: source.rawValue)
    }

    static func exists(_ source: Source) -> Bool {
        SecItemCopyMatching(query(service, source.rawValue) as CFDictionary, nil) == errSecSuccess
    }

    static func save(_ token: String, for source: Source) throws {
        let secret = token.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !secret.isEmpty else { throw ProviderFailure("Enter a token first.") }
        var item = query(service, source.rawValue)
        let value = [kSecValueData as String: Data(secret.utf8)]
        let status = SecItemUpdate(item as CFDictionary, value as CFDictionary)
        if status == errSecItemNotFound {
            item.merge(value) { _, new in new }
            try check(SecItemAdd(item as CFDictionary, nil))
        } else {
            try check(status)
        }
    }

    static func remove(_ source: Source) throws {
        let status = SecItemDelete(query(service, source.rawValue) as CFDictionary)
        if status != errSecItemNotFound { try check(status) }
    }
}
