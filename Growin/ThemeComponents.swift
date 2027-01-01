import SwiftUI

// MARK: - Typography System

struct PremiumTypography: ViewModifier {
    enum Style {
        case heading, title, body, caption, overline
    }
    
    let style: Style
    
    func body(content: Content) -> some View {
        switch style {
        case .heading:
            content
                .font(.system(size: 34, weight: .bold, design: .default))
                .tracking(-0.5)
        case .title:
            content
                .font(.system(size: 20, weight: .semibold, design: .default))
                .tracking(-0.2)
        case .body:
            content
                .font(.system(size: 15, weight: .medium, design: .default))
                .tracking(0)
        case .caption:
            content
                .font(.system(size: 13, weight: .regular, design: .default))
                .foregroundStyle(Color.textSecondary)
        case .overline:
            content
                .font(.system(size: 11, weight: .black, design: .monospaced))
                .tracking(1.5)
                .textCase(.uppercase)
                .foregroundStyle(Color.textSecondary)
        }
    }
}

extension View {
    func premiumTypography(_ style: PremiumTypography.Style) -> some View {
        modifier(PremiumTypography(style: style))
    }
}

struct MeshBackground: View {
    @State private var animate = false
    
    var body: some View {
        ZStack {
            Color.growinDarkBg
            
            // Floating Mesh Blobs (Stitch Palette)
            Group {
                Circle()
                    .fill(Color.stitchNeonIndigo.opacity(0.3))
                    .frame(width: 600, height: 600)
                    .offset(x: animate ? -150 : 150, y: animate ? 150 : -150)
                    .blur(radius: 120)
                
                Circle()
                    .fill(Color.stitchNeonCyan.opacity(0.2))
                    .frame(width: 500, height: 500)
                    .offset(x: animate ? 250 : -250, y: animate ? -200 : 200)
                    .blur(radius: 140)
                
                Circle()
                    .fill(Color.stitchNeonPurple.opacity(0.15))
                    .frame(width: 400, height: 400)
                    .offset(x: animate ? -200 : 200, y: animate ? 250 : -250)
                    .blur(radius: 100)
            }
            .opacity(0.6)
            
            // Subtle Noise/Grain
            Rectangle()
                .fill(.ultraThinMaterial)
                .opacity(0.1)
        }
        .onAppear {
            withAnimation(.easeInOut(duration: 20).repeatForever(autoreverses: true)) {
                animate.toggle()
            }
        }
        .ignoresSafeArea()
    }
}

struct GlassCard<Content: View>: View {
    let content: Content
    
    init(cornerRadius: CGFloat = 0, @ViewBuilder content: () -> Content) {
        self.content = content()
    }
    
    var body: some View {
        ZStack {
            Rectangle()
                .fill(Color.growinSurface.opacity(0.4))
                .background(.ultraThinMaterial)
            
            content
                .padding()
        }
        .clipShape(Rectangle())
        .overlay(
            Rectangle()
                .stroke(Color.glassBorder, lineWidth: 0.5)
        )
    }
}

struct AppHeader: View {
    let title: String
    let subtitle: String
    var icon: String? = nil
    
    var body: some View {
        HStack(alignment: .bottom) {
            VStack(alignment: .leading, spacing: 4) {
                Text(title)
                    .premiumTypography(.heading)
                    .foregroundStyle(Color.textPrimary)
                Text(subtitle)
                    .premiumTypography(.body)
                    .foregroundStyle(Color.textSecondary)
            }
            Spacer()
            
            if let icon = icon {
                GlassCard(cornerRadius: 16) {
                    Image(systemName: icon)
                        .font(.system(size: 18, weight: .semibold))
                        .foregroundStyle(Color.growinPrimary)
                }
                .frame(width: 44, height: 44)
            }
        }
        .padding(.vertical)
    }
}

struct PremiumButtonStyle: ButtonStyle {
    var color: Color

    func makeBody(configuration: Configuration) -> some View {
        configuration.label
            .padding(.horizontal, 24)
            .padding(.vertical, 14)
            .background(
                ZStack {
                    Rectangle()
                        .fill(color)

                    Rectangle()
                        .stroke(Color.glassBorder, lineWidth: 1)
                }
            )
            .foregroundStyle(Color.textPrimary)
            .shadow(color: color.opacity(0.4), radius: 15, x: 0, y: 8)
            .scaleEffect(configuration.isPressed ? 0.92 : 1.0)
            .animation(.spring(), value: configuration.isPressed)
            .sensoryFeedback(trigger: configuration.isPressed) { old, new in
                return new ? .impact : nil
            }
    }
}

