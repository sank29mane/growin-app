# Phase UX-1 Design Contract

Status: design lock for planning. Audited on `main` at `c7e324bf`. No Swift files were changed.

This contract is the UI source of truth for Phase UX-1. It supersedes the typography and "no border" lines in [docs/STITCH_STRATEGY.md](docs/STITCH_STRATEGY.md) and the Monaco-chat line in [docs/mac_native_architecture.md](docs/mac_native_architecture.md). Those two docs still describe an older editorial pass. The Swift theme does not implement the locks below.

The mode band names six kinds. The brief said seven and then named these six: RESEARCH, SHADOW, LIVE MICRO, PRACTICE, REPLAY, UNKNOWN. No seventh label exists in the theme files. UX-1 must not invent one. PAPER is not a band kind. It is replay copy that already leaks beside REPLAY.

## Locks

| Token | Rule |
| --- | --- |
| Mode band | One `ModeBand` per window. Kind is exactly one of the six names. The word is not repeated in the sidebar, title, footer, row, or menu bar. |
| LIVE MICRO | One kind, two words, one chip. Not a separate LIVE chip plus a MICRO chip. |
| REPLAY | The only word for local paper replay. Drop the extra PAPER ONLY strip. |
| UNKNOWN | Faint dashed outline. No filled color that could read as healthy or halted. |
| Type | `Font.system` design `.default` (SF Pro) for prose. `Font.system` design `.monospaced` (SF Mono) for figures, plus `.monospacedDigit()`. Display money with `Locale(identifier: "en_IN")`. |
| P&L up | Muted teal `#3D7A72`, always with a plus sign. |
| P&L down | Muted rose `#8C5A62`, always with a minus sign. |
| BREACH and the LIVE MICRO chip | Saturated red `#C4314B` only. Same hue may paint the tier-3 window edge. It must not paint an ordinary down day. |
| Chartreuse `#DFFF00` | The single label `Engage Mac halt`. Nowhere else. |
| Tier 3 | 8 px red window edge, plus one compact square-corner top sheet with a 1 px border. Not a second full-width red banner. Not a signing sheet. |
| Menu bar | Distance-to-halt only. Square stop glyph. One workspace, the front window's workspace. |
| Stage ceiling | One figure, ₹50,000, from one token. Band, headroom, row cap, and goal slider read that token. |
| Invented chrome | No HSM, TPM, Neural Engine, ANE, chip, or model-name claims in window chrome. No account id, masked or last-four. |

Corner radius for ordinary surfaces stays 0. The tier-3 sheet is the bordered exception. Capsules are out.

---

## 1. Gap Analysis (Current `Growin/` Theme vs Sovereign macOS Architecture)

Two palettes are both live. Neither has a mode token, a P&L token, a stage ceiling, or a halt treatment.

Brutal palette, [Growin/Core/SovereignTheme.swift](Growin/Core/SovereignTheme.swift):

| Lines | What is there | Lock it breaks |
| --- | --- | --- |
| 10–15 | `brutalCharcoal` `#121212`, `brutalRecessed` `#0A0A0A`, `brutalOffWhite` `#F5F5F7`, `brutalChartreuse` `#DFFF00`, `technicalBorder` white at 0.15 | Chartreuse is a global accent. The lock reserves it for `Engage Mac halt`. |
| 21–24 | `notoSerif` calls `.custom("NotoSerif-Regular")` and ignores `weight` | Q3. The face is not bundled (`UIAppFonts` is absent). |
| 26–29 | `spaceGrotesk` calls `.custom("SpaceGrotesk-Regular")` and ignores `weight` | Same. |
| 31–34 | `monacoTechnical` calls `.custom("Monaco")` | Q3 wants SF Mono via `.monospaced`, not a named face. |
| 48–63 | `sovereignHeader`, `sovereignTechnical`, and `acidAccent()` push those faces and chartreuse onto any view | Mode chrome and P&L cannot pass through these modifiers. |

