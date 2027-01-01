"""UX-1 chrome lint: scan Growin Swift sources as text.

Section 1.4 and Section 3 of docs/UX-1-DESIGN-CONTRACT.md. The scan fails the
build when banned money colors, halt chartreuse, custom display faces, invented
hardware chrome, duplicated mode words, unsigned P&L, or non-en_IN display
money remain. Growin/Security and en_US_POSIX wire parsers stay out of scope.
Plant tests write the same violations into tmp_path trees so a silent regex
cannot go green.
"""

from __future__ import annotations

import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
APP = REPO / "Growin"

STOCK_FOREGROUND = re.compile(r"foreground(?:Style|Color)\(\s*\.(?:green|red)\b")
STOCK_COLOR = re.compile(
    r"Color\.(?:green|red|growinRed|growinGreen|stitchNeonGreen)\b"
)
SATURATED_ALIAS = re.compile(r"\b(?:growinRed|growinGreen|stitchNeonGreen)\b")
CHARTREUSE = re.compile(r'brutalChartreuse|Color\(hex:\s*"DFFF00"\)')
CHARTREUSE_TOKEN_DECL = re.compile(
    r"^\s*(?:public\s+|internal\s+|private\s+)?static\s+let\s+brutalChartreuse\s*="
)
NON_HALT_BLOCK_START = re.compile(
    r"^\s*(?:Button\(|Text\(|Image\(|Rectangle\(|Circle\(|RoundedRectangle\(|"
    r"Capsule\(|VStack\b|HStack\b|ZStack\b|struct\s+|func\s+|var\s+|let\s+)"
)
SIGNED_PREFIX = re.compile(r'(?:\?\s*"\+"\s*:\s*"−"|pnlSign)')
UNWRAPPED_DOT_FORMAT = re.compile(
    r'^\s*\)?[£$₹]?\s*\\\(\s*(?!abs\s*\()([A-Za-z_][A-Za-z0-9_.]*)\.formatted\('
)
UNWRAPPED_C_FORMAT = re.compile(
    r'^\s*\)?[£$₹]?\s*\\\(\s*String\(\s*format:\s*"[^"]*%[^"]*"\s*,\s*(?!abs\s*\()([A-Za-z_][A-Za-z0-9_.]*)\s*\)'
)
UNWRAPPED_C_FORMAT_SIGN = re.compile(
    r'String\(\s*format:[^)]*\?\s*"\+"\s*:\s*"−"\s*,\s*(?!abs\s*\()([A-Za-z_][A-Za-z0-9_.]*)\s*[,)]'
)
CUSTOM_FACE = re.compile(r'\.custom\(\s*"(?:NotoSerif|SpaceGrotesk|Georgia|Monaco)')
MASKED_ID = re.compile(r"[•*]{2,}\d{0,4}")
HARDWARE = re.compile(r"\b(?:HSM|TPM|Secure Enclave|Neural Engine|Apple Neural|ANE)\b")
MODE_TEXT = re.compile(
    r'Text\(\s*"[^"]*(?:RESEARCH|SHADOW|LIVE MICRO|PRACTICE|REPLAY|UNKNOWN)'
)
PAPER_ONLY = re.compile(r"PAPER ONLY")
CHIP_LIVE = re.compile(r'chipLive\s*=\s*"LIVE"|Text\(\s*"LIVE"\s*\)')
UNSIGNED_PNL = re.compile(r'\?\s*"\+"\s*:\s*""')
MONEY_FORMAT = re.compile(r"format:\s*\.(?:currency|number)\b")
RUPEE = re.compile(r"₹")


def _swift_files(root: Path) -> list[Path]:
    if root.is_file():
        return [root] if root.suffix == ".swift" else []
    if not root.exists():
        return []
    return sorted(p for p in root.rglob("*.swift") if p.is_file())


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _rel(path: Path, root: Path) -> str:
    try:
        return str(path.relative_to(root))
    except ValueError:
        return str(path)


def _is_security(path: Path, app_root: Path) -> bool:
    try:
        return "Security" in path.relative_to(app_root).parts
    except ValueError:
        return "Security" in path.parts