struct OptionalAccessibilityHintModifier: ViewModifier {
    let hint: String?

    func body(content: Content) -> some View {
        if let hint = hint {
            content.accessibilityHint(hint)
        } else {
            content
        }
    }
}

struct PremiumButton: View {
    let title: String
    var icon: String? = nil
    var color: Color = .growinPrimary
    var accessibilityHintText: String? = nil
    let action: () -> Void
    
    var body: some View {
        Button(action: action) {
            HStack(spacing: 8) {
                if let icon = icon {
                    Image(systemName: icon)
                }
                Text(title)
                    .premiumTypography(.title)
            }
        }
        .buttonStyle(PremiumButtonStyle(color: color))
        .modifier(OptionalAccessibilityHintModifier(hint: accessibilityHintText))
    }
}

// Reusing Existing Logic for PersonaIcon & MarkdownText with slight style tweaks
struct PersonaIcon: View {
    let name: String
    
    var body: some View {
        Image(systemName: iconName)
            .foregroundStyle(iconColor)
            .font(.system(size: 14, weight: .bold))
            .padding(8)
            .background(iconColor.opacity(0.1))
            .clipShape(Circle())
    }
    
    private var iconName: String {
        switch name {
        case "Portfolio Analyst": return "chart.pie.fill"
        case "Risk Manager": return "shield.fill"
        case "Technical Trader": return "chart.line.uptrend.xyaxis"
        case "Execution Specialist": return "bolt.fill"
        default: return "brain.head.profile"
        }
    }
    
    private var iconColor: Color {
        switch name {
        case "Portfolio Analyst": return Color.Persona.analyst
        case "Risk Manager": return Color.Persona.risk
        case "Technical Trader": return Color.Persona.trader
        case "Execution Specialist": return Color.Persona.execution
        default: return .white
        }
    }
}

struct ParsedMessage {
    let cleanContent: String
    let thoughts: String?

    init(rawContent: String) {
        var content = rawContent
        var extractedThoughts: String? = nil

        // SOTA Regex: Detect <think> blocks
        let pattern = "<think>(.*?)</think>"
        if let regex = try? NSRegularExpression(pattern: pattern, options: [.dotMatchesLineSeparators, .caseInsensitive]) {
            let nsString = content as NSString
            let results = regex.matches(in: content, options: [], range: NSRange(location: 0, length: nsString.length))

            if let match = results.first {
                extractedThoughts = nsString.substring(with: match.range(at: 1)).trimmingCharacters(in: .whitespacesAndNewlines)
                content = regex.stringByReplacingMatches(in: content, options: [], range: NSRange(location: 0, length: nsString.length), withTemplate: "")
            }
        }

        self.cleanContent = content.trimmingCharacters(in: .whitespacesAndNewlines)
        self.thoughts = extractedThoughts
    }
}

struct MarkdownText: View {
    let content: String
    @State private var showThoughts = false

