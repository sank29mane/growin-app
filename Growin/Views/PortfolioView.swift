import SwiftUI
import Charts

struct PortfolioView: View {
    @Bindable var viewModel: PortfolioViewModel
    
    var body: some View {
        ZStack {
            MeshBackground()
            
            VStack(spacing: 0) {
                // Main Content Area
                ScrollView(showsIndicators: false) {
                    VStack(spacing: 32) {
                        headerView

                        if let snapshot = viewModel.snapshot {
                            analyticsSection(snapshot: snapshot)
                            holdingsSection(snapshot: snapshot)
                        } else if !viewModel.isLoading {
                            offlineView
                        }
                    }
                    .padding(.bottom, 40)
                }
            }
        }
        .sheet(item: $viewModel.selectedPosition) { position in
            if let ticker = position.ticker {
                NavigationStack {
                    StockChartView(viewModel: StockChartViewModel(symbol: ticker))
                        .toolbar {
                            ToolbarItem(placement: .cancellationAction) {
                                Button("Close") {
                                    viewModel.selectedPosition = nil
                                }
                                .accessibilityLabel("Close chart")
                                .accessibilityHint("Dismisses the selected stock chart view")
                                .accessibilityAddTraits(.isButton)
                            }
                        }
                }
                .frame(minWidth: 800, minHeight: 600)
            }
        }
        .onAppear {
            Task {
                await viewModel.onAppear()
            }
        }
        .onChange(of: viewModel.selectedTimeRange) { _, _ in
            Task { await viewModel.fetchHistory() }
        }
    }
}

struct PremiumPressButtonStyle: ButtonStyle {
    func makeBody(configuration: Configuration) -> some View {
        configuration.label
            .scaleEffect(configuration.isPressed ? 0.92 : 1.0)
            .animation(.spring(response: 0.3, dampingFraction: 0.6), value: configuration.isPressed)
    }
}

struct MetricGrid: View {
    let summary: PortfolioSummary?
    
    var body: some View {
        VStack(spacing: 16) {
            LazyVGrid(columns: [GridItem(.flexible()), GridItem(.flexible()), GridItem(.flexible())], spacing: 16) {
                MiniMetricCard(
                    title: "Total Capital",
                    value: "£\(totalCapital.formatted(.number.precision(.fractionLength(2))))",
                    icon: "banknote.fill",
                    color: .stitchNeonPurple
                )
                
                MiniMetricCard(
                    title: "Equity",
                    value: "£\(equity.formatted(.number.precision(.fractionLength(2))))",
                    icon: "chart.bar.fill",
                    color: .stitchNeonIndigo
                )
                
                MiniMetricCard(
                    title: "Net Profit",
                    value: "£\(netProfit.formatted(.number.precision(.fractionLength(2))))",
                    icon: "waveform.path.ecg",
                    color: netProfit >= 0 ? .pnlUp : .pnlDown
                )
                
                MiniMetricCard(
                    title: "ROI",
                    value: "\(roi.formatted(.number.precision(.fractionLength(2))))%",
                    icon: "percent",
                    color: .white
                )
                
                MiniMetricCard(
                    title: "Cash",
                    value: "£\(cash.formatted(.number.precision(.fractionLength(2))))",
                    icon: "pouch.fill",
                    color: .stitchNeonYellow
                )
            }
            
            accountsView
        }
    }
    
    private var totalCapital: Decimal {
        (summary?.currentValue ?? Decimal(0)) + (summary?.cashBalance?.free ?? Decimal(0))
    }
    
    private var equity: Decimal {
        summary?.currentValue ?? Decimal(0)
    }
    
    private var netProfit: Decimal {
        summary?.totalPnl ?? Decimal(0)
    }
    
    private var roi: Double {
        summary?.totalPnlPercent ?? 0.0
    }
    
    private var cash: Decimal {
        summary?.cashBalance?.free ?? Decimal(0)
    }
    