def scan_stock_colors(app_root: Path) -> list[str]:
    hits: list[str] = []
    for path in _swift_files(app_root):
        if _is_security(path, app_root):
            continue
        for i, line in enumerate(_read(path).splitlines(), 1):
            if STOCK_FOREGROUND.search(line) or STOCK_COLOR.search(line) or SATURATED_ALIAS.search(line):
                hits.append(f"{_rel(path, app_root)}:{i}:{line.strip()}")
    return hits


def _is_attached_to_halt_button(lines: list[str], line_idx: int) -> bool:
    """Return True only when line_idx is on the Engage Mac halt Button control."""
    if 'Button("Engage Mac halt")' in lines[line_idx]:
        return True
    for j in range(line_idx - 1, max(-1, line_idx - 13), -1):
        prev = lines[j]
        if not prev.strip():
            return False
        if 'Button("Engage Mac halt")' in prev:
            return True
        if NON_HALT_BLOCK_START.search(prev):
            return False
    return False


def scan_chartreuse(app_root: Path) -> list[str]:
    hits: list[str] = []
    halt_occurrences: list[str] = []
    for path in _swift_files(app_root):
        if _is_security(path, app_root):
            continue
        lines = _read(path).splitlines()
        rel = _rel(path, app_root)
        if path.name == "SovereignTheme.swift":
            for i, line in enumerate(lines, 1):
                if CHARTREUSE.search(line) and not CHARTREUSE_TOKEN_DECL.search(line):
                    hits.append(f"{rel}:{i}:chartreuse outside token declaration")
            continue
        for i, line in enumerate(lines):
            matches = list(CHARTREUSE.finditer(line))
            if not matches:
                continue
            for _ in matches:
                entry = f"{rel}:{i + 1}:{line.strip()}"
                if _is_attached_to_halt_button(lines, i):
                    halt_occurrences.append(entry)
                else:
                    hits.append(f"{entry} (not attached to Engage Mac halt control)")
    total_outside = len(halt_occurrences) + len(
        [h for h in hits if not h.startswith("SovereignTheme.swift:") and "SovereignTheme.swift:" not in h]
    )
    if len(halt_occurrences) != 1:
        hits.append(
            f"expected exactly one Engage Mac halt chartreuse control, found {len(halt_occurrences)}"
        )
    if total_outside > 1:
        hits.append(
            f"chartreuse allowed at most once outside SovereignTheme.swift, found {total_outside}"
        )
    return hits


def scan_signed_format(app_root: Path) -> list[str]:
    """Prepended +/- sign must wrap the formatted value in abs(...) to avoid −-x."""
    hits: list[str] = []
    for path in _swift_files(app_root):
        if _is_security(path, app_root):
            continue
        rel = _rel(path, app_root)
        text = _read(path)
        if path.name == "ModeBand.swift" and "func signedINR(" in text:
            match = re.search(r"func signedINR\(.*?\n\s*\}", text, re.S)
            if not match or "abs(" not in match.group(0):
                hits.append(f"{rel}: signedINR must wrap magnitude in abs(...)")
        for i, line in enumerate(text.splitlines(), 1):
            if UNWRAPPED_C_FORMAT_SIGN.search(line):
                hits.append(f"{rel}:{i}:unwrapped signed String(format:): {line.strip()}")
                continue
            for prefix_match in SIGNED_PREFIX.finditer(line):
                tail = line[prefix_match.end():]
                if UNWRAPPED_DOT_FORMAT.search(tail) or UNWRAPPED_C_FORMAT.search(tail):
                    hits.append(f"{rel}:{i}:prepended sign without abs(): {line.strip()}")
                    break
    return hits


def scan_custom_faces(app_root: Path) -> list[str]:
    hits: list[str] = []
    for path in _swift_files(app_root):
        if _is_security(path, app_root):
            continue
        for i, line in enumerate(_read(path).splitlines(), 1):
            if CUSTOM_FACE.search(line):
                hits.append(f"{_rel(path, app_root)}:{i}:{line.strip()}")
    return hits


