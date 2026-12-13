import SwiftUI

/// Why the data on screen may be old or missing.
struct StatusSection: View {
    let error: APIError?
    let hasData: Bool

    var body: some View {
        if let error {
            Section {
                Label {
                    VStack(alignment: .leading, spacing: 2) {
                        Text(error.localizedDescription)
                        if hasData {
                            Text("Showing the last data received.")
                                .font(.footnote).foregroundStyle(.secondary)
                        }
                    }
                } icon: {
                    Image(systemName: "exclamationmark.triangle.fill").foregroundStyle(.orange)
                }
            }
        }
    }
}

struct WarningLabel: View {
    let text: String

    init(_ text: String) { self.text = text }

    var body: some View {
        Label {
            Text(text)
        } icon: {
            Image(systemName: "exclamationmark.triangle.fill").foregroundStyle(.orange)
        }
    }
}

struct NowView: View {
    @Environment(EarnieStore.self) private var store

    /// Runs come every 15 minutes; three missing ones are no delay any more.
    private static let staleAfter: TimeInterval = 45 * 60

    var body: some View {
        NavigationStack {
            List {
                StatusSection(error: store.summaryError, hasData: store.summary != nil)
                if let summary = store.summary {
                    content(summary)
                } else if store.summaryError == nil {
                    ProgressView().frame(maxWidth: .infinity)
                }
            }
            .navigationTitle("Now")
            .refreshable { await store.refresh() }
        }
    }

    @ViewBuilder private func content(_ summary: Summary) -> some View {
        // Judged only while connected; cached data says nothing about the service now.
        if store.summaryError == nil, !summary.daemon.heartbeatFresh {
            Section {
                WarningLabel("The optimizer has not reported in for more than 3 minutes.")
            }
        } else if store.summaryError == nil, let run = summary.lastRun,
            run.completedAt.timeIntervalSinceNow < -Self.staleAfter {
            Section {
                WarningLabel("The last optimizer run is too long ago. These values are out of date.")
            }
        }
        if let run = summary.lastRun {
            Section {
                BatteryRow(battery: run.battery)
            } footer: {
                TimelineView(.everyMinute) { _ in
                    Text("Measured \(run.completedAt, format: .relative(presentation: .named)), at the last optimizer run.")
                }
            }
            if let power = run.power {
                Section("Power") {
                    PowerRow("Solar", icon: "sun.max.fill", color: Palette.pv, kw: power.pvKw)
                    PowerRow("House", icon: "house.fill", color: Palette.load, kw: power.houseKw)
                    PowerRow(
                        direction(power.gridKw, positive: "Grid import", negative: "Grid feed-in", zero: "Grid"),
                        icon: "bolt.fill", color: Palette.grid, kw: power.gridKw.map(abs))
                    PowerRow(
                        direction(power.batteryKw, positive: "Battery charging",
                            negative: "Battery discharging", zero: "Battery"),
                        icon: "battery.100percent", color: Palette.battery, kw: power.batteryKw.map(abs))
                }
                let active = power.consumers.filter { ($0.kw ?? 0) >= 0.05 }
                if !active.isEmpty {
                    Section("Running devices") {
                        ForEach(active) { consumer in
                            LabeledContent(consumer.name, value: Format.kw(consumer.kw)).monospacedDigit()
                        }
                    }
                }
            } else {
                Section("Power") {
                    Text("No valid measurements at the last run.").foregroundStyle(.secondary)
                }
            }
            Section("Price") {
                LabeledContent("Import", value: Format.price(run.price.importCtKwh, currency: summary.currency))
                LabeledContent("Feed-in", value: Format.price(run.price.feedInCtKwh, currency: summary.currency))
            }
        } else {
            Section { Text("The optimizer has not finished a run yet.") }
        }
        SavingsSection(savings: summary.savings, currency: summary.currency, timeZone: store.timeZone)
        Section {
        } footer: {
            VStack(alignment: .leading) {
                if summary.lastRun?.silentMode == true {
                    Text("Silent mode is on: Earnie calculates but does not control devices.")
                }
                Text("Earnie \(summary.earnieVersion)")
            }
        }
    }