    @ViewBuilder
    private var accountsView: some View {
        if let accounts = summary?.accounts, accounts.count > 1 {
            HStack(spacing: 8) {
                ForEach(Array(accounts.keys).sorted(), id: \.self) { key in
                    if let acc = accounts[key] {
                        accountCapsule(name: key, value: acc.currentValue ?? Decimal(0))
                    }
                }
            }
        }
    }
    
    private func accountCapsule(name: String, value: Decimal) -> some View {
        HStack(spacing: 4) {
            Text(name.uppercased())
                .premiumTypography(.overline)
            Text("£\(value.formatted(.number.precision(.fractionLength(2))))")
                .premiumTypography(.body)
                .fontWeight(.bold)
        }
        .padding(.horizontal, 10)
        .padding(.vertical, 5)
        .background(Color.white.opacity(0.05))
        .clipShape(Capsule())
        .overlay(Capsule().stroke(Color.white.opacity(0.1), lineWidth: 0.5))
    }
}

struct MiniMetricCard: View {
    let title: String
    let value: String
    let icon: String
    let color: Color
    @State private var isHovered = false
    
    var body: some View {
        GlassCard(cornerRadius: 20) {
            VStack(alignment: .leading, spacing: 12) {
                HStack {
                    Image(systemName: icon)
                        .foregroundStyle(color)
                        .font(.system(size: 14))
                    Text(title)
                        .premiumTypography(.overline)
                }
                
                Text(value)
                    .premiumTypography(.title)
                    .foregroundStyle(.white)
            }
            .frame(maxWidth: .infinity, alignment: .leading)
        }
        .accessibilityElement(children: .combine)
        .accessibilityLabel("\(title): \(value)")
    }
}


struct AllocationDonutChart: View {
    let positions: [Position]
    
    var body: some View {
        Chart {
            ForEach(topFiveAllocation) { item in
                SectorMark(
                    angle: .value("Value", Double(truncating: item.value as NSNumber)),
                    innerRadius: .ratio(0.65),
                    angularInset: 2
                )
                .clipShape(.rect(cornerRadius: 4))
                .foregroundStyle(by: .value("Ticker", item.label))
            }
        }
        .chartLegend(position: .trailing)
    }
    
    private var topFiveAllocation: [GrowinAllocationData] {
        let items = positions.map { pos in
            let val = (pos.currentPrice ?? Decimal(0)) * (pos.quantity ?? Decimal(0))
            return GrowinAllocationData(label: pos.ticker ?? "???", value: val)
        }.sorted { $0.value > $1.value }
        
        var result = Array(items.prefix(5))
        if items.count > 5 {
            let othersValue = items.dropFirst(5).reduce(Decimal(0)) { $0 + $1.value }
            result.append(GrowinAllocationData(label: "Others", value: othersValue))
        }
        return result
    }
}

struct PositionDeepCard: View {
    let position: Position
    
