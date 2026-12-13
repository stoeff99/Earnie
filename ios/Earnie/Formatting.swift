import SwiftUI

/// Chart colours, checked for colour-blind separation in light and dark mode.
/// One colour per quantity on every screen.
enum Palette {
    static let grid = Color(light: 0x257DE0, dark: 0x338CED)
    static let feedIn = Color(light: 0xF47230, dark: 0xE76624)
    static let pv = Color(light: 0xF2A600, dark: 0xD28E05)
    static let load = Color(light: 0xEE7FAC, dark: 0xE24D8B)
    static let battery = Color(light: 0x008A17, dark: 0x0AAC23)
}

extension Color {
    init(light: UInt32, dark: UInt32) {
        #if canImport(UIKit)
        self.init(uiColor: UIColor { traits in
            let hex = traits.userInterfaceStyle == .dark ? dark : light
            return UIColor(
                red: CGFloat(hex >> 16 & 0xFF) / 255, green: CGFloat(hex >> 8 & 0xFF) / 255,
                blue: CGFloat(hex & 0xFF) / 255, alpha: 1)
        })
        #else
        self.init(
            red: Double(light >> 16 & 0xFF) / 255, green: Double(light >> 8 & 0xFF) / 255,
            blue: Double(light & 0xFF) / 255)
        #endif
    }
}

enum Format {
    static let unknown = "–"

    static func kw(_ value: Double?) -> String {
        guard let value else { return unknown }
        // Adding 0 turns a rounded "-0.0" into "0.0".
        let rounded = (value * 10).rounded() / 10 + 0
        return rounded.formatted(.number.precision(.fractionLength(1))) + " kW"
    }

    static func percent(_ value: Double?) -> String {
        guard let value else { return unknown }
        return value.formatted(.number.precision(.fractionLength(0))) + " %"
    }

    static func price(_ value: Double?, currency: String) -> String {
        guard let value else { return unknown }
        return value.formatted(.number.precision(.fractionLength(1))) + " " + priceUnit(currency)
    }

    static func priceUnit(_ currency: String) -> String {
        currency == "CHF" ? "Rp/kWh" : "ct/kWh"
    }

    static func amount(_ value: Double?, currency: String) -> String {
        guard let value else { return unknown }
        return value.formatted(.currency(code: currency))
    }
}

extension Date {
    func time(in zone: TimeZone) -> String {
        formatted(Date.FormatStyle(date: .omitted, time: .shortened, timeZone: zone))
    }

    func day(in zone: TimeZone) -> String {
        formatted(Date.FormatStyle(date: .abbreviated, time: .omitted, timeZone: zone))
    }

    func weekdayTime(in zone: TimeZone) -> String {
        formatted(Date.FormatStyle(timeZone: zone).weekday(.abbreviated).hour().minute())
    }
}