def scan_tabular_digits(app_root: Path) -> list[str]:
    theme = app_root / "ThemeComponents.swift"
    if not theme.exists():
        return ["ThemeComponents.swift missing"]
    text = _read(theme)
    hits: list[str] = []
    for name in ("FinancialMetricView", "TechnicalLedgerRow"):
        match = re.search(rf"struct {name}\b.*?(?=\nstruct |\Z)", text, re.S)
        if not match:
            hits.append(f"{name} missing from ThemeComponents.swift")
            continue
        body = match.group(0)
        if ".monospacedDigit()" not in body:
            hits.append(f"{name} builds figure Text without .monospacedDigit()")
        for token in ("value", "change", "trend"):
            if f"Text({token})" in body or "Text(Self.signed" in body or f"let {token}" in body:
                if ".monospacedDigit()" not in body:
                    hits.append(f"{name} {token} lacks .monospacedDigit()")
    return hits


def scan_explicit_sign(app_root: Path) -> list[str]:
    hits: list[str] = []
    for path in _swift_files(app_root):
        if _is_security(path, app_root):
            continue
        for i, line in enumerate(_read(path).splitlines(), 1):
            if "menuBarLabel" in line and UNSIGNED_PNL.search(line):
                hits.append(f"{_rel(path, app_root)}:{i}:{line.strip()}")
            if "P&L" in line or "pnl" in line.lower() or "ppl" in line.lower():
                if UNSIGNED_PNL.search(line):
                    hits.append(f"{_rel(path, app_root)}:{i}:{line.strip()}")
    return hits


def scan_locale(app_root: Path) -> list[str]:
    hits: list[str] = []
    files: list[Path] = []
    views = app_root / "Views"
    files.extend(_swift_files(views))
    app_swift = app_root / "GrowinApp.swift"
    if app_swift.exists():
        files.append(app_swift)
    for path in files:
        for i, line in enumerate(_read(path).splitlines(), 1):
            if "en_US_POSIX" in line:
                continue
            if RUPEE.search(line) and "en_IN" not in line:
                hits.append(f"{_rel(path, app_root)}:{i}:{line.strip()}")
            if MONEY_FORMAT.search(line) and "dateTime" not in line and "en_IN" not in line:
                hits.append(f"{_rel(path, app_root)}:{i}:{line.strip()}")
    return hits


def scan_hardware_and_masks(app_root: Path) -> list[str]:
    hits: list[str] = []
    files: list[Path] = []
    for root in (
        app_root / "Views",
        app_root / "Core",
        app_root / "ThemeComponents.swift",
        app_root / "GrowinApp.swift",
    ):
        files.extend(_swift_files(root))
    for path in files:
        if _is_security(path, app_root):
            continue
        for i, line in enumerate(_read(path).splitlines(), 1):
            if MASKED_ID.search(line) or HARDWARE.search(line):
                hits.append(f"{_rel(path, app_root)}:{i}:{line.strip()}")
    return hits


def scan_mode_words(app_root: Path) -> list[str]:
    hits: list[str] = []
    for path in _swift_files(app_root):
        if _is_security(path, app_root):
            continue
        rel = _rel(path, app_root)
        text = _read(path)
        if path.name != "ModeBand.swift":
            for i, line in enumerate(text.splitlines(), 1):
                if MODE_TEXT.search(line):
                    hits.append(f"{rel}:{i}:{line.strip()}")
        if path.name == "PaperOperationsModels.swift" or "PaperOperationsCopy" in text:
            if PAPER_ONLY.search(text):
                hits.append(f"{rel}: PAPER ONLY remains")
            if re.search(r'chipLive\s*=\s*"LIVE"', text):
                hits.append(f"{rel}: chip LIVE remains")
        if path.name == "TradeApprovalModels.swift":
            if re.search(r'banner\s*=\s*"PRACTICE', text):
                hits.append(f"{rel}: practice banner still starts with PRACTICE")
    return hits