    var body: some View {
        GlassCard(cornerRadius: 14) {
            HStack(spacing: 16) {
                VStack(spacing: 4) {
                    Circle()
                        .fill(Color.stitchNeonIndigo.opacity(0.1))
                        .frame(width: 36, height: 36)
                        .overlay(
                            Text(position.ticker?.prefix(1) ?? "?")
                                .premiumTypography(.body)
                                .fontWeight(.bold)
                                .foregroundStyle(Color.stitchNeonIndigo)
                        )
                    
                    if let acc = position.accountType {
                        Text(acc.uppercased())
                            .premiumTypography(.overline)
                            .padding(.horizontal, 4)
                            .padding(.vertical, 2)
                            .background(acc == "isa" ? Color.stitchNeonPurple.opacity(0.2) : Color.stitchNeonIndigo.opacity(0.2))
                            .foregroundStyle(acc == "isa" ? Color.stitchNeonPurple : Color.stitchNeonIndigo)
                            .clipShape(.rect(cornerRadius: 3))
                    }
                }
                
                VStack(alignment: .leading, spacing: 4) {
                    Text(position.name ?? position.ticker ?? "UNKNOWN")
                        .premiumTypography(.body)
                        .fontWeight(.bold)
                        .foregroundStyle(.white)
                    
                    if position.name != nil {
                        Text(position.ticker ?? "")
                            .premiumTypography(.caption)
                    }
                    
                    let qty = position.quantity ?? Decimal(0)
                    Text("\(qty.formatted(.number.precision(.fractionLength(2)))) shares")
                        .premiumTypography(.caption)
                }
                
                Spacer()
                
                VStack(alignment: .trailing, spacing: 4) {
                    let value = (position.currentPrice ?? Decimal(0)) * (position.quantity ?? Decimal(0))
                    Text("£\(value.formatted(.number.precision(.fractionLength(2))))")
                        .premiumTypography(.body)
                        .fontWeight(.black)
                        .foregroundStyle(.white)
                    
                    let pnl = position.ppl ?? Decimal(0)
                    Text("\(pnl >= 0 ? "+" : "−")£\(abs(pnl).formatted(.number.precision(.fractionLength(2))))")
                        .premiumTypography(.caption)
                        .fontWeight(.bold)
                        .foregroundStyle(pnl >= 0 ? Color.pnlUp : Color.pnlDown)
                }
            }
        }
        .accessibilityElement(children: .combine)
        .accessibilityLabel(accessibilityString)
    }

    private var accessibilityString: String {
        let name = position.name ?? position.ticker ?? "Unknown Position"
        let shareCount = position.quantity ?? Decimal(0)
        let totalValue = (position.currentPrice ?? Decimal(0)) * shareCount
        let pnlVal = position.ppl ?? Decimal(0)

        return "\(name). \(shareCount.formatted(.number.precision(.fractionLength(2)))) shares. Value £\(totalValue.formatted(.number.precision(.fractionLength(2)))). \(pnlVal >= 0 ? "Profit" : "Loss") £\(abs(pnlVal).formatted(.number.precision(.fractionLength(2))))."
    }
}

// MARK: - Supporting Types

extension PortfolioView {
    private var timeRangePicker: some View {
        HStack(spacing: 8) {
            ForEach([TimeRange.day, .week, .month, .threeMonths, .year, .all], id: \.self) { range in
                Button(action: {
                    withAnimation(.spring(response: 0.3, dampingFraction: 0.7)) {
                        viewModel.selectedTimeRange = range
                    }
                }) {
                    Text(rangeTitle(for: range))
                        .font(.system(size: 9, weight: .bold))
                        .padding(.horizontal, 8)
                        .padding(.vertical, 4)
                        .background(viewModel.selectedTimeRange == range ? Color.growinAccent.opacity(0.2) : Color.white.opacity(0.05))
                        .foregroundStyle(viewModel.selectedTimeRange == range ? Color.growinAccent : .secondary)
                        .clipShape(Capsule())
                }
                .buttonStyle(.plain)
                .accessibilityLabel(accessibilityRangeTitle(for: range))
                .accessibilityHint("Shows performance history for this period")
                .accessibilityAddTraits(viewModel.selectedTimeRange == range ? [.isSelected, .isButton] : [.isButton])
            }
        }
    }
    
    private func rangeTitle(for range: TimeRange) -> String {
        switch range {
        case .day: return "1D"
        case .week: return "1W"
        case .month: return "1M"
        case .threeMonths: return "3M"
        case .year: return "1Y"
        case .all: return "ALL"
        }
    }

    private func accessibilityRangeTitle(for range: TimeRange) -> String {
        switch range {
        case .day: return "1 Day"
        case .week: return "1 Week"
        case .month: return "1 Month"
        case .threeMonths: return "3 Months"
        case .year: return "1 Year"
        case .all: return "All Time"
        }
    }
}



struct IntelligenceOfflineView: View {
    let errorMessage: String?
    let retryAction: () -> Void
    
