import SwiftUI
import Combine

@Observable @MainActor
class PortfolioSummaryObserver {
    static let shared = PortfolioSummaryObserver()
    
    var lastSummary: PortfolioSummary?
    var positions: [Position] = []
    var menuBarLabel: String = "Growin"
    var menuBarIcon: String = "chart.line.uptrend.xyaxis"
    
    private var pollTask: Task<Void, Never>?
    
    private init() {
        startPolling()
    }
    
    func startPolling() {
        pollTask?.cancel()
        pollTask = Task {
            while !Task.isCancelled {
                await fetchSummary()
                try? await Task.sleep(for: .seconds(60))
            }
        }
    }
    
    func stopPolling() {
        pollTask?.cancel()
        pollTask = nil
    }
    
    func fetchSummary() async {
        guard let url = URL(string: "\(AppConfig.shared.baseURL)/portfolio/live") else { return }
        
        do {
            let (data, _) = try await URLSession.shared.data(from: url)
            let decoded = try JSONDecoder().decode(PortfolioSnapshot.self, from: data)
            
            self.lastSummary = decoded.summary
            self.positions = decoded.positions ?? []
            // Menu bar chrome is owned by FrontWindowChrome, not portfolio P&L.
        } catch {
            print("❌ Summary observer fetch error: \(error)")
        }
    }
}