    private var parsed: ParsedMessage {
        ParsedMessage(rawContent: content)
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            // 1. Intelligence Trace (Progressive Disclosure)
            if let thoughts = parsed.thoughts {
                VStack(alignment: .leading, spacing: 8) {
                    Button(action: { 
                        withAnimation(.spring(response: 0.4, dampingFraction: 0.8)) { 
                            showThoughts.toggle() 
                        } 
                    }, label: {
                        HStack(spacing: 6) {
                            Image(systemName: "brain.head.profile")
                                .font(.system(size: 10))
                            Text("INTELLIGENCE TRACE")
                                .font(.system(size: 9, weight: .black))
                                .kerning(0.5)
                            Spacer()
                            Image(systemName: showThoughts ? "chevron.up" : "chevron.down")
                                .font(.system(size: 8))
                        }
                        .foregroundStyle(Color.stitchNeonCyan)
                        .padding(.horizontal, 12)
                        .padding(.vertical, 8)
                        .background(
                            ZStack {
                                Color.stitchNeonCyan.opacity(0.05)
                                BlurView(material: .menu, blendingMode: .withinWindow)
                            }
                        )
                        .cornerRadius(0)
                        .overlay(
                            Rectangle()
                                .stroke(Color.stitchNeonCyan.opacity(0.2), lineWidth: 0.5)
                        )
                        })
                        .buttonStyle(.plain)
                        .accessibilityLabel(showThoughts ? "Collapse Intelligence Trace" : "Expand Intelligence Trace")
                        .accessibilityHint(showThoughts ? "Hides the internal intelligence trace" : "Reveals the internal intelligence trace")
                        .accessibilityAddTraits(.isButton)

                        if showThoughts {
                        Text(thoughts)
                            .font(.system(size: 11, design: .monospaced))
                            .foregroundStyle(Color.textSecondary.opacity(0.8))
                            .padding(.leading, 12)
                            .padding(.vertical, 6)
                            .frame(maxWidth: .infinity, alignment: .leading)
                            .overlay(
                                Rectangle()
                                    .fill(Color.stitchNeonCyan.opacity(0.3))
                                    .frame(width: 1.5)
                                , alignment: .leading
                            )
                            .transition(.opacity.combined(with: .move(edge: .top)))
                        }

                }
                .padding(.bottom, 4)
            }

            // 2. Primary Response (Calm UI)
            if !parsed.cleanContent.isEmpty {
                Text(LocalizedStringKey(parsed.cleanContent))
                    .premiumTypography(.body)
                    .lineSpacing(4)
                    .textSelection(.enabled)
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .fixedSize(horizontal: false, vertical: true)
                    .environment(\.openURL, OpenURLAction { url in
                        if url.scheme == "growin" {
                            if url.host == "ledger" {
                                let ticker = url.lastPathComponent
                                if !ticker.isEmpty {
                                    NotificationCenter.default.post(
                                        name: NSNotification.Name("DeepLinkTicker"),
                                        object: nil,
                                        userInfo: ["ticker": ticker]
                                    )
                                    return .handled
                                }
                            }
                        }
                        return .systemAction
                    })
            }
        }
    }
}

struct BlurView: NSViewRepresentable {
    let material: NSVisualEffectView.Material
    let blendingMode: NSVisualEffectView.BlendingMode
    
    func makeNSView(context: Context) -> NSVisualEffectView {
        let view = NSVisualEffectView()
        view.material = material
        view.blendingMode = blendingMode
        view.state = .active
        return view
    }
    
    func updateNSView(_ nsView: NSVisualEffectView, context: Context) {
        nsView.material = material
        nsView.blendingMode = blendingMode
    }
}

struct StatusLight: View {
    let color: Color
    var isAnimated: Bool = false
    
    @State private var opacity: Double = 1.0
    
    var body: some View {
        Circle()
            .fill(color)
            .frame(width: 8, height: 8)
            .shadow(color: color.opacity(0.8), radius: 4)
            .opacity(opacity)
            .onAppear {
                if isAnimated {
                    withAnimation(.easeInOut(duration: 1.2).repeatForever(autoreverses: true)) {
                        opacity = 0.4
                    }
                }
            }
    }
}

struct ErrorCard: View {
    let message: String
    let retryAction: () -> Void
    
    var body: some View {
        GlassCard(cornerRadius: 16) {
            VStack(spacing: 16) {
                HStack(spacing: 12) {
                    Image(systemName: "exclamationmark.octagon.fill")
                        .font(.system(size: 24))
                        .foregroundStyle(Color.pnlDown)
                    
                    VStack(alignment: .leading, spacing: 4) {
                        Text("SIMULATION ERROR")
                            .premiumTypography(.overline)
                            .foregroundStyle(Color.pnlDown)
                        Text(message)
                            .premiumTypography(.body)
                            .foregroundStyle(Color.textSecondary)
                    }
                    Spacer()
                }
                
                Button(action: retryAction) {
                    HStack {
                        Image(systemName: "arrow.clockwise")
                        Text("RETRY PROTOCOL")
                    }
                    .premiumTypography(.overline)
                    .padding(.horizontal, 16)
                    .padding(.vertical, 8)
                    .background(Color.pnlDown.opacity(0.1))
                    .clipShape(Rectangle())
                    .foregroundStyle(Color.pnlDown)
                }
                .buttonStyle(.plain)
                .accessibilityLabel("Retry Protocol")
                .accessibilityHint("Attempts to run the protocol simulation again")
                .accessibilityAddTraits(.isButton)
            }
        }
        .padding(.horizontal)
    }
}

