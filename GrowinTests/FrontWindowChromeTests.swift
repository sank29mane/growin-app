import Foundation
import XCTest
@testable import Growin

@MainActor
final class FrontWindowChromeTests: XCTestCase {
    private final class OwnerToken {}

    func testClearIfOwnerResetsToUnboundAndClearsHeadroom() {
        let chrome = FrontWindowChrome()
        let windowA = OwnerToken()
        let ownerA = ObjectIdentifier(windowA)

        chrome.publish(
            owner: ownerA,
            workspace: .india,
            mode: .replay,
            publishesIndiaHaltHeadroom: true
        )
        chrome.haltHeadroomPercent = 4.2

        XCTAssertEqual(chrome.ownerWindowID, ownerA)
        XCTAssertTrue(chrome.isBound)
        XCTAssertEqual(chrome.menuBarGlyph, "stop.fill")
        XCTAssertEqual(chrome.menuBarLabel, "4.2%")

        chrome.clearIfOwner(owner: ownerA)

        XCTAssertNil(chrome.ownerWindowID)
        XCTAssertNil(chrome.workspace)
        XCTAssertEqual(chrome.mode, .unknown)
        XCTAssertFalse(chrome.publishesIndiaHaltHeadroom)
        XCTAssertNil(chrome.haltHeadroomPercent)
        XCTAssertFalse(chrome.isBound)
        XCTAssertEqual(chrome.menuBarGlyph, "square.dashed")
        XCTAssertEqual(chrome.menuBarLabel, "UNKNOWN")
    }

    func testResignThenBecomeTransitionsToNewOwner() {
        let chrome = FrontWindowChrome()
        let windowA = OwnerToken()
        let windowB = OwnerToken()
        let ownerA = ObjectIdentifier(windowA)
        let ownerB = ObjectIdentifier(windowB)

        chrome.publish(
            owner: ownerA,
            workspace: .india,
            mode: .replay,
            publishesIndiaHaltHeadroom: true
        )
        chrome.haltHeadroomPercent = 3.5

        chrome.clearIfOwner(owner: ownerA)
        chrome.publish(
            owner: ownerB,
            workspace: .uk,
            mode: .research,
            publishesIndiaHaltHeadroom: false
        )

        XCTAssertEqual(chrome.ownerWindowID, ownerB)
        XCTAssertEqual(chrome.workspace, .uk)
        XCTAssertEqual(chrome.mode, .research)
        XCTAssertFalse(chrome.publishesIndiaHaltHeadroom)
        XCTAssertNil(chrome.haltHeadroomPercent)
        XCTAssertEqual(chrome.menuBarGlyph, "stop.fill")
        XCTAssertEqual(chrome.menuBarLabel, "UNKNOWN")
    }

    func testBecomeThenResignOldOwnerIsNoOp() {
        let chrome = FrontWindowChrome()
        let windowA = OwnerToken()
        let windowB = OwnerToken()
        let ownerA = ObjectIdentifier(windowA)
        let ownerB = ObjectIdentifier(windowB)

        chrome.publish(
            owner: ownerA,
            workspace: .india,
            mode: .replay,
            publishesIndiaHaltHeadroom: true
        )
        chrome.publish(
            owner: ownerB,
            workspace: .uk,
            mode: .practice,
            publishesIndiaHaltHeadroom: false
        )

        chrome.clearIfOwner(owner: ownerA)

        XCTAssertEqual(chrome.ownerWindowID, ownerB)
        XCTAssertEqual(chrome.workspace, .uk)
        XCTAssertEqual(chrome.mode, .practice)
        XCTAssertTrue(chrome.isBound)
        XCTAssertEqual(chrome.menuBarGlyph, "stop.fill")
        XCTAssertEqual(chrome.menuBarLabel, "UNKNOWN")
    }
}
