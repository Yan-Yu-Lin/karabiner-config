#!/usr/bin/swift
// Observe the running browser only. Never fetch AXValue, post keys or press rows.
import AppKit
import ApplicationServices

func attr(_ el: AXUIElement, _ key: String) -> CFTypeRef? {
    var result: CFTypeRef?
    guard AXUIElementCopyAttributeValue(el, key as CFString, &result) == .success else { return nil }
    return result
}
func element(_ el: AXUIElement, _ key: String) -> AXUIElement? {
    guard let v = attr(el, key), CFGetTypeID(v) == AXUIElementGetTypeID() else { return nil }
    return (v as! AXUIElement)
}
func role(_ el: AXUIElement) -> String { attr(el, "AXRole") as? String ?? "unknown" }
func children(_ el: AXUIElement) -> [AXUIElement] { attr(el, "AXChildren") as? [AXUIElement] ?? [] }
func pressable(_ el: AXUIElement) -> Bool {
    var names: CFArray?
    return AXUIElementCopyActionNames(el, &names) == .success && (names as? [String])?.contains("AXPress") == true
}
func inPage(_ el: AXUIElement) -> Bool {
    var current = el
    for _ in 0..<24 {
        if role(current) == "AXWebArea" { return true }
        guard let parent = element(current, "AXParent") else { break }
        current = parent
    }
    return false
}
func fieldKind(_ el: AXUIElement) -> String {
    if inPage(el) { return "web" }
    let r = role(el)
    guard r == "AXTextField" || r == "AXComboBox" || r == "AXSearchField" else { return r }
    for key in ["AXTitle", "AXDescription", "AXPlaceholderValue"] {
        if let label = attr(el, key) as? String, label == "Search or enter address" { return "command-bar" }
    }
    return "other-field"
}
func rect(_ el: AXUIElement) -> CGRect? {
    var pt = CGPoint.zero
    var size = CGSize.zero
    guard let pos = attr(el, "AXPosition"), CFGetTypeID(pos) == AXValueGetTypeID(),
          let dim = attr(el, "AXSize"), CFGetTypeID(dim) == AXValueGetTypeID(),
          AXValueGetValue(pos as! AXValue, .cgPoint, &pt), AXValueGetValue(dim as! AXValue, .cgSize, &size),
          pt.x.isFinite, pt.y.isFinite, size.width > 0, size.height > 0 else { return nil }
    return CGRect(origin: pt, size: size)
}
func listStats(_ field: AXUIElement) -> String {
    var stats = [String]()
    let box = rect(field)
    var candidates: [(CGFloat, AXUIElement)] = []
    var budget = 160
    var path = [role(field)]
    var seen = Set<AXUIElement>()
    var roles = [String: Int]()
    func visit(_ el: AXUIElement, _ depth: Int) {
        guard depth < 12, budget > 0, seen.insert(el).inserted else { return }
        budget -= 1
        let r = role(el)
        roles[r, default: 0] += 1
        switch r {
        case "AXWebArea", "AXMenuBar", "AXTextField", "AXToolbar": return
        case "AXButton", "AXStaticText", "AXRow":
            if let box, let row = rect(el), row.minY >= box.maxY - 4, row.minY < box.maxY + 500,
               row.minX <= box.midX, row.maxX >= box.midX, row.width >= box.width * 0.55 {
                candidates.append((row.minY - box.maxY, el))
            }
            return
        case "AXList", "AXTable", "AXOutline":
            let rows = (attr(el, "AXRows") as? [AXUIElement]).flatMap { $0.isEmpty ? nil : $0 } ?? children(el)
            let actions = rows.prefix(9).map { pressable($0) ? "Y" : "-" }.joined()
            let selected = rows.firstIndex { attr($0, "AXSelected") as? Bool == true }.map { String($0 + 1) } ?? "?"
            stats.append("\(r) rows=\(rows.count) selected=\(selected) press=\(actions)")
        default:
            for child in children(el) where budget > 0 { visit(child, depth + 1) }
        }
    }
    var current = field
    for _ in 0..<12 {
        guard let parent = element(current, "AXParent") else { break }
        let r = role(parent)
        if r == "AXApplication" || r == "AXWebArea" { break }
        path.append(r)
        visit(parent, 0)
        if !stats.isEmpty || r == "AXWindow" { break }
        current = parent
    }
    let metadata = ["AXIdentifier", "AXTitle", "AXDescription", "AXPlaceholderValue"].filter { key in
        guard let value = attr(field, key) as? String else { return false }
        return !value.isEmpty
    }
    if !candidates.isEmpty {
        let rows = candidates.sorted { $0.0 < $1.0 }.prefix(9)
        let offsets = rows.map { String(Int($0.0.rounded())) }.joined(separator: ",")
        let actions = rows.map { pressable($0.1) ? "Y" : "-" }.joined()
        let selected = rows.map { (attr($0.1, "AXSelected") as? Bool) == true ? "Y" : "-" }.joined()
        stats.append("aligned=\(rows.count) dy=\(offsets) press=\(actions) selected=\(selected)")
    } else if box == nil { stats.append("no-geometry") }
    let summary = stats.isEmpty ? "no-list " + roles.keys.sorted().map { "\($0):\(roles[$0]!)" }.joined(separator: ",") : stats.joined(separator: "; ")
    return "path=\(path.joined(separator: "/")) fieldAttrs=\(metadata.joined(separator: ",")) \(summary)"
}