struct GradientBackground: View {
    var body: some View {
        ZStack {
            Color.growinDarkBg
            
            LinearGradient(
                colors: [Color.growinDarkBg, Color.growinSurface.opacity(0.8)],
                startPoint: .top,
                endPoint: .bottom
            )
        }
        .ignoresSafeArea()
    }
}

// MARK: - Safety Components

struct SlideToConfirm: View {
    let title: String
    let action: () -> Void
    
    @State private var offset: CGFloat = 0
    @State private var isConfirmed = false
    private let trackWidth: CGFloat = 300
    private let handleSize: CGFloat = 56
    
    var body: some View {
        ZStack {
            // Track
            Capsule()
                .fill(Color.glassShine)
                .frame(width: trackWidth, height: handleSize)
                .overlay(
                    Text(title)
                        .font(.system(size: 12, weight: .bold))
                        .foregroundStyle(Color.textTertiary)
                )
            
            // Progress Fill
            HStack {
                Capsule()
                    .fill(Color.growinPrimary)
                    .frame(width: handleSize + offset, height: handleSize)
                Spacer()
            }
            .frame(width: trackWidth)
            
            // Handle
            HStack {
                ZStack {
                    Circle()
                        .fill(Color.textPrimary)
                        .frame(width: handleSize - 8, height: handleSize - 8)
                        .shadow(radius: 5)
                    
                    Image(systemName: isConfirmed ? "checkmark" : "chevron.right.2")
                        .foregroundStyle(Color.growinPrimary)
                        .font(.system(size: 18, weight: .black))
                }
                .offset(x: offset + 4)
                .gesture(
                    DragGesture()
                        .onChanged { value in
                            if !isConfirmed {
                                let newOffset = value.translation.width
                                if newOffset > 0 && newOffset < trackWidth - handleSize {
                                    offset = newOffset
                                }
                            }
                        }
                        .onEnded { value in
                            if !isConfirmed {
                                if offset > trackWidth * 0.7 {
                                    withAnimation(.spring()) {
                                        offset = trackWidth - handleSize
                                        isConfirmed = true
                                    }
                                    DispatchQueue.main.asyncAfter(deadline: .now() + 0.3) {
                                        action()
                                    }
                                } else {
                                    withAnimation(.spring()) {
                                        offset = 0
                                    }
                                }
                            }
                        }
                )
                Spacer()
            }
            .frame(width: trackWidth)
        }
    }
}

// MARK: - Glass Effect System

enum Glass {
    case thin
    case regular
    case thick
    case ultraThin
    
    var material: Material {
        switch self {
        case .thin: return .thinMaterial
        case .regular: return .regularMaterial
        case .thick: return .thickMaterial
        case .ultraThin: return .ultraThinMaterial
        }
    }
    
    func interactive() -> Glass {
        return self
    }
}

struct GlassEffect: ViewModifier {
    let style: Glass
    
    func body(content: Content) -> some View {
        content
            .background(style.material)
    }
}

extension View {
    func glassEffect(_ style: Glass) -> some View {
        modifier(GlassEffect(style: style))
    }
    
    func glassEffect<S: Shape>(_ style: Glass, in shape: S) -> some View {
        self.background(shape.fill(style.material))
    }
}

// MARK: - New Components from Stitch Designs

enum ConfidenceLevel {
    case high, medium, low
    
    var color: Color {
        switch self {
        case .high: return .pnlUp
        case .medium: return .stitchNeonYellow
        case .low: return .pnlDown
        }
    }
    
    var label: String {
        switch self {
        case .high: return "High"
        case .medium: return "Fair"
        case .low: return "Speculative"
        }
    }
}

struct ConfidenceIndicator: View {
    let score: Double // 0.0 to 1.0
    
    var level: ConfidenceLevel {
        if score >= 0.9 { return .high }
        if score >= 0.7 { return .medium }
        return .low
    }
    
    var body: some View {
        HStack(spacing: 6) {
            Text(level.label.uppercased())
                .premiumTypography(.overline)
                .foregroundStyle(level.color)
            
            Text(String(format: "%.0f%%", score * 100))
                .premiumTypography(.caption)
                .monospacedDigit()
                .foregroundStyle(Color.textPrimary)
        }
        .padding(.horizontal, 10)
        .padding(.vertical, 5)
        .background(
            Capsule()
                .fill(level.color.opacity(0.1))
        )
        .overlay(
            Capsule()
                .stroke(
                    level.color.opacity(0.4),
                    style: StrokeStyle(
                        lineWidth: 1,
                        dash: level == .low ? [4] : []
                    )
                )
        )
    }
}

