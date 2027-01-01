import AppKit
import SwiftUI

/// One stage-ceiling figure for the India pilot. Band, headroom, row cap, and
/// the goal slider all read this token.
enum StageCeiling {
    static let inr: Double = 50_000

    static var formattedINR: String {
        formatINR(inr, fractionDigits: 0)
    }

    static func formatINR(_ value: Double, fractionDigits: Int = 2) -> String {
        let formatter = NumberFormatter()
        formatter.locale = Locale(identifier: "en_IN")
        formatter.numberStyle = .currency
        formatter.currencyCode = "INR"
        formatter.maximumFractionDigits = fractionDigits
        formatter.minimumFractionDigits = fractionDigits
        return formatter.string(from: NSNumber(value: value)) ?? formattedFallback(value, fractionDigits: fractionDigits)
    }

    static func signedINR(_ value: Double, fractionDigits: Int = 2) -> String {
        let formatted = formatINR(abs(value), fractionDigits: fractionDigits)
        return value >= 0 ? "+\(formatted)" : "−\(formatted)"
    }

    private static func formattedFallback(_ value: Double, fractionDigits: Int) -> String {
        let formatter = NumberFormatter()
        formatter.locale = Locale(identifier: "en_IN")
        formatter.maximumFractionDigits = fractionDigits
        formatter.minimumFractionDigits = fractionDigits
        let digits = formatter.string(from: NSNumber(value: value)) ?? "\(value)"
        return "₹\(digits)"
    }
}

enum WindowWorkspace: String, Equatable {
    case india
    case uk
}

/// Front-window stamp for the menu bar. Unbound windows publish UNKNOWN.
@Observable
@MainActor
final class FrontWindowChrome {
    static let shared = FrontWindowChrome()

    var workspace: WindowWorkspace?
    var mode: ModeBand.Kind = .unknown
    var publishesIndiaHaltHeadroom = false
    /// Remaining room against the existing −8% halt latch. Display only.
    /// Nil until a real backend or latch source populates it. Never invent 8.0%.
    var haltHeadroomPercent: Double? = nil
    var isTier3Halt = false
    @ObservationIgnored private(set) var ownerWindowID: ObjectIdentifier?

    var isBound: Bool { workspace != nil }

    var menuBarGlyph: String {
        isBound ? "stop.fill" : "square.dashed"
    }

    var menuBarLabel: String {
        MenuBarChrome.label(
            workspace: workspace,
            mode: mode,
            publishesIndiaHaltHeadroom: publishesIndiaHaltHeadroom,
            haltHeadroomPercent: haltHeadroomPercent
        )
    }

    func publish(
        owner: ObjectIdentifier,
        workspace: WindowWorkspace?,
        mode: ModeBand.Kind,
        publishesIndiaHaltHeadroom: Bool
    ) {
        self.ownerWindowID = owner
        self.workspace = workspace
        self.mode = workspace == nil ? .unknown : mode
        self.publishesIndiaHaltHeadroom = publishesIndiaHaltHeadroom && workspace == .india
    }

    func clearIfOwner(owner: ObjectIdentifier) {
        guard ownerWindowID == owner else { return }
        publishUnbound()
    }

    func publishUnbound() {
        ownerWindowID = nil
        workspace = nil
        mode = .unknown
        publishesIndiaHaltHeadroom = false
        haltHeadroomPercent = nil
    }
}

enum MenuBarChrome {
    static func label(
        workspace: WindowWorkspace?,
        mode: ModeBand.Kind,
        publishesIndiaHaltHeadroom: Bool,
        haltHeadroomPercent: Double?
    ) -> String {
        guard workspace != nil, mode != .unknown else {
            return ModeBand.Kind.unknown.display
        }
        guard let haltHeadroomPercent else {
            return ModeBand.Kind.unknown.display
        }
        guard publishesIndiaHaltHeadroom else {
            return ModeBand.Kind.unknown.display
        }
        let formatter = NumberFormatter()
        formatter.locale = Locale(identifier: "en_IN")
        formatter.minimumFractionDigits = 1
        formatter.maximumFractionDigits = 1
        guard let digits = formatter.string(from: NSNumber(value: haltHeadroomPercent)) else {
            return ModeBand.Kind.unknown.display
        }
        return "\(digits)%"
    }
}