Neon palette, [Growin/Color+Extension.swift](Growin/Color+Extension.swift):

| Lines | What is there | Lock it breaks |
| --- | --- | --- |
| 4–9 | `stitchNeonIndigo` `#6366F1`, cyan `#06B6D4`, purple `#A855F7`, `stitchNeonGreen` `#10B981`, `stitchNeonYellow` `#F59E0B` | This is the SaaS palette [docs/STITCH_STRATEGY.md](docs/STITCH_STRATEGY.md) line 6 says to leave. It is still the default button color. Green and yellow are these stitch names, not the three brand aliases. |
| 12–14 | `growinPrimary`, `growinSecondary`, and `growinAccent` alias indigo, cyan, and purple only | `growinGreen` is the green alias, and it is on line 34. |
| 17–18 | `growinDarkBg` `#0A0A0B`, `growinSurface` `#141416` | A second charcoal, 1 digit off `brutalRecessed` / not the same as `brutalCharcoal`. |
| 26–29 | `primaryGradient` indigo to purple | Decoration the brutal system does not have. |
| 33–35 | `growinRed` `#F43F5E`, `growinGreen` = emerald `#10B981`, `growinOrange` = amber `#F59E0B` | Saturated green and rose. `#F43F5E` will collide with BREACH and the LIVE MICRO chip. |
| 38–43 | Persona indigo, rose `#FB7185`, teal `#2DD4BF`, blue `#60A5FA` | A third teal and a second rose, neither of which is the P&L token. |
| 46–50 | Glass border, shine, white text, zinc `#A1A1AA` and `#71717A` | No mode, halt, or P&L names. |

There is no `Color.pnlUp`, `Color.pnlDown`, `Color.breach`, or `ModeBand` anywhere under `Growin/`.

### 1.1 Mode band

`SovereignTheme`, `ThemeComponents`, `Color+Extension`, and `SovereignSidebar` contain none of the six mode words.

[Growin/Core/SovereignSidebar.swift](Growin/Core/SovereignSidebar.swift) is a second navigation, not a band:

| Lines | Chrome | Problem |
| --- | --- | --- |
| 12–17 | `GROWIN` in chartreuse Space Grotesk, then `ALPHA v1.30` in Monaco | Invented version chrome. Chartreuse spent on a wordmark. |
| 23–28 | CHAT, CONSOLE, PORTFOLIO, WATCHLIST, STRATEGY, ANALYTICS | Not the six modes. A window has no single mode source. |
| 35–40 | `MARKET: LONDON` and `AGENT: JULES-01` | Invented market and agent. The India pilot is NSE. |
| 46 | 1 px `technicalBorder` on a 0-radius frame | Radius matches the brutal rule. The border does not match the Stitch no-divider line. Keep 0 radius. Do not copy this border onto every panel. |
| 62–68 | Selected icon is chartreuse. Label weight flips bold. | Selection must not use the halt CTA color. |

The sidebar component is also unused by the real shell. [Growin/ContentView.swift](Growin/ContentView.swift) lines 17–26 and 64–79 draw a different list (`Alpha Command`, `Paper Operations`, `Goal Planner`) and still paint chartreuse and `Color.red` at lines 183–187 with `SovereignTheme.Fonts.spaceGrotesk` at line 187.

Mode words that already duplicate, outside the theme files:

| Lines | Text | What UX-1 does with it |
| --- | --- | --- |
| [Growin/Models/PaperOperationsModels.swift](Growin/Models/PaperOperationsModels.swift) 248 | `PAPER OPERATIONS` | Screen title, not a mode chip. |
| same file 250 | chip `LIVE` | A replay lifecycle chip using a live word. Remove it. |
| same file 265–266 | `LOCAL INDIA/NSE REPLAY // PAPER ONLY` and `PAPER ONLY · LOCAL REPLAY · NO BROKER` | Two strings say REPLAY and PAPER. The band says REPLAY once. |
| [Growin/Models/TradeApprovalModels.swift](Growin/Models/TradeApprovalModels.swift) 79 | `PRACTICE · Trading 212 demo · virtual funds` | The band says PRACTICE once. The banner may keep "Trading 212 demo · virtual funds" and must drop the mode word. |

