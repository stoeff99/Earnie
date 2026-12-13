import Foundation

enum APIError: LocalizedError, Equatable {
    case notConfigured
    case badAddress
    case unauthorized
    case disabled
    case noPlan
    case noAPI
    case server(Int)
    case unreadable
    case unreachable(String)

    var errorDescription: String? {
        switch self {
        case .notConfigured: "Enter the address and token of your Earnie server in Settings."
        case .badAddress: "The server address is not valid. Example: http://192.168.1.20:8541"
        case .unauthorized: "Earnie rejected the token. Check it in Settings."
        case .disabled: "The API is off. Set EARNIE_API_TOKEN on the server and restart Earnie."
        case .noPlan: "Earnie has not calculated a plan yet."
        case .noAPI: "No app API at this address. If the address and port are right, update Earnie on the server: this version does not have the API yet."
        case .server(let status): "Earnie answered with error \(status)."
        case .unreadable: "The answer is not from a compatible Earnie API. Check the address, port and Earnie version."
        case .unreachable(let reason): "Can't reach Earnie. Are you at home or connected to the VPN? (\(reason))"
        }
    }
}

/// The token must not follow a redirect to another address.
private final class NoRedirects: NSObject, URLSessionTaskDelegate {
    func urlSession(
        _ session: URLSession, task: URLSessionTask,
        willPerformHTTPRedirection response: HTTPURLResponse, newRequest request: URLRequest
    ) async -> URLRequest? { nil }
}

struct APIClient: Sendable {
    let baseURL: URL
    let token: String

    private static let session: URLSession = {
        let config = URLSessionConfiguration.ephemeral
        config.timeoutIntervalForRequest = 15
        return URLSession(configuration: config, delegate: NoRedirects(), delegateQueue: nil)
    }()

    /// Accepts `192.168.1.20`, `earnie.local:8541` or a full URL; adds http and port 8541.
    static func normalizedURL(_ input: String) -> URL? {
        let text = input.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !text.isEmpty else { return nil }
        let hasScheme = text.contains("://")
        guard var parts = URLComponents(string: hasScheme ? text : "http://" + text),
            let scheme = parts.scheme?.lowercased(), ["http", "https"].contains(scheme),
            let host = parts.host, !host.isEmpty, parts.user == nil
        else { return nil }
        if parts.port == nil, scheme == "http" { parts.port = 8541 }
        parts.path = ""
        parts.query = nil
        parts.fragment = nil
        return parts.url
    }

    func data(_ endpoint: String, query: [URLQueryItem] = []) async throws -> Data {
        var url = baseURL.appending(path: "api/v1/" + endpoint)
        if !query.isEmpty { url.append(queryItems: query) }
        var request = URLRequest(url: url)
        request.setValue("Bearer " + token, forHTTPHeaderField: "Authorization")
        let data: Data
        let response: URLResponse
        do {
            (data, response) = try await Self.session.data(for: request)
        } catch let error as URLError where error.code == .cancelled {
            throw CancellationError()
        } catch let error as URLError {
            throw APIError.unreachable(error.localizedDescription)
        }
        guard let http = response as? HTTPURLResponse else { throw APIError.unreadable }
        if http.statusCode == 200 { return data }
        // Only Earnie's own error body says what is wrong; another server on that
        // address may answer 403 or 404 too.
        struct Failure: Decodable { let error: String }
        guard let code = try? JSONDecoder().decode(Failure.self, from: data).error else {
            throw http.statusCode == 404 ? APIError.noAPI : APIError.unreadable
        }
        switch code {
        case "unauthorized": throw APIError.unauthorized
        case "api_disabled": throw APIError.disabled
        case "no_plan": throw APIError.noPlan
        default: throw APIError.server(http.statusCode)
        }
    }

    static func decode<T: Decodable>(_ type: T.Type, from data: Data) throws -> T {
        do {
            return try JSONDecoder.earnie.decode(type, from: data)
        } catch {
            throw APIError.unreadable
        }
    }
}
