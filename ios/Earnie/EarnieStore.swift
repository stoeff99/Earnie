import Foundation
import Observation

/// Data and connection of the one configured Earnie server.
///
/// The last good answers are kept on disk, so the app shows them (with their age)
/// while Earnie is out of reach.
@MainActor @Observable
final class EarnieStore {
    private(set) var summary: Summary?
    private(set) var plan: Plan?
    private(set) var summaryError: APIError?
    private(set) var planError: APIError?
    private(set) var serverAddress: String
    private(set) var token: String
    /// Grows with every changed connection, so screens reload.
    private(set) var connectionID = 0

    private static let addressKey = "serverAddress"

    init() {
        serverAddress = UserDefaults.standard.string(forKey: Self.addressKey) ?? ""
        token = TokenKeychain.read() ?? ""
        summary = Self.cached(Summary.self, "summary")
        plan = Self.cached(Plan.self, "plan")
    }

    var isConfigured: Bool { !serverAddress.isEmpty && !token.isEmpty }

    var timeZone: TimeZone {
        TimeZone(identifier: summary?.timezone ?? plan?.timezone ?? "") ?? .current
    }

    /// Saves the connection; false when the token could not be stored.
    func saveConnection(address: URL, token newToken: String) -> Bool {
        guard TokenKeychain.write(newToken) else { return false }
        let newAddress = address.absoluteString
        if newAddress != serverAddress {
            summary = nil
            plan = nil
            Self.clearCache()
        }
        UserDefaults.standard.set(newAddress, forKey: Self.addressKey)
        serverAddress = newAddress
        token = newToken
        summaryError = nil
        planError = nil
        connectionID += 1
        return true
    }

    func refresh() async {
        let connection = connectionID
        async let newSummary = load(Summary.self, "summary")
        async let newPlan = load(Plan.self, "plan")
        let (summaryResult, planResult) = await (newSummary, newPlan)
        // The server changed meanwhile: these answers belong to the old one.
        guard connection == connectionID else { return }
        switch summaryResult {
        case .success(let (value, data)):
            summary = value
            summaryError = nil
            Self.store(data, "summary")
        case .failure(let error): summaryError = error
        case nil: break
        }
        switch planResult {
        case .success(let (value, data)):
            plan = value
            planError = nil
            Self.store(data, "plan")
        case .failure(let error): planError = error
        case nil: break
        }
    }

    func history(date: String) async throws -> HistoryDay {
        let data = try await client().data("history", query: [URLQueryItem(name: "date", value: date)])
        return try APIClient.decode(HistoryDay.self, from: data)
    }

    /// Nil when the request was cancelled.
    private func load<T: Decodable & Sendable>(
        _ type: T.Type, _ endpoint: String
    ) async -> Result<(T, Data), APIError>? {
        do {
            let data = try await client().data(endpoint)
            return .success((try APIClient.decode(type, from: data), data))
        } catch let error as APIError {
            return .failure(error)
        } catch is CancellationError {
            return nil
        } catch {
            return .failure(.unreachable(error.localizedDescription))
        }
    }

    private func client() throws -> APIClient {
        guard isConfigured else { throw APIError.notConfigured }
        guard let url = URL(string: serverAddress) else { throw APIError.badAddress }
        return APIClient(baseURL: url, token: token)
    }

    // MARK: Cache

    private static func cacheFile(_ name: String) -> URL {
        URL.cachesDirectory.appending(path: "earnie-\(name).json")
    }

    private static func cached<T: Decodable>(_ type: T.Type, _ name: String) -> T? {
        guard let data = try? Data(contentsOf: cacheFile(name)) else { return nil }
        return try? JSONDecoder.earnie.decode(type, from: data)
    }

    private static func store(_ data: Data, _ name: String) {
        try? data.write(to: cacheFile(name), options: .atomic)
    }

    private static func clearCache() {
        for name in ["summary", "plan"] { try? FileManager.default.removeItem(at: cacheFile(name)) }
    }
}