    var body: some View {
        GlassCard(cornerRadius: 32) {
            VStack(spacing: 24) {
                Image(systemName: "bolt.horizontal.icloud.fill")
                    .font(.system(size: 44))
                    .foregroundStyle(
                        LinearGradient(colors: [.growinAccent, .growinPrimary], startPoint: .topLeading, endPoint: .bottomTrailing)
                    )
                    .shadow(color: Color.growinAccent.opacity(0.5), radius: 10)
                
                VStack(spacing: 8) {
                    Text("Connection Error")
                        .font(.title3)
                        .fontWeight(.semibold)
                    Text(errorMessage ?? "Unable to connect to the server.")
                        .font(.subheadline)
                        .foregroundStyle(.secondary)
                        .multilineTextAlignment(.center)
                }
                
                Button(action: retryAction) {
                    HStack {
                        Image(systemName: "arrow.triangle.2.circlepath")
                        Text("Retry")
                    }
                    .font(.body)
                    .fontWeight(.medium)
                    .padding(.horizontal, 24)
                    .padding(.vertical, 12)
                    .background(Color.growinPrimary)
                    .clipShape(Capsule())
                    .foregroundStyle(.white)
                }
                .buttonStyle(.plain)
                .accessibilityLabel("Retry Connection")
                .accessibilityHint("Attempts to reconnect to the server")
                .accessibilityAddTraits(.isButton)
            }
            .padding(40)
        }
        .padding(40)
    }
}

struct PerformanceLineChart: View {
    let history: [PortfolioHistoryPoint]
    let timeRange: TimeRange
    
    var body: some View {
        if history.isEmpty {
            ContentUnavailableView("No Data", systemImage: "chart.line.uptrend.xyaxis")
                .scaleEffect(0.5)
        } else {
            let values = history.map { Double(truncating: $0.totalValue as NSNumber) }
            let rawMin = values.min() ?? 0
            let rawMax = values.max() ?? 0
            
            let range = rawMax - rawMin
            let padding = range > 0 ? range * 0.1 : max(rawMin * 0.1, 10)
            let minValue = rawMin - padding
            let maxValue = rawMax + padding
            
            let dates = history.map { $0.date }
            let minDate = dates.min() ?? Date()
            let maxDate = dates.max() ?? Date()
            
            Chart(history) { point in
                LineMark(
                    x: .value("Date", point.date),
                    y: .value("Value", Double(truncating: point.totalValue as NSNumber))
                )
                .foregroundStyle(Color.growinAccent)
                .lineStyle(StrokeStyle(lineWidth: 3))
                .interpolationMethod(.catmullRom)
                
                AreaMark(
                    x: .value("Date", point.date),
                    y: .value("Value", Double(truncating: point.totalValue as NSNumber))
                )
                .foregroundStyle(
                    LinearGradient(
                        colors: [Color.growinAccent.opacity(0.3), Color.growinAccent.opacity(0.0)],
                        startPoint: .top,
                        endPoint: .bottom
                    )
                )
                .interpolationMethod(.catmullRom)
            }
            .chartYAxis {
                AxisMarks(position: .leading) { value in
                    AxisGridLine(stroke: StrokeStyle(dash: [2, 4])).foregroundStyle(.white.opacity(0.1))
                    AxisValueLabel() {
                        if let doubleValue = value.as(Double.self) {
                            Text(doubleValue, format: .currency(code: "GBP").locale(Locale(identifier: "en_IN")).precision(.fractionLength(0)))
                                .font(.system(size: 8, weight: .bold))
                                .foregroundStyle(.secondary)
                        }
                    }
                }
            }
            .chartXAxis {
                AxisMarks(values: .automatic(desiredCount: 5)) { value in
                    AxisGridLine(stroke: StrokeStyle(dash: [2, 4])).foregroundStyle(.white.opacity(0.1))
                    AxisValueLabel() {
                        if let dateValue = value.as(Date.self) {
                            Text(dateValue, format: .dateTime.month().day())
                                .font(.system(size: 8, weight: .bold))
                                .foregroundStyle(.secondary)
                        }
                    }
                }
            }
            .chartYScale(domain: minValue...maxValue)
            .chartXScale(domain: minDate...maxDate)
        }
    }
}