/// One mode chip per content window. Display strings live only here.
struct ModeBand: View {
    enum Kind: String, CaseIterable, Equatable {
        case research
        case shadow
        case liveMicro
        case practice
        case replay
        case unknown

        var display: String {
            switch self {
            case .research: return "RESEARCH"
            case .shadow: return "SHADOW"
            case .liveMicro: return "LIVE MICRO"
            case .practice: return "PRACTICE"
            case .replay: return "REPLAY"
            case .unknown: return "UNKNOWN"
            }
        }
    }

    let kind: Kind

    var body: some View {
        HStack(spacing: 12) {
            chip
            Spacer(minLength: 8)
            Text(StageCeiling.formattedINR)
                .font(.system(size: 11, weight: .medium, design: .monospaced))
                .monospacedDigit()
                .foregroundStyle(Color.brutalOffWhite)
        }
        .padding(.horizontal, 12)
        .padding(.vertical, 8)
        .background(Color.brutalCharcoal)
        .accessibilityElement(children: .combine)
        .accessibilityLabel("\(kind.display) \(StageCeiling.formattedINR)")
    }

    @ViewBuilder
    private var chip: some View {
        let title = Text(kind.display)
            .font(.system(size: 11, weight: .bold, design: .default))
            .padding(.horizontal, 8)
            .padding(.vertical, 4)

        switch kind {
        case .liveMicro:
            title
                .foregroundStyle(Color.brutalOffWhite)
                .background(Color.breach)
        case .unknown:
            title
                .foregroundStyle(Color.brutalOffWhite.opacity(0.55))
                .overlay(
                    Rectangle()
                        .stroke(
                            Color.brutalOffWhite.opacity(0.35),
                            style: StrokeStyle(lineWidth: 1, dash: [4, 3])
                        )
                )
        default:
            title
                .foregroundStyle(Color.brutalOffWhite)
                .overlay(
                    Rectangle()
                        .stroke(Color.brutalOffWhite.opacity(0.4), lineWidth: 1)
                )
        }
    }
}

/// Compact square halt sheet. Chartreuse is spent only on the named control.
struct Tier3HaltSheet: View {
    var onEngage: () -> Void = {}

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            Text("Mac halt is latched. New buys stay refused until the operator engages.")
                .font(.system(size: 13, weight: .medium, design: .default))
                .foregroundStyle(Color.brutalOffWhite)
                .fixedSize(horizontal: false, vertical: true)

            HStack(spacing: 16) {
                Button("Engage Mac halt") {
                    onEngage()
                }
                .buttonStyle(.plain)
                .font(.system(size: 13, weight: .bold, design: .default))
                .foregroundStyle(Color.brutalCharcoal)
                .padding(.horizontal, 12)
                .padding(.vertical, 8)
                .background(Color.brutalChartreuse)
                .accessibilityLabel("Engage Mac halt")

                Button("Keep watching") {}
                    .buttonStyle(.plain)
                    .font(.system(size: 13, weight: .medium, design: .default))
                    .foregroundStyle(Color.brutalOffWhite)
            }
        }
        .padding(16)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(Color.brutalCharcoal)
        .overlay(
            Rectangle()
                .stroke(Color.brutalOffWhite.opacity(0.4), lineWidth: 1)
        )
        .accessibilityElement(children: .contain)
        .accessibilityLabel("BREACH halt sheet")
    }
}

/// Stamps the front window and mounts one ModeBand. Tier 3 adds the 8 px edge.
@MainActor
private final class WeakWindowBox {
    weak var window: NSWindow?
}

