import Foundation

struct ServerAddress: Equatable {
    let origin: URL
    let dashboard: URL

    var rememberedAddress: String { origin.absoluteString }

    static func parse(_ input: String) throws -> Self {
        let text = input.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !text.isEmpty else { throw AddressError.missing }
        guard text.utf8.count <= 1_024,
              !text.unicodeScalars.contains(where: CharacterSet.whitespacesAndNewlines.contains) else {
            throw AddressError.format
        }

        let candidate = text.contains("://") ? text : "http://" + text
        guard let source = URLComponents(string: candidate),
              let scheme = source.scheme?.lowercased(), scheme == "http" || scheme == "https",
              let host = source.host, source.percentEncodedHost == host,
              source.user == nil, source.password == nil, source.percentEncodedQuery == nil,
              ["", "/", "/ipad", "/ipad/", "/control", "/control/"].contains(source.percentEncodedPath) else {
            throw AddressError.format
        }
        guard privateIPv4(host) else { throw AddressError.network }

        guard let schemeEnd = candidate.range(of: "://")?.upperBound else { throw AddressError.format }
        let authority = candidate[schemeEnd...].prefix { $0 != "/" && $0 != "?" && $0 != "#" }
        let hostAndPort = authority.split(separator: ":", omittingEmptySubsequences: false)
        guard let rawHost = hostAndPort.first, String(rawHost) == host, hostAndPort.count <= 2 else {
            throw AddressError.format
        }
        var port: Int?
        if hostAndPort.count == 2 {
            guard let number = decimal(hostAndPort[1]), (1...65_535).contains(number) else {
                throw AddressError.port
            }
            port = number
        } else if scheme == "http" {
            port = 8765
        }

        var target = URLComponents()
        target.scheme = scheme
        target.host = host
        target.port = port
        guard let origin = target.url else { throw AddressError.format }
        target.path = "/control"
        if let fragment = source.percentEncodedFragment {
            guard fragment.hasPrefix("pair=") else { throw AddressError.pairing }
            let token = fragment.dropFirst(5)
            guard (24...128).contains(token.utf8.count), token.utf8.allSatisfy(isTokenByte) else {
                throw AddressError.pairing
            }
            target.percentEncodedFragment = fragment
        }
        guard let dashboard = target.url else { throw AddressError.format }
        return Self(origin: origin, dashboard: dashboard)
    }

    func permits(_ url: URL) -> Bool {
        guard let candidate = URLComponents(url: url, resolvingAgainstBaseURL: false),
              candidate.user == nil, candidate.password == nil,
              candidate.percentEncodedPath == "/control", candidate.percentEncodedQuery == nil,
              candidate.scheme?.lowercased() == origin.scheme,
              candidate.host == origin.host else { return false }
        let standardPort = origin.scheme == "https" ? 443 : 80
        return (candidate.port ?? standardPort) == (origin.port ?? standardPort)
    }

    private static func decimal(_ text: Substring) -> Int? {
        guard !text.isEmpty, text.utf8.allSatisfy({ (48...57).contains($0) }) else { return nil }
        return Int(text)
    }

    private static func privateIPv4(_ host: String) -> Bool {
        let octets = host.split(separator: ".", omittingEmptySubsequences: false)
        guard octets.count == 4 else { return false }
        let numbers = octets.compactMap { octet -> Int? in
            guard let number = decimal(octet), (0...255).contains(number), String(number) == String(octet) else {
                return nil
            }
            return number
        }
        guard numbers.count == 4 else { return false }
        return numbers[0] == 10
            || (numbers[0] == 172 && (16...31).contains(numbers[1]))
            || (numbers[0] == 192 && numbers[1] == 168)
    }

    private static func isTokenByte(_ byte: UInt8) -> Bool {
        (65...90).contains(byte) || (97...122).contains(byte) || (48...57).contains(byte)
            || byte == 45 || byte == 95
    }

    enum AddressError: LocalizedError {
        case missing, format, network, port, pairing

        var errorDescription: String? {
            switch self {
            case .missing: return "请输入电脑的 ReFind 地址。"
            case .format: return "请粘贴电脑终端的完整配对链接，或输入电脑 IP 和端口。"
            case .network: return "请输入电脑在同一局域网的 IPv4 地址，例如 192.168.1.20。"
            case .port: return "请输入 1 到 65535 之间的端口号。"
            case .pairing: return "配对链接不完整，请重新复制电脑终端显示的完整地址。"
            }
        }
    }
}