[Growin/GrowinApp.swift](Growin/GrowinApp.swift) never reads a workspace or a mode. One process opens three windows plus Settings:

| Lines | Scene | Workspace problem |
| --- | --- | --- |
| 25–36 | Main `WindowGroup` → `ContentView` | No workspace stamp. |
| 62–73 | `live-charts` hardcodes symbol `AAPL` | A US ticker window with no mode band. |
| 75–86 | `agent-console` | Second content window, still no workspace. |
| 88–91 | `Settings` | Allowed as a panel. It is not a second workspace. |
| 94–130 | `MenuBarExtra` | Shows GBP value and day's P&L for whatever `/portfolio/live` returned. Not tied to the front window. |

The single-workspace rule: a window binds one workspace (`india` or `uk`) and one mode kind. The menu bar follows the front window. If no window is front, the menu bar is UNKNOWN, not a leftover P&L figure. The AAPL chart window must not display India halt headroom.

### 1.2 Q3 System typography

[docs/STITCH_STRATEGY.md](docs/STITCH_STRATEGY.md) line 15 still specifies `NOTO_SERIF` and `SPACE_GROTESK`. [docs/mac_native_architecture.md](docs/mac_native_architecture.md) line 16 still specifies Monaco for the agent console. Both lose to Q3.

[Growin/ThemeComponents.swift](Growin/ThemeComponents.swift):

| Lines | Face | Gap |
| --- | --- | --- |
| 14–35 | `PremiumTypography` uses `.system` sizes 34 / 20 / 15 / 13 / 11. Overline is `.monospaced`. | Closest thing to SF Pro. No `.monospacedDigit()`. |
| 644, 771 | `String(format: "%.0f%%", …)` | Not `en_IN`. Not tabular. |
| 821 | `FinancialMetricView` value is `.system(..., design: .rounded)` | Rounded is a third design. Figures need `.monospaced` and `.monospacedDigit()`. |
| 865–885 | `EditorialTypography` display and headline use `.custom("Georgia")`, including italic at 48 pt. Labels and data use `.custom("Monaco")`. | Hardcoded faces. Georgia italic is not a wealth style under Q3. |
| 921 | Trend text is Monaco at 10 pt | Same, and the color is wrong (see 1.3). |

[Growin/Views/GoalPlannerView.swift](Growin/Views/GoalPlannerView.swift) lines 100–106 and 133 repeat `.rounded` for capital and ROI. [Growin/Services/DateUtils.swift](Growin/Services/DateUtils.swift) line 48 and the relay parsers use `en_US_POSIX` for wire values. That stays. Display of rupees does not use POSIX or `en_US`.

No theme function applies `.monospacedDigit()`. A few trading views do (`WatchlistView`, `AccountOverviewBanner`, `MasterLedgerView`). UX-1 makes the token the default on every figure, not a per-view accident.

### 1.3 Q4-A Muted P&L tokens

Current money colors are saturated, and the sign is optional.