extension PortfolioView {
    // MARK: - Subviews
    
    private var headerView: some View {
        HStack(alignment: .bottom) {
            headerTitleView
            
            Spacer()
            
            personaToggle
                .padding(.trailing, 8)

            accountTypeToggle
            
            refreshButton
        }
        .padding(.horizontal)
        .padding(.top, 24)
    }

    private var headerTitleView: some View {
        VStack(alignment: .leading, spacing: 4) {
            Text("Portfolio")
                .font(.caption)
                .fontWeight(.semibold)
                .foregroundStyle(.secondary)
            
            Text("Overview")
                .font(.title)
                .fontWeight(.bold)
                .foregroundStyle(.primary)
        }
    }

    private var personaToggle: some View {
        // SOTA 2026 Phase 29: Strategy Persona Toggle
        HStack(spacing: 0) {
            ForEach(["defensive", "aggressive"], id: \.self) { persona in
                Button(action: {
                    withAnimation(.spring(response: 0.3, dampingFraction: 0.7)) {
                        viewModel.strategyPersona = persona
                    }
                }) {
                    let isSelected = viewModel.strategyPersona == persona
                    let color = isSelected ? (persona == "defensive" ? Color.pnlUp : Color.stitchNeonIndigo) : Color.secondary
                    
                    Image(systemName: persona == "defensive" ? "shield.fill" : "bolt.fill")
                        .font(.system(size: 10))
                        .padding(.horizontal, 12)
                        .padding(.vertical, 8)
                        .background(isSelected ? Color.white.opacity(0.1) : Color.clear)
                        .foregroundStyle(color)
                }
                .buttonStyle(.plain)
                .accessibilityLabel(persona == "defensive" ? "Defensive Strategy" : "Aggressive Strategy")
                .accessibilityHint("Switches strategy persona to \(persona)")
                .accessibilityAddTraits(viewModel.strategyPersona == persona ? [.isSelected, .isButton] : [.isButton])
                .help(persona.capitalized)
            }
        }
        .background(Color.white.opacity(0.05))
        .clipShape(Capsule())
        .overlay(Capsule().stroke(Color.white.opacity(0.1), lineWidth: 0.5))
    }

    private var accountTypeToggle: some View {
        // Premium Account Toggle
        HStack(spacing: 0) {
            let defaults = UserDefaults.standard
            let currentType = defaults.string(forKey: "t212AccountType") ?? "invest"
            
            ForEach(["invest", "isa"], id: \.self) { type in
                Button(action: {
                    Task { await viewModel.switchAccount(newType: type) }
                }) {
                    let isSelected = currentType == type
                    
                    Text(type == "invest" ? "General" : "ISA")
                        .font(.caption)
                        .fontWeight(.semibold)
                        .padding(.horizontal, 16)
                        .padding(.vertical, 8)
                        .background(isSelected ? Color.white.opacity(0.1) : Color.clear)
                        .foregroundStyle(isSelected ? Color.primary : Color.secondary)
                }
                .buttonStyle(.plain)
                .accessibilityLabel(type == "invest" ? "General Account" : "ISA Account")
                .accessibilityHint("Switches portfolio view to \(type == "invest" ? "General" : "ISA") account")
                .accessibilityAddTraits(currentType == type ? [.isSelected, .isButton] : [.isButton])
            }
        }
        .background(Color.white.opacity(0.05))
        .clipShape(Capsule())
        .overlay(Capsule().stroke(Color.white.opacity(0.1), lineWidth: 0.5))
        .disabled(viewModel.isSwitchingAccount)
    }

