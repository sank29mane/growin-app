import SwiftUI

/// SovereignTheme: The "Brutal Editorial" foundation for Phase 40.
/// Enforces "Authority through Absence" with 0px corners and tonal layering.
public enum SovereignTheme {
    
    // MARK: - Palette (Authority through Absence)
    // Hex values strictly follow the Sovereign Alpha Command Center research.
    
    public enum Colors {
        public static let brutalCharcoal = Color(hex: "121212")
        public static let brutalRecessed = Color(hex: "0A0A0A")
        public static let brutalOffWhite = Color(hex: "F5F5F7")
        public static let brutalChartreuse = Color(hex: "DFFF00") // The "Acid" accent
        public static let technicalBorder = Color.white.opacity(0.15)
    }
    
    // MARK: - Typography (Technical & Wealth)
    
    public enum Fonts {
        /// Prose uses SF Pro. Call sites keep the old helper names so the
        /// token pass does not rewrite every label.
        public static func notoSerif(size: CGFloat, weight: Font.Weight = .regular) -> Font {
            return .system(size: size, weight: weight, design: .default)
        }
        
        /// Figures use SF Mono. Pair with `.monospacedDigit()` at the view.
        public static func spaceGrotesk(size: CGFloat, weight: Font.Weight = .regular) -> Font {
            return .system(size: size, weight: weight, design: .monospaced)
        }
        
        /// Archival figures: SF Mono.
        public static func monacoTechnical(size: CGFloat) -> Font {
            return .system(size: size, weight: .regular, design: .monospaced)
        }

        public static func prose(size: CGFloat, weight: Font.Weight = .regular) -> Font {
            .system(size: size, weight: weight, design: .default)
        }

        public static func figures(size: CGFloat, weight: Font.Weight = .regular) -> Font {
            .system(size: size, weight: weight, design: .monospaced)
        }
    }
}

// MARK: - Extensions

extension Color {
    public static let brutalCharcoal = SovereignTheme.Colors.brutalCharcoal
    public static let brutalRecessed = SovereignTheme.Colors.brutalRecessed
    public static let brutalOffWhite = SovereignTheme.Colors.brutalOffWhite
    public static let brutalChartreuse = SovereignTheme.Colors.brutalChartreuse
}

extension View {
    /// Applies the Sovereign Wealth Header style (Noto Serif)
    func sovereignHeader(size: CGFloat = 32) -> some View {
        self.font(SovereignTheme.Fonts.notoSerif(size: size))
            .foregroundStyle(Color.brutalOffWhite)
    }
    
    /// Applies the Sovereign Technical Data style (Space Grotesk)
    func sovereignTechnical(size: CGFloat = 14) -> some View {
        self.font(SovereignTheme.Fonts.spaceGrotesk(size: size))
            .foregroundStyle(Color.brutalOffWhite)
    }
    
    /// Halt chartreuse is reserved for `Engage Mac halt`. Other accents stay off-white.
    func acidAccent() -> some View {
        self.foregroundStyle(Color.brutalOffWhite)
    }
}