def scan_breach_scope(app_root: Path) -> list[str]:
    hits: list[str] = []
    for path in _swift_files(app_root):
        if _is_security(path, app_root):
            continue
        text = _read(path)
        if "Color.breach" not in text and ".breach" not in text:
            continue
        allowed = (
            path.name == "ModeBand.swift"
            or "Engage Mac halt" in text
            or "BREACH" in text
        )
        if not allowed:
            hits.append(f"{_rel(path, app_root)}: Color.breach outside ModeBand, tier-3, or BREACH label")
    return hits


def scan_headroom_fallback(app_root: Path) -> list[str]:
    """ModeBand must not invent a healthy 8.0% halt headroom reading."""
    path = app_root / "Core" / "ModeBand.swift"
    if not path.exists():
        return []
    hits: list[str] = []
    text = _read(path)
    if '"8.0"' in text:
        hits.append("Core/ModeBand.swift hardcodes \"8.0\" as a headroom fallback")
    if re.search(r"haltHeadroomPercent:\s*Double\s*=\s*8\.0", text):
        hits.append("Core/ModeBand.swift defaults haltHeadroomPercent to 8.0")
    return hits


def scan_posix_untouched(app_root: Path) -> list[str]:
    """Wire parsers may keep en_US_POSIX. The locale scan must ignore them."""
    hits: list[str] = []
    for rel in (
        Path("Models"),
        Path("Security"),
        Path("Services") / "DateUtils.swift",
    ):
        target = app_root / rel
        for path in _swift_files(target):
            # Presence of POSIX is allowed; this helper only records files.
            _ = path
    locale_hits = scan_locale(app_root)
    for hit in locale_hits:
        if "en_US_POSIX" in hit:
            hits.append(hit)
    return hits


def scan_all(app_root: Path) -> dict[str, list[str]]:
    return {
        "stock_colors": scan_stock_colors(app_root),
        "chartreuse": scan_chartreuse(app_root),
        "custom_faces": scan_custom_faces(app_root),
        "tabular": scan_tabular_digits(app_root),
        "sign": scan_explicit_sign(app_root),
        "signed_format": scan_signed_format(app_root),
        "locale": scan_locale(app_root),
        "hardware": scan_hardware_and_masks(app_root),
        "mode_words": scan_mode_words(app_root),
        "breach": scan_breach_scope(app_root),
        "posix": scan_posix_untouched(app_root),
        "headroom": scan_headroom_fallback(app_root),
    }


def _plant_tree(tmp_path: Path) -> Path:
    app = tmp_path / "Growin"
    (app / "Views").mkdir(parents=True)
    (app / "Core").mkdir(parents=True)
    (app / "Models").mkdir(parents=True)
    (app / "Services").mkdir(parents=True)
    (app / "Security").mkdir(parents=True)
    (app / "ThemeComponents.swift").write_text(
        "struct FinancialMetricView: View {\n"
        "    var body: some View { Text(value).monospacedDigit() }\n"
        "}\n"
        "struct TechnicalLedgerRow: View {\n"
        "    var body: some View { Text(trend).monospacedDigit() }\n"
        "}\n",
        encoding="utf-8",
    )
    (app / "GrowinApp.swift").write_text("// clean app\n", encoding="utf-8")
    (app / "Core" / "SovereignTheme.swift").write_text(
        'static let brutalChartreuse = Color(hex: "DFFF00")\n',
        encoding="utf-8",
    )
    (app / "Core" / "ModeBand.swift").write_text(
        'Button("Engage Mac halt") {}\n'
        ".background(Color.brutalChartreuse)\n"
        ".background(Color.breach)\n",
        encoding="utf-8",
    )
    (app / "Models" / "PaperOperationsModels.swift").write_text(
        'static let subtitle = "LOCAL INDIA/NSE"\n',
        encoding="utf-8",
    )
    (app / "Models" / "TradeApprovalModels.swift").write_text(
        'static let banner = "Trading 212 demo · virtual funds"\n',
        encoding="utf-8",
    )
    (app / "Models" / "RelayOrderReview.swift").write_text(
        'Locale(identifier: "en_US_POSIX")\n',
        encoding="utf-8",
    )
    (app / "Services" / "DateUtils.swift").write_text(
        'formatter.locale = Locale(identifier: "en_US_POSIX")\n',
        encoding="utf-8",
    )
    (app / "Security" / "SecureEnclaveApprovalSigner.swift").write_text(
        'return "Secure Enclave Touch ID approval is unavailable on this Mac."\n'
        "Color.green\n"
        ".custom(\"Monaco\", size: 12)\n",
        encoding="utf-8",
    )
    (app / "Views" / "Clean.swift").write_text(
        'Text(amount, format: .currency(code: "INR").locale(Locale(identifier: "en_IN")))\n',
        encoding="utf-8",
    )
    return app