    private var refreshButton: some View {
        Button(action: { Task { await viewModel.fetchPortfolio() } }) {
            Image(systemName: "arrow.clockwise")
                .font(.system(size: 12, weight: .bold))
                .rotationEffect(.degrees(viewModel.isLoading ? 360 : 0))
                .animation(viewModel.isLoading ? .linear(duration: 1.2).repeatForever(autoreverses: false) : .default, value: viewModel.isLoading)
                .frame(width: 32, height: 32)
                .background(Color.white.opacity(0.05))
                .clipShape(Circle())
        }
        .buttonStyle(PremiumPressButtonStyle())
        .opacity(viewModel.isLoading ? 0.5 : 1)
        .accessibilityLabel("Refresh Portfolio")
        .accessibilityAddTraits(.isButton)
        .sensoryFeedback(trigger: viewModel.isLoading) { old, new in new ? .impact(weight: .light) : .success }
        .disabled(viewModel.isLoading)
    }

    private func analyticsSection(snapshot: PortfolioSnapshot) -> some View {
        // Analytics Engine Block
        VStack(spacing: 24) {
            MetricGrid(summary: snapshot.summary)
            
            HStack(spacing: 20) {
                performanceCard
                
                allocationCard(positions: snapshot.positions)
            }
        }
        .padding(.horizontal)
    }

    private var performanceCard: some View {
        Group {
            if !viewModel.portfolioHistory.isEmpty {
                GlassCard(cornerRadius: 24) {
                    VStack(alignment: .leading, spacing: 16) {
                        HStack {
                            Label("Performance", systemImage: "waveform.path.ecg")
                                .font(.caption)
                                .fontWeight(.semibold)
                                .foregroundStyle(.secondary)
                            
                            Spacer()
                            
                            timeRangePicker
                        }
                        
                        PerformanceLineChart(history: viewModel.portfolioHistory, timeRange: viewModel.selectedTimeRange)
                            .frame(height: 200)
                    }
                }
            }
        }
    }

    private func allocationCard(positions: [Position]?) -> some View {
        Group {
            if let positions = positions, !positions.isEmpty {
                GlassCard(cornerRadius: 24) {
                    VStack(alignment: .leading, spacing: 16) {
                        Label("Allocation", systemImage: "chart.pie.fill")
                            .font(.caption)
                            .fontWeight(.semibold)
                            .foregroundStyle(.secondary)
                        
                        AllocationDonutChart(positions: positions)
                            .frame(height: 200)
                    }
                }
                .frame(width: 320)
            }
        }
    }

    private func holdingsSection(snapshot: PortfolioSnapshot) -> some View {
        // Strategic Holdings
        VStack(alignment: .leading, spacing: 20) {
            HStack {
                Text("Holdings")
                    .font(.caption)
                    .fontWeight(.semibold)
                    .foregroundStyle(.secondary)
                
                Spacer()
                
                Text("\(snapshot.positions?.count ?? 0) ACTIVE")
                    .font(.caption2)
                    .fontWeight(.bold)
                    .foregroundStyle(Color.growinPrimary)
            }
            .padding(.horizontal)
            
            LazyVStack(spacing: 12) {
                ForEach(snapshot.positions ?? []) { position in
                    Button(action: {
                        viewModel.selectedPosition = position
                    }) {
                        PositionDeepCard(position: position)
                            .glassEffect(.thin.interactive(), in: .rect(cornerRadius: 14))
                    }
                    .buttonStyle(.plain)
                    .accessibilityLabel("Position details for \(position.ticker ?? "")")
                    .accessibilityAddTraits(.isButton)
                    .accessibilityHint("Double tap to view detailed analysis")
                }
            }
            .padding(.horizontal)
        }
        .padding(.top, 8)
    }
    
    private var offlineView: some View {
        IntelligenceOfflineView(errorMessage: viewModel.errorMsg) {
            Task {
                await viewModel.fetchPortfolio()
                await viewModel.fetchHistory()
            }
        }
    }
}