struct ReasoningChip: View {
    let agent: String
    let action: String
    let isActive: Bool
    
    var body: some View {
        HStack(spacing: 8) {
            if isActive {
                ProgressView()
                    .controlSize(.mini)
                    .tint(Color.stitchNeonIndigo)
            } else {
                PersonaIcon(name: agent)
                    .scaleEffect(0.8)
            }
            
            VStack(alignment: .leading, spacing: 0) {
                Text(agent.uppercased())
                    .premiumTypography(.overline)
                    .font(.system(size: 9))
                    .foregroundStyle(.secondary)
                Text(action)
                    .premiumTypography(.caption)
                    .foregroundStyle(Color.textPrimary)
            }
        }
        .padding(.horizontal, 10)
        .padding(.vertical, 6)
        .background(
            GlassCard(cornerRadius: 10) { EmptyView() }
                .opacity(isActive ? 1 : 0.6)
        )
    }
}

struct LogicTreeItem: View {
    let title: String
    let content: String
    let isExpanded: Bool
    let onToggle: () -> Void
    
    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            Button(action: onToggle) {
                HStack {
                    Image(systemName: isExpanded ? "chevron.down" : "chevron.right")
                        .font(.system(size: 12, weight: .bold))
                        .foregroundStyle(Color.growinPrimary)
                    
                    Text(title)
                        .premiumTypography(.title)
                        .font(.system(size: 14))
                    
                    Spacer()
                }
            }
            .buttonStyle(.plain)
            .accessibilityLabel("\(isExpanded ? "Collapse" : "Expand") \(title)")
            .accessibilityHint(isExpanded ? "Collapses the \(title) content" : "Expands the \(title) content to show more details")
            .accessibilityAddTraits(.isButton)
            
            if isExpanded {
                Text(content)
                    .premiumTypography(.body)
                    .font(.system(size: 13))
                    .foregroundStyle(Color.textSecondary)
                    .padding(.leading, 20)
                    .transition(.opacity.combined(with: .move(edge: .top)))
            }
        }
        .padding(12)
        .background(Color.glassShine)
        .clipShape(Rectangle())
    }
}

struct AgentStatusBadge: View {
    let status: String
    let confidence: Double? // 0.0 to 1.0
    
    var body: some View {
        HStack(spacing: 6) {
            if status == "analyzing" || status == "working" {
                Circle()
                    .stroke(statusColor.opacity(0.3), lineWidth: 2)
                    .frame(width: 8, height: 8)
                    .overlay(
                        Circle()
                            .trim(from: 0, to: 0.7)
                            .stroke(statusColor, lineWidth: 2)
                            .rotationEffect(.degrees(360))
                    )
            } else {
                Circle()
                    .fill(statusColor)
                    .frame(width: 8, height: 8)
            }
            
            Text(status.uppercased())
                .premiumTypography(.overline)
                .foregroundStyle(statusColor)
            
            if let confidence = confidence {
                Text("|")
                    .foregroundStyle(Color.glassBorder)
                Text(String(format: "%.0f%%", confidence * 100))
                    .premiumTypography(.caption)
                    .monospacedDigit()
                    .foregroundStyle(Color.textPrimary.opacity(0.8))
            }
        }
        .padding(.horizontal, 10)
        .padding(.vertical, 5)
        .background(
            Capsule()
                .fill(statusColor.opacity(0.1))
        )
        .overlay(
            Capsule()
                .stroke(statusColor.opacity(0.3), lineWidth: 0.5)
        )
    }
    
    private var statusColor: Color {
        switch status.lowercased() {
        case "working", "analyzing": return .orange
        case "ready", "stable": return .pnlUp
        case "error", "alert": return .pnlDown
        case "processing": return .stitchNeonCyan
        default: return .gray
        }
    }
}

struct FinancialMetricView: View {
    let title: String
    let value: String
    let change: String?
    let changePositive: Bool?
    
    private var accessibilityLabelText: String {
        var label = "\(title): \(value)"
        if let change = change, let changePositive = changePositive {
            let direction = changePositive ? "Up" : "Down"
            label += ", \(direction) \(change)"
        }
        return label
    }