def test_repo_chrome_scan_is_clean():
    findings = scan_all(APP)
    dirty = {k: v for k, v in findings.items() if v}
    assert dirty == {}, dirty


def test_stock_color_regex_catches_plant(tmp_path: Path):
    app = _plant_tree(tmp_path)
    (app / "Views" / "BadColor.swift").write_text(
        ".foregroundStyle(.red)\nColor.green\nColor.growinRed\n"
        "Color.growinGreen\nColor.stitchNeonGreen\n",
        encoding="utf-8",
    )
    hits = scan_stock_colors(app)
    assert hits, "stock color plant was not caught"
    assert scan_stock_colors(APP) == []


def test_stock_color_scan_ignores_security(tmp_path: Path):
    app = _plant_tree(tmp_path)
    assert scan_stock_colors(app) == []
    planted = (app / "Security" / "SecureEnclaveApprovalSigner.swift").read_text(encoding="utf-8")
    assert "Color.green" in planted


def test_chartreuse_regex_catches_plant(tmp_path: Path):
    app = _plant_tree(tmp_path)
    (app / "Views" / "Accent.swift").write_text(
        ".foregroundStyle(Color.brutalChartreuse)\n",
        encoding="utf-8",
    )
    hits = scan_chartreuse(app)
    assert any("Accent.swift" in h for h in hits)
    assert any("at most once" in h for h in hits)


def test_chartreuse_catches_second_button_same_file_as_halt(tmp_path: Path):
    app = _plant_tree(tmp_path)
    (app / "Core" / "ModeBand.swift").write_text(
        'Button("Engage Mac halt") {\n'
        "    onEngage()\n"
        "}\n"
        ".background(Color.brutalChartreuse)\n"
        "\n"
        'Button("Keep watching") {}\n'
        ".background(Color.brutalChartreuse)\n"
        ".background(Color.breach)\n",
        encoding="utf-8",
    )
    hits = scan_chartreuse(app)
    assert any("not attached to Engage Mac halt control" in h for h in hits), hits
    assert any("at most once" in h for h in hits), hits


def test_chartreuse_catches_wrong_button_same_file_as_halt(tmp_path: Path):
    app = _plant_tree(tmp_path)
    (app / "Core" / "ModeBand.swift").write_text(
        'Button("Engage Mac halt") {}\n'
        "\n"
        'Button("Keep watching") {}\n'
        ".background(Color.brutalChartreuse)\n"
        ".background(Color.breach)\n",
        encoding="utf-8",
    )
    hits = scan_chartreuse(app)
    assert any("not attached to Engage Mac halt control" in h for h in hits), hits
    assert any("expected exactly one Engage Mac halt" in h for h in hits), hits


def test_chartreuse_catches_misuse_in_sovereign_theme(tmp_path: Path):
    app = _plant_tree(tmp_path)
    (app / "Core" / "SovereignTheme.swift").write_text(
        'public static let brutalChartreuse = Color(hex: "DFFF00")\n'
        "func acidAccent() -> some View { self.foregroundStyle(Color.brutalChartreuse) }\n",
        encoding="utf-8",
    )
    hits = scan_chartreuse(app)
    assert any("SovereignTheme.swift:2" in h for h in hits), hits