| Lines | Behavior |
| --- | --- |
| [Growin/ThemeComponents.swift](Growin/ThemeComponents.swift) 608–616 | Low confidence is `growinRed`. High confidence is `stitchNeonGreen`. A weak probability is not a halt. |
| 825–835 | `FinancialMetricView` paints up `stitchNeonGreen` and down `growinRed` at line 831. The tinted background is line 834. `.clipShape(Capsule())` is line 835. The arrow implies direction. The string `change` is not required to start with `+` or `−`. |
| 919–922 | `TechnicalLedgerRow` paints up `brutalChartreuse` and down `growinRed`. Chartreuse on a profit figure spends the halt CTA color. |
| [Growin/GrowinApp.swift](Growin/GrowinApp.swift) 97–102 | Menu row `Total Value: £…` and `Day's P&L:` with `.green` / `.red`. Positive prefix is `+`. Negative relies on the number's own sign. Currency is GBP. |
| [Growin/Services/PortfolioSummaryObserver.swift](Growin/Services/PortfolioSummaryObserver.swift) 45–48 | Menu label `G: +£…` or `G: £…`, icon `chart.line.uptrend.xyaxis` or `chart.line.downtrend.xyaxis`. This is the Q7 defect in code. |

`growinRed` `#F43F5E` is Rose 500. Persona risk is Rose 400 `#FB7185`. Persona trader is Teal 400 `#2DD4BF`. None of those are the muted pair.

Locked pair, new tokens, not aliases of the neon colors:

- `Color.pnlUp` = `#3D7A72`
- `Color.pnlDown` = `#8C5A62`
- `Color.breach` = `#C4314B` for the word BREACH, the LIVE MICRO chip fill, and the 8 px tier-3 edge

A down day uses `pnlDown` and a leading `−`. It never uses `breach`, `Color.red`, `.red`, `growinRed`, or the LIVE MICRO chip.

### 1.4 Q4 lint rule (proposal)

Add a source scan in the same style as the existing Swift text scans. Do not ship it inside this docs change. Suggested path: `tests/backend/test_ux1_chrome_scan.py`. It reads `Growin/**/*.swift` as text.

Fail the build when any of these match.

Stock and saturated money colors anywhere under `Growin/`:

```regex
foreground(Style|Color)\(\s*\.(green|red)\b
Color\.(green|red|growinRed|growinGreen|stitchNeonGreen)\b
```

Allow `Color.breach` only in `ModeBand`, the tier-3 edge, and a view whose accessibility label contains `BREACH`.

Chartreuse only on the halt control:

```regex
brutalChartreuse|Color\(hex:\s*"DFFF00"\)
```

Allowlist: the token declaration in `SovereignTheme.swift`, and one SwiftUI control whose visible title is exactly `Engage Mac halt`.

Custom display faces:

```regex
\.custom\(\s*"(NotoSerif|SpaceGrotesk|Georgia|Monaco)
```

Missing tabular digits on figure styles. Fail `ThemeComponents.swift` if `FinancialMetricView` or `TechnicalLedgerRow` builds a `Text` of `value`, `change`, or `trend` without `.monospacedDigit()` in that view.

Explicit sign. Fail a line that assigns `menuBarLabel`, or a `Text` of P&L, when the positive branch can produce a digit that is not preceded by `+`, or the negative branch can produce a digit that is not preceded by `-` or `−`. The current `pnl >= 0 ? "+" : ""` in `GrowinApp.swift` line 101 and `PortfolioSummaryObserver.swift` line 46 fails the negative half if the formatter drops the sign.

Locale. Under `Growin/Views/**` and `Growin/GrowinApp.swift`, fail a rupee or `format:` of a money value that does not mention `en_IN`. Do not flag `en_US_POSIX` in `Growin/Models`, `Growin/Security`, or `Growin/Services/DateUtils.swift`.

Masked account ids and hardware claims, under `Growin/Views`, `Growin/Core`, `Growin/ThemeComponents.swift`, and `Growin/GrowinApp.swift`:

```regex
[•*]{2,}\d{0,4}
\b(HSM|TPM|Secure Enclave|Neural Engine|Apple Neural|ANE)\b
```

`Secure Enclave` is a real signer implementation under `Growin/Security/`. The lint scope above keeps that code and keeps it out of chrome.

Mode-word duplication, once `ModeBand` exists. Fail `Text("…")` whose string contains `RESEARCH`, `SHADOW`, `LIVE MICRO`, `PRACTICE`, `REPLAY`, or `UNKNOWN` outside `ModeBand.swift`. Also fail the exact current strings `PAPER ONLY` and the chip `LIVE` in `PaperOperationsCopy`.