final class Probe {
    let browser: NSRunningApplication
    let app: AXUIElement
    var observer: AXObserver?
    var previous = ""
    var dirty = true
    var lastScan = 0.0
    let start = ProcessInfo.processInfo.systemUptime
    init(_ browser: NSRunningApplication) {
        self.browser = browser
        app = AXUIElementCreateApplication(browser.processIdentifier)
        AXUIElementSetMessagingTimeout(app, 0.15)
    }
    func scan(_ reason: String) {
        if browser.isTerminated { exit(0) }
        let now = ProcessInfo.processInfo.systemUptime
        let front = browser.isActive
        if reason == "timer" && !dirty && now - lastScan < (front ? 0.4 : 1.0) { return }
        lastScan = now
        dirty = false
        let field = element(app, "AXFocusedUIElement")
        let focus = field.map(fieldKind) ?? "none"
        var status = "front=\(front) focus=\(focus)"
        if front && (focus == "command-bar" || focus == "other-field"), let field {
            status += " " + listStats(field)
        }
        if previous != status {
            print(String(format: "%.2fs", now - start), reason, status)
            previous = status
        }
    }
    func run(_ seconds: Double) {
        let code = AXObserverCreate(browser.processIdentifier, { _, _, note, data in
            guard let data else { return }
            let p = Unmanaged<Probe>.fromOpaque(data).takeUnretainedValue()
            p.scan(note as String)
            p.dirty = true
        }, &observer)
        guard code == .success, let observer else { print("AXObserverCreate error", code.rawValue); exit(2) }
        for name in ["AXFocusedUIElementChanged", "AXFocusedWindowChanged", "AXApplicationActivated", "AXApplicationDeactivated"] {
            let result = AXObserverAddNotification(observer, app, name as CFString, Unmanaged.passUnretained(self).toOpaque())
            print(name, result.rawValue)
        }
        CFRunLoopAddSource(CFRunLoopGetMain(), AXObserverGetRunLoopSource(observer), .defaultMode)
        print("Ardia AX probe ready; seconds=\(seconds)")
        scan("initial")
        let timer = Timer.scheduledTimer(withTimeInterval: 0.12, repeats: true) { [weak self] _ in self?.scan("timer") }
        RunLoop.current.run(until: Date(timeIntervalSinceNow: seconds))
        timer.invalidate()
        CFRunLoopRemoveSource(CFRunLoopGetMain(), AXObserverGetRunLoopSource(observer), .defaultMode)
        print("Ardia AX probe stopped")
    }
}
setbuf(stdout, nil)
guard AXIsProcessTrusted() else { print("Accessibility permission unavailable; no prompt requested"); exit(2) }
guard let running = NSRunningApplication.runningApplications(withBundleIdentifier: "com.ardia.browser").first else { print("Ardia not running"); exit(2) }
let duration = CommandLine.arguments.dropFirst().first.flatMap(Double.init) ?? 120
Probe(running).run(min(300, max(1, duration)))
