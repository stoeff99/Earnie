import Foundation

// Mirrors docs/dev/app-api.md. Optional = the API may send null ("not known").

struct Summary: Decodable, Sendable {
    struct Daemon: Decodable, Sendable {
        let heartbeatAt: Date?
        let heartbeatFresh: Bool
    }

    struct Battery: Decodable, Sendable {
        let socPercent: Double?
        let modeKey: String
        let targetPowerKw: Double?
        let targetSocPercent: Double?
        let planKw: Double?
    }

    struct Price: Decodable, Sendable {
        let importCtKwh: Double?
        let feedInCtKwh: Double?
    }

    struct Consumer: Decodable, Sendable, Identifiable {
        let id: String
        let name: String
        let kw: Double?
    }

    struct Power: Decodable, Sendable {
        let pvKw: Double?
        let houseKw: Double?
        let gridKw: Double?
        let batteryKw: Double?
        let consumers: [Consumer]
    }

    struct LastRun: Decodable, Sendable {
        let completedAt: Date
        let silentMode: Bool?
        let battery: Battery
        let price: Price
        let power: Power?
    }

    struct Savings: Decodable, Sendable {
        let status: String
        let since: Date?
        let days: Int
        let incompleteDays: Int
        let total: Double?
    }

    let earnieVersion: String
    let timezone: String
    let currency: String
    let daemon: Daemon
    let lastRun: LastRun?
    let savings: Savings
}

/// One quarter hour of the plan or the history.
struct Slot: Decodable, Sendable, Identifiable {
    let start: Date
    let importCtKwh: Double?
    let feedInCtKwh: Double?
    let priceExtrapolated: Bool?
    let pvForecastKw: Double?
    let pvKw: Double?
    let baseloadKw: Double?
    let gridKw: Double?
    let batteryKw: Double?
    let socPercent: Double?
    let consumersKw: [String: Double?]

    var id: Date { start }

    /// Base load plus all consumers; nil without a base load.
    var loadKw: Double? {
        guard let baseloadKw else { return nil }
        return consumersKw.values.reduce(baseloadKw) { $0 + ($1 ?? 0) }
    }
}

struct Plan: Decodable, Sendable {
    struct Forecast: Decodable, Sendable {
        let cost: Double?
        let baselineCost: Double?
        let savings: Double?
    }

    let completedAt: Date
    let timezone: String
    let currency: String
    let slotMinutes: Int
    let forecast: Forecast
    let slots: [Slot]
}

struct HistoryDay: Decodable, Sendable {
    let date: String
    let timezone: String
    let currency: String
    let slotMinutes: Int
    let missingSlots: Int
    let slots: [Slot]
}

extension JSONDecoder {
    static var earnie: JSONDecoder {
        let decoder = JSONDecoder()
        decoder.keyDecodingStrategy = .convertFromSnakeCase
        decoder.dateDecodingStrategy = .iso8601
        return decoder
    }
}