### 1.5 Q6 Escalation tier 3

No Swift type draws an 8 px window edge, a bordered top sheet, or the words `Engage Mac halt`. Grep of `*.swift` and `docs/**/*.md` finds no `Engage Mac halt`, `BREACH`, or tier-3 view.

What exists instead:

| Lines | What the user gets today |
| --- | --- |
| [Growin/ThemeComponents.swift](Growin/ThemeComponents.swift) 487–562 | `SlideToConfirm` is a 300×56 capsule, indigo fill, white circle handle. That is a signing gesture. Tier 3 must not reuse it. |
| 425–467 | `ErrorCard` is a glass card titled `SIMULATION ERROR`, rose octagon, `RETRY PROTOCOL` in a capsule. A halt is not a simulation error and not a capsule. |
| 89–136 | `GlassCard` takes `cornerRadius` (default 20) and then clips to `Rectangle()` at line 108. The radius is dead. Hover scales to 1.015 and adds a blur and a shadow. Tier 3 does not use this card. |
| [Growin/Core/SovereignPrimitives.swift](Growin/Core/SovereignPrimitives.swift) 16–23, 42–50, 64–70 | 16–23 is a 0-radius rectangle and a 1 px border, with no offset. Line 44 offsets the card by 2 px. Line 69 offsets the pressed button by 2 px. Right geometry family. Wrong job: there is no 8 px red edge and no single chartreuse action. |

Tier-3 specification for the later Swift change:

- The window content sits inside an 8 px inset whose fill is `Color.breach`. Not 4 px. Not a full-bleed banner behind the toolbar.
- One sheet, top of the window, square corners, max height about a third of the window, 1 px `brutalOffWhite` border at 0.4 opacity. Copy states the halt in one sentence.
- The only filled chartreuse control reads `Engage Mac halt`. Every other action is an off-white text button.
- Menu-bar image for this state is `stop.fill` (a square), not `exclamationmark.triangle`, not a trend arrow.
- A calm LIVE MICRO window keeps the thin mode chip and does not borrow the 8 px edge.

### 1.6 Q7 Menu bar and one workspace per window

[Growin/Services/PortfolioSummaryObserver.swift](Growin/Services/PortfolioSummaryObserver.swift) lines 10–11 and 45–48 publish P&L into `menuBarLabel` and a trend SF Symbol into `menuBarIcon`. [Growin/GrowinApp.swift](Growin/GrowinApp.swift) lines 94–102 render that label and then repeat day's P&L in green or red.

Replacement:

- Glyph: `stop.fill` while a workspace is bound. UNKNOWN uses a dashed-square template, not a green check and not a red triangle.
- Label: headroom to the halt latch, not net liquidation value and not day's P&L. The latch itself stays the product rule already written in the orders contract (drawdown at or below −8% refuses buys). The menu bar shows remaining room, for example a percent, with `.monospacedDigit()`. It does not show `£` or a profit color.
- Pulse: the square's opacity animates only as headroom shrinks. A quiet book is steady. Pulse is not a green flash on a profitable LIVE row.
- One menu bar, one workspace: the front window's workspace. Do not blend the UK practice book into an India LIVE MICRO label.

### 1.7 Stage ceiling and invented chrome

No stage-ceiling constant exists. The only nearby slider is [Growin/Views/GoalPlannerView.swift](Growin/Views/GoalPlannerView.swift) line 121, `range: 100...100000`, step 500, with a rounded text field at lines 102–114 and a 16 pt rounded rect. A Stitch frame can say ₹10,000 in the band and ₹50,000 in headroom because Swift will not stop it.

UX-1 adds one token, `StageCeiling.inr = 50_000`, formatted once with `en_IN` as `₹50,000`. Goal slider max, inbox row cap, evening headroom, and the mode band all read it.