def test_signed_format_catches_double_minus_plants(tmp_path: Path):
    app = _plant_tree(tmp_path)
    (app / "Views" / "BadSign.swift").write_text(
        'Text("\\(pnl >= 0 ? "+" : "−")£\\(pnl.formatted(.number.precision(.fractionLength(2))))")\n'
        'Text("\\(change >= 0 ? "+" : "−")\\(String(format: "%.2f", changeVal))")\n'
        'Text("(\\(pnlSign)£\\(pnl.formatted(.number.precision(.fractionLength(2)))))")\n'
        'Text(String(format: "%@%.2f%%", asset.change >= 0 ? "+" : "−", asset.change))\n',
        encoding="utf-8",
    )
    hits = scan_signed_format(app)
    assert len(hits) == 4, hits


def test_signed_format_allows_abs_wrapped_values(tmp_path: Path):
    app = _plant_tree(tmp_path)
    (app / "Views" / "GoodSign.swift").write_text(
        'Text("\\(pnl >= 0 ? "+" : "−")£\\(abs(pnl).formatted(.number.precision(.fractionLength(2))))")\n'
        'Text("\\(change >= 0 ? "+" : "−")\\(String(format: "%.2f", abs(changeVal)))")\n'
        'Text("(\\(pnlSign)£\\(abs(pnl).formatted(.number.precision(.fractionLength(2)))))")\n'
        'Text(String(format: "%@%.2f%%", asset.change >= 0 ? "+" : "−", abs(asset.change)))\n',
        encoding="utf-8",
    )
    assert scan_signed_format(app) == []
    assert scan_signed_format(APP) == []
    mode_band = (APP / "Core" / "ModeBand.swift").read_text(encoding="utf-8")
    assert "func signedINR(" in mode_band
    assert "abs(value)" in mode_band


def test_custom_face_regex_catches_plant(tmp_path: Path):
    app = _plant_tree(tmp_path)
    (app / "Views" / "Face.swift").write_text(
        '.font(.custom("Georgia", size: 24))\n'
        '.font(.custom("NotoSerif-Regular", size: 20))\n'
        '.font(.custom("SpaceGrotesk-Regular", size: 12))\n'
        '.font(.custom("Monaco", size: 10))\n',
        encoding="utf-8",
    )
    hits = scan_custom_faces(app)
    assert len(hits) == 4


def test_custom_face_scan_ignores_security(tmp_path: Path):
    app = _plant_tree(tmp_path)
    assert scan_custom_faces(app) == []


def test_tabular_digits_catches_missing_modifier(tmp_path: Path):
    app = _plant_tree(tmp_path)
    (app / "ThemeComponents.swift").write_text(
        "struct FinancialMetricView: View {\n"
        "    var body: some View { Text(value) }\n"
        "}\n"
        "struct TechnicalLedgerRow: View {\n"
        "    var body: some View { Text(trend) }\n"
        "}\n",
        encoding="utf-8",
    )
    hits = scan_tabular_digits(app)
    assert hits


def test_unsigned_pnl_catches_plant(tmp_path: Path):
    app = _plant_tree(tmp_path)
    (app / "GrowinApp.swift").write_text(
        'Text("Day\'s P&L: \\(pnl >= 0 ? "+" : "")£\\(pnl)")\n',
        encoding="utf-8",
    )
    hits = scan_explicit_sign(app)
    assert hits


def test_locale_catches_rupee_and_money_format(tmp_path: Path):
    app = _plant_tree(tmp_path)
    (app / "Views" / "Money.swift").write_text(
        'Text("₹50,000")\n'
        'Text(value, format: .currency(code: "INR"))\n',
        encoding="utf-8",
    )
    hits = scan_locale(app)
    assert len(hits) >= 2


def test_locale_ignores_posix_wire_parsers(tmp_path: Path):
    app = _plant_tree(tmp_path)
    (app / "Views" / "Wire.swift").write_text(
        'let posix = Locale(identifier: "en_US_POSIX")\n',
        encoding="utf-8",
    )
    assert scan_locale(app) == []
    assert scan_posix_untouched(app) == []
    # Real tree: DateUtils and Models keep POSIX and must not fail locale.
    assert scan_posix_untouched(APP) == []
    date_utils = (APP / "Services" / "DateUtils.swift").read_text(encoding="utf-8")
    assert "en_US_POSIX" in date_utils