    static func signedChange(_ raw: String, positive: Bool) -> String {
        let trimmed = raw.trimmingCharacters(in: .whitespaces)
        if trimmed.hasPrefix("+") || trimmed.hasPrefix("-") || trimmed.hasPrefix("−") {
            return trimmed.replacingOccurrences(of: "-", with: "−")
        }
        return positive ? "+\(trimmed)" : "−\(trimmed)"
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 6) {
            Text(title.uppercased())
                .premiumTypography(.overline)
                .foregroundStyle(Color.textSecondary)
            
            Text(value)
                .font(.system(size: 22, weight: .bold, design: .monospaced))
                .monospacedDigit()
                .foregroundStyle(Color.textPrimary)
                .minimumScaleFactor(0.8)
            
            if let change = change, let changePositive = changePositive {
                HStack(spacing: 4) {
                    Image(systemName: changePositive ? "arrow.up.right" : "arrow.down.right")
                    Text(Self.signedChange(change, positive: changePositive))
                        .monospacedDigit()
                }
                .premiumTypography(.caption)
                .foregroundStyle(changePositive ? Color.pnlUp : Color.pnlDown)
                .padding(.horizontal, 6)
                .padding(.vertical, 2)
                .background((changePositive ? Color.pnlUp : Color.pnlDown).opacity(0.1))
            }
        }
        .accessibilityElement(children: .combine)
        .accessibilityLabel(accessibilityLabelText)
        .padding(16)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(
            ZStack {
                Rectangle()
                    .fill(Color.growinSurface.opacity(0.4))
                
                Rectangle()
                    .stroke(Color.glassShine, lineWidth: 1)
            }
        )
    }
}

// MARK: - Brutal Editorial System (Stitch Inspired)

struct EditorialTypography: ViewModifier {
    enum Style {
        case display, headline, technicalLabel, technicalData
    }
    
    let style: Style
    
    func body(content: Content) -> some View {
        switch style {
        case .display:
            content
                .font(.system(size: 48, weight: .regular, design: .default).italic())
                .tracking(-1.5)
                .foregroundStyle(Color.brutalOffWhite)
        case .headline:
            content
                .font(.system(size: 24, weight: .regular, design: .default))
                .tracking(-0.5)
                .foregroundStyle(Color.brutalOffWhite)
        case .technicalLabel:
            content
                .font(.system(size: 10, weight: .regular, design: .monospaced))
                .tracking(2.0)
                .textCase(.uppercase)
                .foregroundStyle(Color.textSecondary)
        case .technicalData:
            content
                .font(.system(size: 14, weight: .regular, design: .monospaced))
                .monospacedDigit()
                .foregroundStyle(Color.brutalOffWhite)
        }
    }
}

extension View {
    func editorialTypography(_ style: EditorialTypography.Style) -> some View {
        modifier(EditorialTypography(style: style))
    }
}

struct SovereignBackground: View {
    var body: some View {
        Color.brutalCharcoal
            .ignoresSafeArea()
    }
}

struct TechnicalLedgerRow: View {
    let label: String
    let value: String
    let trend: String?
    let isPositive: Bool?

    static func signedTrend(_ raw: String, isPositive: Bool?) -> String {
        let trimmed = raw.trimmingCharacters(in: .whitespaces)
        if trimmed.hasPrefix("+") || trimmed.hasPrefix("-") || trimmed.hasPrefix("−") {
            return trimmed.replacingOccurrences(of: "-", with: "−")
        }
        if isPositive == true { return "+\(trimmed)" }
        if isPositive == false { return "−\(trimmed)" }
        return trimmed
    }
    
    var body: some View {
        HStack(alignment: .firstTextBaseline) {
            Text(label)
                .editorialTypography(.headline)
            
            Spacer()
            
            VStack(alignment: .trailing, spacing: 4) {
                Text(value)
                    .editorialTypography(.technicalData)
                    .monospacedDigit()
                
                if let trend = trend {
                    Text(Self.signedTrend(trend, isPositive: isPositive))
                        .font(.system(size: 10, weight: .regular, design: .monospaced))
                        .monospacedDigit()
                        .foregroundStyle(isPositive == true ? Color.pnlUp : Color.pnlDown)
                }
            }
        }
        .padding(.vertical, 16)
    }
}