Invented chrome already on screen:

| Lines | Invention |
| --- | --- |
| Sidebar 14–17, 35–40 | `ALPHA v1.30`, `MARKET: LONDON`, `AGENT: JULES-01` |
| [docs/mac_native_architecture.md](docs/mac_native_architecture.md) 33 | Named models: Gemma 4 26B A4B MoE and Nemotron-Cascade-2 30B |
| [docs/mac_native_architecture.md](docs/mac_native_architecture.md) 40–48 | M4 partition table. Line 47 is the 28 GB memory rule. Line 48 is ANE under 10 ms. |

The architecture doc may keep hardware notes for engineers. Window chrome, Stitch frames, and sidebar footnotes must not repeat them. The theme files do not currently print HSM, TPM, or a masked account id. The lint in 1.4 is what keeps it that way. [Growin/Models/TradeApprovalModels.swift](Growin/Models/TradeApprovalModels.swift) already says a practice proposal never carries an account id. The UI must not reconstruct one.

### 1.8 Radius and chrome inventory (the four theme files)

| File:lines | Radius / chrome | Verdict |
| --- | --- | --- |
| `SovereignPrimitives.swift` 16–23 | `Rectangle`, 0 radius, 1 px border on line 23. No offset. | Keep the rectangle. |
| `SovereignPrimitives.swift` 42–50 | Card: 2 px offset on line 44, 1 px border on line 50 | Keep the rectangle. Drop the offset on the tier-3 sheet. |
| `SovereignPrimitives.swift` 64–70 | Button: 1 px border on line 68, 2 px press offset on line 69 | Section 1.5 cites this span. Drop the offset on the tier-3 sheet. |
| `SovereignSidebar.swift` 46 | 1 px border, no corner radius | 0 radius stays. |
| `ThemeComponents.swift` 91–108 | `cornerRadius` stored, clip is `Rectangle` | Delete the dead parameter when UX-1 touches this file. |
| `ThemeComponents.swift` 129–134 | shadow radius 20, hover scale 1.015 | Remove. |
| `ThemeComponents.swift` 186, 499–522, 650–661, 779–784, 834–835 | shadows and capsules on buttons, slide-to-confirm, confidence, badges, P&L | Capsules leave the money and halt surfaces. Line 834 is the P&L tint. Line 835 is `.clipShape(Capsule())`. |
| `ThemeComponents.swift` 46–86 | animated indigo mesh, blur 100–140 | Delete from any screen in the prompt pack. |
| `Color+Extension.swift` 53–76 | hex initializer | Keep. Point new tokens at it. Do not add a second hex helper. |

---

## 2. Short Stitch Prompt Pack

Four screens were not re-rendered. Each prompt is under 1,500 characters so a short Stitch call can finish. Paste the fenced text only. Do not append the strategy doc's Noto and Space Grotesk line.

Shared rejects, already inside each prompt: no neon mesh, no capsule, no account id, no HSM or TPM, chartreuse only if the screen is the halt sheet.

### 2.1 `wealth-goals-live`

Character count: 814.

```
Screen wealth-goals-live. Mac window, charcoal #121212, square corners. One mode chip at the top reads LIVE MICRO on saturated red #C4314B. Do not repeat LIVE or MICRO in the sidebar, title, or footer.

India pilot. One stage ceiling, ₹50,000, in the chip row and in the goal form. SF Pro for labels. SF Mono with tabular digits for figures. Group digits en_IN (₹50,000).

The chance figure is 47%, large, off-white #F5F5F7, high contrast on charcoal. Not grey, not red, not green.

Gap still short of the goal: a bar in muted rose #8C5A62, never stock red and never #C4314B. The amount shows a minus, for example −₹12,400. A surplus uses muted teal #3D7A72 and a plus.

No chartreuse on this screen. No mesh, blur, capsule, or shadow. No account id and no masked digits. No HSM, TPM, Neural Engine, or chip claim.
```