def test_hardware_regex_catches_plant(tmp_path: Path):
    app = _plant_tree(tmp_path)
    (app / "Views" / "Chrome.swift").write_text(
        'Text("HSM ready")\nText("TPM")\nText("Neural Engine")\n'
        'Text("ANE")\nText("••••1234")\nText("Secure Enclave")\n',
        encoding="utf-8",
    )
    hits = scan_hardware_and_masks(app)
    assert len(hits) >= 5


def test_hardware_scan_ignores_security(tmp_path: Path):
    app = _plant_tree(tmp_path)
    assert scan_hardware_and_masks(app) == []
    real_security = APP / "Security" / "SecureEnclaveApprovalSigner.swift"
    assert "Secure Enclave" in real_security.read_text(encoding="utf-8")
    assert scan_hardware_and_masks(APP) == []


def test_mode_word_regex_catches_plant(tmp_path: Path):
    app = _plant_tree(tmp_path)
    (app / "Views" / "Dup.swift").write_text(
        'Text("RESEARCH")\nText("LIVE MICRO")\nText("PRACTICE")\n'
        'Text("REPLAY")\nText("UNKNOWN")\nText("SHADOW")\n',
        encoding="utf-8",
    )
    hits = scan_mode_words(app)
    assert len([h for h in hits if "Dup.swift" in h]) == 6


def test_paper_only_and_chip_live_catch_plant(tmp_path: Path):
    app = _plant_tree(tmp_path)
    (app / "Models" / "PaperOperationsModels.swift").write_text(
        'static let chipLive = "LIVE"\n'
        'static let modeStrip = "PAPER ONLY · LOCAL REPLAY · NO BROKER"\n',
        encoding="utf-8",
    )
    hits = scan_mode_words(app)
    assert any("PAPER ONLY" in h for h in hits)
    assert any("chip LIVE" in h for h in hits)


def test_practice_banner_leading_word_catches_plant(tmp_path: Path):
    app = _plant_tree(tmp_path)
    (app / "Models" / "TradeApprovalModels.swift").write_text(
        'static let banner = "PRACTICE · Trading 212 demo · virtual funds"\n',
        encoding="utf-8",
    )
    hits = scan_mode_words(app)
    assert any("PRACTICE" in h for h in hits)


def test_mode_words_allowed_inside_modeband(tmp_path: Path):
    app = _plant_tree(tmp_path)
    (app / "Core" / "ModeBand.swift").write_text(
        'Button("Engage Mac halt") {}\n'
        ".background(Color.brutalChartreuse)\n"
        'Text("LIVE MICRO")\n'
        ".background(Color.breach)\n",
        encoding="utf-8",
    )
    hits = scan_mode_words(app)
    assert not any("ModeBand.swift" in h for h in hits)


def test_headroom_fallback_catches_plant(tmp_path: Path):
    app = _plant_tree(tmp_path)
    (app / "Core" / "ModeBand.swift").write_text(
        'Button("Engage Mac halt") {}\n'
        ".background(Color.brutalChartreuse)\n"
        ".background(Color.breach)\n"
        "var haltHeadroomPercent: Double = 8.0\n"
        'let digits = formatter.string(from: NSNumber(value: haltHeadroomPercent)) ?? "8.0"\n',
        encoding="utf-8",
    )
    hits = scan_headroom_fallback(app)
    assert hits, "hardcoded 8.0 headroom plant was not caught"
    real = (APP / "Core" / "ModeBand.swift").read_text(encoding="utf-8")
    assert '"8.0"' not in real
    assert "var haltHeadroomPercent: Double? = nil" in real
    assert scan_headroom_fallback(APP) == []


def test_clean_plant_tree_passes(tmp_path: Path):
    app = _plant_tree(tmp_path)
    findings = scan_all(app)
    dirty = {k: v for k, v in findings.items() if v}
    assert dirty == {}, dirty