private struct WindowAccessor: NSViewRepresentable {
    var onWindowChange: @MainActor (NSWindow?) -> Void

    func makeNSView(context: Context) -> WindowCaptureView {
        let view = WindowCaptureView()
        view.onWindowChange = onWindowChange
        return view
    }

    func updateNSView(_ nsView: WindowCaptureView, context: Context) {
        nsView.onWindowChange = onWindowChange
        nsView.reportWindowIfChanged()
    }
}

@MainActor
private final class WindowCaptureView: NSView {
    var onWindowChange: (@MainActor (NSWindow?) -> Void)?
    private weak var lastReportedWindow: NSWindow?

    override func viewDidMoveToWindow() {
        super.viewDidMoveToWindow()
        reportWindowIfChanged()
    }

    func reportWindowIfChanged() {
        guard window !== lastReportedWindow else { return }
        lastReportedWindow = window
        Task { @MainActor [weak self] in
            guard let self else { return }
            self.onWindowChange?(self.window)
        }
    }
}

struct WorkspaceWindowChrome<Content: View>: View {
    let workspace: WindowWorkspace?
    let mode: ModeBand.Kind
    let publishesIndiaHaltHeadroom: Bool
    @ViewBuilder var content: () -> Content

    @State private var chrome = FrontWindowChrome.shared
    @State private var windowBox = WeakWindowBox()

    private var showsTier3: Bool {
        chrome.isTier3Halt && publishesIndiaHaltHeadroom && workspace == .india
    }

    var body: some View {
        VStack(spacing: 0) {
            ModeBand(kind: workspace == nil ? .unknown : mode)
            if showsTier3 {
                Tier3HaltSheet()
            }
            content()
        }
        .padding(showsTier3 ? 8 : 0)
        .background(showsTier3 ? Color.breach : Color.brutalRecessed)
        .background(
            WindowAccessor { window in
                let previous = windowBox.window
                windowBox.window = window
                if window == nil {
                    if let previous {
                        chrome.clearIfOwner(owner: ObjectIdentifier(previous))
                    }
                } else {
                    if let previous, previous !== window {
                        chrome.clearIfOwner(owner: ObjectIdentifier(previous))
                    }
                    publishIfKey()
                }
            }
            .frame(width: 0, height: 0)
            .allowsHitTesting(false)
            .accessibilityHidden(true)
        )
        .onAppear(perform: publishIfKey)
        .onChange(of: mode) { _, _ in
            publishIfKey()
        }
        .onChange(of: workspace) { _, _ in
            publishIfKey()
        }
        .onChange(of: publishesIndiaHaltHeadroom) { _, _ in
            publishIfKey()
        }
        .onChange(of: chrome.haltHeadroomPercent) { _, _ in
            publishIfKey()
        }
        .onReceive(NotificationCenter.default.publisher(for: NSWindow.didBecomeKeyNotification)) { notification in
            guard let window = notification.object as? NSWindow,
                  let boundWindow = windowBox.window,
                  window === boundWindow else {
                return
            }
            publishIfKey()
        }
        .onReceive(NotificationCenter.default.publisher(for: NSWindow.didResignKeyNotification)) { notification in
            guard let window = notification.object as? NSWindow,
                  let boundWindow = windowBox.window,
                  window === boundWindow else {
                return
            }
            chrome.clearIfOwner(owner: ObjectIdentifier(boundWindow))
        }
        .onDisappear {
            let departing = windowBox.window
            windowBox.window = nil
            if let departing {
                chrome.clearIfOwner(owner: ObjectIdentifier(departing))
            }
        }
    }

    private func publishIfKey() {
        guard let boundWindow = windowBox.window, boundWindow.isKeyWindow else { return }
        chrome.publish(
            owner: ObjectIdentifier(boundWindow),
            workspace: workspace,
            mode: mode,
            publishesIndiaHaltHeadroom: publishesIndiaHaltHeadroom
        )
    }
}