### 2.2 `escalation-tiers-alt-2`

Character count: 773.

```
Screen escalation-tiers-alt-2. Tier 3 halt. Mac window on charcoal #121212. An 8px solid red #C4314B edge around the whole window. Not 4px. Not a full-width red banner. The LIVE MICRO chip stays a separate thin chip and does not reuse this edge.

One compact sheet at the top. Square corners, 1px off-white border, about a third of the window tall. One sentence for the halt. This is not a signing sheet: no slide control, no Touch ID glyph.

The only chartreuse #DFFF00 control says Engage Mac halt. Other actions are off-white text buttons. Menu-bar glyph is a filled square stop, not a hazard triangle and not a P&L arrow.

If a cap is shown it is ₹50,000. SF Pro labels, SF Mono tabular figures, en_IN. No neon, capsule, blur, shadow, account id, or HSM/TPM/chip claim.
```

### 2.3 `today-evening`

Character count: 783.

```
Screen today-evening. India evening review. Charcoal #121212, square corners. One mode chip for the session mode (REPLAY unless the frame is a live session). Do not repeat that word in a footer or a PAPER ONLY strip.

Stage ceiling ₹50,000 in the chip row and in every headroom figure. Do not print ₹10,000 in one place and ₹50,000 in another.

Charges sit above the contract note. Each charge line says estimated until a contract note is attached. Do not present estimated brokerage, STT, GST, or stamp as billed.

Down figures: muted rose #8C5A62 and a minus. Up figures: muted teal #3D7A72 and a plus. Stock red only for a BREACH label. No chartreuse. Stale figures are zinc #71717A plus a short age chip. SF Pro, SF Mono tabular, en_IN. No account id, no HSM, TPM, or chip claim.
```

### 2.4 `desk-inbox-live-v2`

Character count: 735.

```
Screen desk-inbox-live-v2. Inbox before Prepare. Charcoal #121212, square corners. One mode chip: LIVE MICRO on red #C4314B. Do not repeat LIVE on rows or in the menu bar.

Every row is a pre-check. Evidence is still missing. Prepare is disabled. The state word is Pre-check, not Prepared. No row looks like an order already sent.

Stage ceiling ₹50,000 on the window and on every row cap. Do not mix in ₹10,000.

A row gap uses muted teal #3D7A72 with + or muted rose #8C5A62 with −. Not stock red and not the LIVE chip red. Menu bar, if shown, is a square and halt headroom, not a green profit figure. No Engage Mac halt button on this calm desk. No account id, no masked digits, no HSM, TPM, or chip claim. No neon mesh or capsules.
```

---

## 3. Phase UX-1 SwiftUI Token & Lint Acceptance Checklist

Copy this section into the UX-1 plan. A row is done only when the cited behavior is true in Swift, not when a Stitch frame looks right.

### Tokens

- [ ] `ModeBand.Kind` is exactly `research`, `shadow`, `liveMicro`, `practice`, `replay`, `unknown`. Display strings are RESEARCH, SHADOW, LIVE MICRO, PRACTICE, REPLAY, UNKNOWN. No PAPER kind. No separate LIVE kind.
- [ ] One `ModeBand` is mounted once per content window. A unit test or view inspection shows the display string is not also present in the sidebar, navigation title, or footer of that window.
- [ ] `PaperOperationsCopy.modeStrip`, the subtitle at line 265, and `chipLive` no longer render a second mode word. REPLAY lives only in the band.
- [ ] `PracticeApprovalCopy.banner` does not start with the word PRACTICE. The band carries it. The banner may still say Trading 212 demo and virtual funds.
- [ ] `Color.pnlUp` is `#3D7A72`. `Color.pnlDown` is `#8C5A62`. `Color.breach` is `#C4314B`. They are not aliases of `stitchNeonGreen`, `growinRed`, `Color.green`, or `Color.red`.
- [ ] `FinancialMetricView` and `TechnicalLedgerRow` use `pnlUp` and `pnlDown` only, with a leading `+` or `−` on both directions, `.monospacedDigit()`, and `en_IN` for rupee amounts.
- [ ] `brutalChartreuse` / `#DFFF00` appears on exactly one control, titled `Engage Mac halt`.
- [ ] `SovereignTheme.Fonts.notoSerif`, `spaceGrotesk`, and `monacoTechnical` are gone or unused. Prose uses `Font.system` design `.default`. Figures use design `.monospaced` and `.monospacedDigit()`.
- [ ] `EditorialTypography` no longer references Georgia or Monaco. `PremiumTypography` overline may stay `.monospaced` and must not set a custom face.
- [ ] `StageCeiling.inr` equals 50_000. Goal planner slider, inbox caps, and evening headroom format that value as `₹50,000`. The slider no longer tops out at 100_000.
- [ ] Sidebar no longer shows `ALPHA v1.30`, `MARKET: LONDON`, or `AGENT: JULES-01`.

