import Charts
import SwiftUI

struct SlotSeries: Identifiable {
    let name: String
    let color: Color
    let value: (Slot) -> Double?
    var id: String { name }
}

/// Step lines over quarter hours with a legend that shows the values of the
/// selected slot (drag over the chart) or of the current one.
struct SlotChart: View {
    let title: String
    let slots: [Slot]
    let slotMinutes: Int
    let series: [SlotSeries]
    let format: (Double?) -> String
    let timeZone: TimeZone
    var yDomain: ClosedRange<Double>?
    /// Marks the current time and shows its values.
    var showsNow = false
    @Binding var selection: Date?

    private struct Point: Identifiable {
        let id: String
        let time: Date
        let value: Double
        let series: String
        let run: String
    }

    private var slotLength: TimeInterval { Double(slotMinutes) * 60 }

    /// Lines break where a value is missing. Each run ends at the end of its last slot.
    private var points: [Point] {
        var result: [Point] = []
        for line in series {
            var run = 0
            var open: (end: Date, value: Double)?
            func close() {
                guard let last = open else { return }
                let key = "\(line.name)-\(run)"
                result.append(
                    Point(id: key + "-end", time: last.end, value: last.value, series: line.name, run: key))
                open = nil
                run += 1
            }
            for slot in slots {
                guard let value = line.value(slot) else {
                    close()
                    continue
                }
                if let last = open, last.end < slot.start { close() }
                let key = "\(line.name)-\(run)"
                result.append(
                    Point(
                        id: "\(key)-\(slot.start.timeIntervalSince1970)", time: slot.start,
                        value: value, series: line.name, run: key))
                open = (slot.start.addingTimeInterval(slotLength), value)
            }
            close()
        }
        return result
    }

    private func slot(at time: Date?) -> Slot? {
        guard let time else { return nil }
        return slots.last { $0.start <= time && time < $0.start.addingTimeInterval(slotLength) }
    }

    var body: some View {
        if showsNow {
            TimelineView(.everyMinute) { context in content(now: context.date) }
        } else {
            content(now: nil)
        }
    }

    private func content(now: Date?) -> some View {
        let shownSlot = slot(at: selection) ?? slot(at: now)
        return VStack(alignment: .leading, spacing: 8) {
            HStack(alignment: .firstTextBaseline) {
                Text(title).font(.headline)
                Spacer()
                if let shownSlot {
                    Text(shownSlot.start.weekdayTime(in: timeZone))
                        .font(.subheadline).foregroundStyle(.secondary).monospacedDigit()
                }
            }
            legend(shownSlot)
            chart(now: now).frame(height: 170)
        }
        .padding(.vertical, 4)
    }

    private func legend(_ shownSlot: Slot?) -> some View {
        HStack(alignment: .top, spacing: 16) {
            ForEach(series) { line in
                VStack(alignment: .leading, spacing: 1) {
                    HStack(spacing: 5) {
                        RoundedRectangle(cornerRadius: 1.5).fill(line.color).frame(width: 12, height: 3)
                        Text(line.name).font(.caption).foregroundStyle(.secondary)
                    }
                    if let shownSlot {
                        Text(format(line.value(shownSlot)))
                            .font(.subheadline.weight(.medium)).monospacedDigit()
                    }
                }
                .accessibilityElement(children: .combine)
            }
        }
    }

    @ViewBuilder private func chart(now: Date?) -> some View {
        if let yDomain {
            baseChart(now: now).chartYScale(domain: yDomain)
        } else {
            baseChart(now: now)
        }
    }

    private func baseChart(now: Date?) -> some View {
        Chart {
            ForEach(points) { point in
                LineMark(
                    x: .value("Time", point.time), y: .value("Value", point.value),
                    series: .value("Run", point.run)
                )
                .foregroundStyle(by: .value("Series", point.series))
                .interpolationMethod(.stepEnd)
                .lineStyle(StrokeStyle(lineWidth: 2))
            }
            if let now, slot(at: now) != nil, selection == nil {
                RuleMark(x: .value("Now", now))
                    .foregroundStyle(Color.secondary)
                    .lineStyle(StrokeStyle(lineWidth: 1, dash: [3, 3]))
            }
            if let selected = slot(at: selection) {
                RuleMark(x: .value("Selected", selected.start))
                    .foregroundStyle(Color.primary.opacity(0.5))
                    .lineStyle(StrokeStyle(lineWidth: 1))
            }
        }
        .chartForegroundStyleScale(domain: series.map(\.name), range: series.map(\.color))
        .chartLegend(.hidden)
        .chartXSelection(value: $selection)
        .chartXScale(domain: timeDomain)
        .chartXAxis {
            AxisMarks(values: .automatic(desiredCount: 5)) { mark in
                AxisGridLine()
                AxisValueLabel {
                    if let date = mark.as(Date.self) {
                        Text(date.time(in: timeZone))
                    }
                }
            }
        }
        .environment(\.timeZone, timeZone)
    }

    private var timeDomain: ClosedRange<Date> {
        let start = slots.first?.start ?? .now
        let end = slots.last?.start.addingTimeInterval(slotLength) ?? start.addingTimeInterval(slotLength)
        return start...end
    }
}

/// Price, power and battery level with one shared selection.
struct SlotChartSections: View {
    let slots: [Slot]
    let slotMinutes: Int
    let currency: String
    let timeZone: TimeZone
    let pv: SlotSeries
    var showsNow = false
    @State private var selection: Date?

    var body: some View {
        Section {
            SlotChart(
                title: "Price", slots: slots, slotMinutes: slotMinutes,
                series: [
                    SlotSeries(name: "Import", color: Palette.grid) { $0.importCtKwh },
                    SlotSeries(name: "Feed-in", color: Palette.feedIn) { $0.feedInCtKwh },
                ],
                format: { Format.price($0, currency: currency) },
                timeZone: timeZone, showsNow: showsNow, selection: $selection)
        } footer: {
            if let first = slots.first(where: { $0.priceExtrapolated == true }) {
                Text("Prices from \(first.start.weekdayTime(in: timeZone)) are estimates.")
            }
        }
        Section {
            SlotChart(
                title: "Power", slots: slots, slotMinutes: slotMinutes,
                series: [
                    pv,
                    SlotSeries(name: "House", color: Palette.load) { $0.loadKw },
                    SlotSeries(name: "Grid", color: Palette.grid) { $0.gridKw },
                ],
                format: Format.kw, timeZone: timeZone, showsNow: showsNow, selection: $selection)
        } footer: {
            Text("Grid below zero is feed-in.")
        }
        Section {
            SlotChart(
                title: "Battery", slots: slots, slotMinutes: slotMinutes,
                series: [SlotSeries(name: "Charge", color: Palette.battery) { $0.socPercent }],
                format: Format.percent, timeZone: timeZone, yDomain: 0...100, showsNow: showsNow,
                selection: $selection)
        }
    }
}