    private func direction(_ kw: Double?, positive: String, negative: String, zero: String) -> String {
        guard let kw, abs(kw) >= 0.05 else { return zero }
        return kw > 0 ? positive : negative
    }
}

private struct BatteryRow: View {
    let battery: Summary.Battery

    private var mode: String {
        switch battery.modeKey {
        case "auto": "Automatic"
        case "force_charge": "Charging at \(Format.kw(battery.targetPowerKw))"
        case "hold": "Holding charge"
        case "force_discharge": "Discharging at \(Format.kw(battery.targetPowerKw))"
        default: battery.modeKey
        }
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            Text("Battery").font(.subheadline).foregroundStyle(.secondary)
            Text(Format.percent(battery.socPercent))
                .font(.system(.largeTitle, design: .rounded, weight: .semibold))
            if let soc = battery.socPercent {
                ProgressView(value: min(max(soc, 0), 100), total: 100)
                    .tint(Palette.battery).accessibilityHidden(true)
            }
            Text(mode)
        }
        .padding(.vertical, 4)
        .accessibilityElement(children: .combine)
    }
}

private struct PowerRow: View {
    let title: String
    let icon: String
    let color: Color
    let kw: Double?

    init(_ title: String, icon: String, color: Color, kw: Double?) {
        self.title = title
        self.icon = icon
        self.color = color
        self.kw = kw
    }

    var body: some View {
        LabeledContent {
            Text(Format.kw(kw)).monospacedDigit()
        } label: {
            Label { Text(title) } icon: { Image(systemName: icon).foregroundStyle(color) }
        }
    }
}

private struct SavingsSection: View {
    let savings: Summary.Savings
    let currency: String
    let timeZone: TimeZone

    var body: some View {
        Section("Savings") {
            switch savings.status {
            case "ok":
                LabeledContent(
                    (savings.total ?? 0) < 0 ? "Extra cost with Earnie" : "Saved with Earnie",
                    value: Format.amount(savings.total.map(abs), currency: currency))
                if let since = savings.since {
                    LabeledContent("Since", value: "\(since.day(in: timeZone)) (\(savings.days) days)")
                }
            case "unreadable":
                Text("Earnie can't read its savings records.").foregroundStyle(.secondary)
            default:
                Text("No completed day yet.").foregroundStyle(.secondary)
            }
        }
    }
}

struct PlanView: View {
    @Environment(EarnieStore.self) private var store

    var body: some View {
        NavigationStack {
            List {
                StatusSection(error: store.planError, hasData: store.plan != nil)
                if let plan = store.plan {
                    let zone = TimeZone(identifier: plan.timezone) ?? .current
                    Section {
                        LabeledContent("Expected cost", value: Format.amount(plan.forecast.cost, currency: plan.currency))
                        LabeledContent("Expected savings", value: Format.amount(plan.forecast.savings, currency: plan.currency))
                    } footer: {
                        Text("Calculated \(plan.completedAt.weekdayTime(in: zone)). Drag across a chart to see values.")
                    }
                    SlotChartSections(
                        slots: plan.slots, slotMinutes: plan.slotMinutes, currency: plan.currency,
                        timeZone: zone,
                        pv: SlotSeries(name: "Solar", color: Palette.pv) { $0.pvForecastKw },
                        showsNow: true)
                } else if store.planError == nil {
                    ProgressView().frame(maxWidth: .infinity)
                }
            }
            .navigationTitle("Plan")
            .refreshable { await store.refresh() }
        }
    }
}

struct HistoryView: View {
    @Environment(EarnieStore.self) private var store
    @State private var date = Date.now
    @State private var day: HistoryDay?
    @State private var error: APIError?

    private struct Request: Equatable {
        let date: String
        let connection: Int
    }

    private var calendar: Calendar {
        var calendar = Calendar(identifier: .gregorian)
        calendar.timeZone = store.timeZone
        return calendar
    }