### Tier 3 and menu bar

- [ ] Tier-3 container draws an 8 px `Color.breach` edge. A 4 px edge fails review. A full-width red bar behind the toolbar fails review.
- [ ] The tier-3 sheet is top-aligned, square, 1 px border, and does not embed `SlideToConfirm`.
- [ ] Menu bar glyph is `stop.fill` for a bound workspace. Label is halt headroom, not `Day's P&L` and not a `£` figure.
- [ ] `PortfolioSummaryObserver.menuBarLabel` is not a profit string. Green and red are gone from `GrowinApp` menu rows.
- [ ] Menu bar content switches with the front window's workspace. The `live-charts` AAPL scene does not publish India headroom.
- [ ] UNKNOWN is a dashed outline, in the band and in the menu bar, with no filled green or red.

### Lint

- [ ] `tests/backend/test_ux1_chrome_scan.py` implements the regexes in section 1.4.
- [ ] The scan fails if `Color.green`, `Color.red`, `growinRed`, `growinGreen`, or `stitchNeonGreen` remains under `Growin/`.
- [ ] The scan fails on `.custom("NotoSerif…")`, `SpaceGrotesk`, `Georgia`, and `Monaco`.
- [ ] The scan fails on HSM, TPM, Neural Engine, ANE, and masked-id patterns in views, theme, sidebar, and `GrowinApp.swift`, and does not flag `Growin/Security`.
- [ ] The scan fails when RESEARCH, SHADOW, LIVE MICRO, PRACTICE, REPLAY, or UNKNOWN appear in `Text` outside `ModeBand.swift`.
- [ ] Wire parsers that use `en_US_POSIX` still pass.

### Stitch

- [ ] The four prompts in section 2 are the only prompts sent for those screen ids.
- [ ] Each fenced prompt is under 1,500 characters. Section 2 counts are `len()` of the fence body with the markdown fence's wrapping newline removed: 814, 773, 783, 735.
- [ ] Rendered frames show 47% in off-white on wealth-goals, an 8 px red edge and a bordered top sheet on escalation, `estimated` above the contract note and a single ₹50,000 ceiling on today-evening, and disabled Prepare with the word Pre-check on desk-inbox.
- [ ] No frame shows a hazard-triangle menu glyph, a green profit menu label, a ₹10,000 ceiling beside ₹50,000, chartreuse on a non-halt control, or a masked account id.

### Out of scope for the implementation plan

- Do not delete the AAPL chart or the agent console in the token pass. Do stop them from sharing India halt chrome.
- Do not retune the −8% halt latch. The menu bar only displays room against the latch that already exists.
- Do not put hardware partition claims from `docs/mac_native_architecture.md` into the window.
- Do not enable a live order from a Stitch frame or from `Engage Mac halt` until the existing execution gates say the control is real. The label is the chrome lock. Wiring it is a later, reviewed change.
