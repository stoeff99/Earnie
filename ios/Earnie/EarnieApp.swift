import SwiftUI

@main
struct EarnieApp: App {
    @State private var store = EarnieStore()

    var body: some Scene {
        WindowGroup {
            ContentView().environment(store)
        }
    }
}

struct ContentView: View {
    private enum Screen { case now, plan, history, settings }

    private struct Polling: Equatable {
        let active: Bool
        let connection: Int
    }

    @Environment(EarnieStore.self) private var store
    @Environment(\.scenePhase) private var scenePhase
    @State private var screen = Screen.now

    var body: some View {
        TabView(selection: $screen) {
            Tab("Now", systemImage: "bolt.fill", value: .now) { NowView() }
            Tab("Plan", systemImage: "calendar", value: .plan) { PlanView() }
            Tab("History", systemImage: "clock.arrow.circlepath", value: .history) { HistoryView() }
            Tab("Settings", systemImage: "gearshape", value: .settings) { SettingsView() }
        }
        .onAppear {
            if !store.isConfigured { screen = .settings }
        }
        .task(id: Polling(active: scenePhase == .active, connection: store.connectionID)) {
            guard scenePhase == .active, store.isConfigured else { return }
            while !Task.isCancelled {
                await store.refresh()
                try? await Task.sleep(for: .seconds(60))
            }
        }
    }
}