    private var dateString: String {
        let parts = calendar.dateComponents([.year, .month, .day], from: date)
        return String(format: "%04d-%02d-%02d", parts.year!, parts.month!, parts.day!)
    }

    var body: some View {
        NavigationStack {
            List {
                Section {
                    DatePicker("Day", selection: $date, in: ...Date.now, displayedComponents: .date)
                        .environment(\.timeZone, store.timeZone)
                } footer: {
                    Text("Drag across a chart to see values.")
                }
                StatusSection(error: error, hasData: false)
                // Never show one day's values under another day's date.
                if let day, day.date == dateString {
                    content(day)
                } else if error == nil {
                    ProgressView().frame(maxWidth: .infinity)
                }
            }
            .navigationTitle("History")
            .refreshable { await load() }
            .task(id: Request(date: dateString, connection: store.connectionID)) {
                day = nil
                error = nil
                await load()
            }
        }
    }

    @ViewBuilder private func content(_ day: HistoryDay) -> some View {
        if day.missingSlots == day.slots.count {
            ContentUnavailableView("No records", systemImage: "chart.xyaxis.line",
                description: Text("Earnie has no records for this day."))
        } else {
            SlotChartSections(
                slots: day.slots, slotMinutes: day.slotMinutes, currency: day.currency,
                timeZone: TimeZone(identifier: day.timezone) ?? .current,
                pv: SlotSeries(name: "Solar", color: Palette.pv) { $0.pvKw })
            if day.missingSlots > 0 {
                Section {
                    Text("\(day.missingSlots) of \(day.slots.count) quarter hours have no record.")
                        .font(.footnote).foregroundStyle(.secondary)
                }
            }
        }
    }

    private func load() async {
        do {
            let loaded = try await store.history(date: dateString)
            try Task.checkCancellation()
            day = loaded
            error = nil
        } catch let failure as APIError {
            if !Task.isCancelled { error = failure }
        } catch {
            // Cancelled: a newer request is already running.
        }
    }
}

struct SettingsView: View {
    @Environment(EarnieStore.self) private var store
    @State private var address = ""
    @State private var token = ""
    @State private var message: String?
    @State private var connected = false
    @State private var testing = false
    @FocusState private var isEditing: Bool

    var body: some View {
        NavigationStack {
            Form {
                Section {
                    TextField("192.168.1.20:8541", text: $address)
                        .textContentType(.URL).autocorrectionDisabled()
                        #if os(iOS)
                        .keyboardType(.URL).textInputAutocapitalization(.never)
                        #endif
                        .accessibilityLabel("Server address")
                        .focused($isEditing)
                    SecureField("API token", text: $token)
                        .focused($isEditing)
                } header: {
                    Text("Earnie server")
                } footer: {
                    Text("The token is EARNIE_API_TOKEN from Earnie's .env file. With an http address the connection is not encrypted, so use it only at home or through your VPN.")
                }
                Section {
                    Button("Save and test") { Task { await save() } }
                        .disabled(testing || address.isEmpty || token.isEmpty)
                    if testing { ProgressView() }
                    if let message {
                        if connected {
                            Label(message, systemImage: "checkmark.circle.fill")
                        } else {
                            WarningLabel(message)
                        }
                    }
                }
            }
            .navigationTitle("Settings")
            .onAppear {
                address = store.serverAddress
                token = store.token
            }
            .onChange(of: isEditing) {
                if isEditing { message = nil }
            }
        }
    }

    private func save() async {
        isEditing = false
        connected = false
        guard let url = APIClient.normalizedURL(address) else {
            message = APIError.badAddress.localizedDescription
            return
        }
        guard store.saveConnection(address: url, token: token.trimmingCharacters(in: .whitespacesAndNewlines)) else {
            message = "The token could not be saved in the Keychain."
            return
        }
        address = store.serverAddress
        message = nil
        testing = true
        await store.refresh()
        testing = false
        if let error = store.summaryError {
            message = error.localizedDescription
        } else if let version = store.summary?.earnieVersion {
            connected = true
            message = "Connected to Earnie \(version)."
        }
    }
}
