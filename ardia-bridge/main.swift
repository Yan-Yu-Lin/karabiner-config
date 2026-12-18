import AppKit
import ApplicationServices
import Darwin

// This process never reads AXValue (the query), tab titles, or result text.
private let bundle = "com.ardia.browser"
private let leaseName = "dev.arthurlin.ArthurZhuyin.temporaryEnglish"
private let flag = "ardia-command-bar"
private let cli = "/opt/homebrew/bin/karabiner_cli"

private func attr(_ el: AXUIElement, _ name: String) -> CFTypeRef? {
    var value: CFTypeRef?
    guard AXUIElementCopyAttributeValue(el, name as CFString, &value) == .success else { return nil }
    return value
}
private func element(_ el: AXUIElement, _ name: String) -> AXUIElement? {
    guard let value = attr(el, name), CFGetTypeID(value) == AXUIElementGetTypeID() else { return nil }
    return (value as! AXUIElement)
}
private func role(_ el: AXUIElement) -> String { attr(el, "AXRole") as? String ?? "" }
private func children(_ el: AXUIElement) -> [AXUIElement] { attr(el, "AXChildren") as? [AXUIElement] ?? [] }

private enum Panel: String {
    case command = "Search or enter address"
    case tabs = "Search Tabs"
}

// GPUI also uses text fields in settings and in pages. Don't intercept them.
private func nativePanel(_ field: AXUIElement) -> Panel? {
    guard ["AXTextField", "AXComboBox", "AXSearchField"].contains(role(field)) else { return nil }
    var ancestor = field
    for _ in 0..<16 {
        guard let parent = element(ancestor, "AXParent") else { return nil }
        switch role(parent) {
        case "AXWindow":
            for key in ["AXTitle", "AXDescription", "AXPlaceholderValue"] {
                if let name = attr(field, key) as? String, let panel = Panel(rawValue: name) { return panel }
            }
            return nil
        case "AXGroup", "AXScrollArea", "AXToolbar", "AXSplitGroup": ancestor = parent
        default: return nil
        }
    }
    return nil
}

private func frame(_ el: AXUIElement) -> CGRect? {
    var origin = CGPoint.zero, size = CGSize.zero
    guard let p = attr(el, "AXPosition"), let s = attr(el, "AXSize"),
          CFGetTypeID(p) == AXValueGetTypeID(), CFGetTypeID(s) == AXValueGetTypeID(),
          AXValueGetValue(p as! AXValue, .cgPoint, &origin), AXValueGetValue(s as! AXValue, .cgSize, &size),
          size.width > 0, size.height > 0 else { return nil }
    return CGRect(origin: origin, size: size)
}

private func rowIndex(_ number: Int, _ bounds: CGRect, _ frames: [CGRect]) -> Int? {
    guard (1...9).contains(number) else { return nil }
    // Center must be visible: GPUI dispatches AXPress at the element center.
    let live = frames.indices.filter { i in
        let f = frames[i]
        return !f.isEmpty && bounds.contains(CGPoint(x: f.midX, y: f.midY))
    }.sorted { frames[$0].midY < frames[$1].midY }
    guard live.count >= number else { return nil }
    let index = live[number - 1]
    guard !live.contains(where: { $0 != index && abs(frames[$0].midY - frames[index].midY) < 1 }) else { return nil }
    return index
}

private func isResult(_ row: CGRect, under field: CGRect) -> Bool {
    // The virtual list may flatten into buttons. Exclude headings and sidebar controls.
    row.minY >= field.maxY - 4 && row.midY < field.maxY + 440 &&
        row.width >= field.width * 0.8 && row.width < field.width * 1.35 &&
        abs(row.midX - field.midX) < field.width * 0.15 && (24...54).contains(row.height)
}

private func canPress(_ el: AXUIElement) -> Bool {
    var actions: CFArray?
    return AXUIElementCopyActionNames(el, &actions) == .success &&
        (actions as? [String])?.contains(kAXPressAction as String) == true
}

// AXWindow is optional on AccessKit text inputs. Follow the parents already
// validated by nativePanel, and resolve rows within the closest panel first.
private func searchResult(_ field: AXUIElement, _ number: Int) -> AXUIElement? {
    guard let input = frame(field) else { print("tabs: field has no bounds"); return nil }
    var root = field
    var branch = [AXUIElement]()
    for _ in 0..<16 {
        guard let parent = element(root, "AXParent") else { break }
        branch.append(parent)
        root = parent
        if role(root) == "AXWindow" { break }
    }
    guard role(root) == "AXWindow", let window = frame(root) else { print("tabs: no window bounds"); return nil }
    var rows = [(element: AXUIElement, box: CGRect)]()
    var roles = [String:Int]()
    var visited = Set<AXUIElement>()
    var clipped = false
    func collect(_ el: AXUIElement, _ clip: CGRect, _ depth: Int) {
        guard visited.insert(el).inserted else { return }
        guard depth <= 12, visited.count <= 300 else { clipped = true; return }
        let r = role(el)
        roles[r, default: 0] += 1
        if ["AXWebArea", "AXToolbar", "AXTextField", "AXSearchField", "AXMenuBar", "AXStaticText", "AXScrollBar"].contains(r) { return }
        let box = frame(el)
        if let box, isResult(box, under: input), clip.contains(CGPoint(x: box.midX, y: box.midY)), canPress(el) {
            // A row may be an AXGroup, rather than an AXButton. Do not count
            // nested buttons twice or treat a heading as an actionable row.
            rows.append((el, box))
            return
        }
        let container = ["AXList", "AXScrollArea", "AXTable", "AXOutline"].contains(r)
        let viewport = container ? clip.intersection(box ?? clip) : clip
        guard !viewport.isEmpty else { return }
        if container {
            for key in ["AXVisibleRows", "AXRows", "AXVisibleChildren"] {
                guard let items = attr(el, key) as? [AXUIElement], !items.isEmpty else { continue }
                for item in items where !clipped { collect(item, viewport, depth + 1) }
                return
            }
        }
        for child in children(el) where !clipped { collect(child, viewport, depth + 1) }
    }
    for parent in branch {
        collect(parent, window, 0)
        if !rows.isEmpty || clipped { break }
    }
    guard !clipped, let i = rowIndex(number, window, rows.map(\.box)) else {
        let summary = roles.keys.sorted().map { "\($0):\(roles[$0]!)" }.joined(separator: ",")
        print("tabs: requested=\(number) pressable=\(rows.count) truncated=\(clipped) roles=\(summary)")
        return nil
    }
    return rows[i].element
}

private func target(_ field: AXUIElement, _ panel: Panel, _ number: Int) -> AXUIElement? {
    if panel == .tabs { return searchResult(field, number) }
    guard let parent = element(field, "AXParent") else { return nil }
    let lists = children(parent).filter { role($0) == "AXList" }
    guard lists.count == 1, let list = lists.first, let box = frame(list) else { return nil }
    let rows = children(list)
    let frames = rows.compactMap(frame)
    guard frames.count == rows.count, let index = rowIndex(number, box, frames), canPress(rows[index]) else { return nil }
    return rows[index]
}

private final class Bridge {
    var browser: NSRunningApplication?
    var app: AXUIElement?
    var observer: AXObserver?
    var active: Panel?
    var token: Int32 = 0
    var receivers: [Int32] = []
    let switches = DispatchQueue(label: "ArdiaBridge.karabiner")
    var lastTrust: Bool?
    var workspaceTokens = [NSObjectProtocol]()
    var pending: DispatchWorkItem?
    var leaseTimer: Timer?
    var signals = [DispatchSourceSignal]()

    func publish(_ enabled: Bool) {
        notify_set_state(token, enabled ? 1 : 0)
        notify_post(leaseName)
    }

    func setBar(_ panel: Panel?, force: Bool = false) {
        if active == panel && !force { return }
        let wasEnabled = active != nil
        active = panel
        let enabled = panel != nil
        if let panel { print(panel == .tabs ? "search tabs entered" : "bar entered") }
        if wasEnabled == enabled && !force { return }
        leaseTimer?.invalidate()
        leaseTimer = nil
        publish(enabled)
        if enabled {
            // ArthurZhuyin expires an orphaned lease after four seconds. Only renew
            // during a real search; a lost blur must never keep English latched.
            leaseTimer = Timer.scheduledTimer(withTimeInterval: 1.0, repeats: true) { [weak self] _ in
                guard let self else { return }
                self.scan()
                if self.active != nil { self.publish(true) }
            }
            leaseTimer?.tolerance = 0.15
        }
        switches.async {
            let task = Process()
            task.executableURL = URL(fileURLWithPath: cli)
            task.arguments = ["--set-variables", "{\"\(flag)\":\(enabled ? 1 : 0)}"]
            do {
                try task.run()
                task.waitUntilExit()
                if task.terminationStatus != 0 { print("Karabiner flag error", task.terminationStatus) }
            } catch { print("Karabiner CLI unavailable") }
        }
        if !enabled { print("bar released") }
    }

    func field() -> (AXUIElement, Panel)? {
        guard let app, browser?.isActive == true,
              let field = element(app, "AXFocusedUIElement"), let panel = nativePanel(field) else { return nil }
        return (field, panel)
    }

    func pick(_ number: Int) {
        guard let active, let (original, panel) = field(), panel == active,
              let row = target(original, panel, number),
              let (still, current) = field(), current == panel, CFEqual(original, still),
              let confirm = target(still, panel, number), CFEqual(row, confirm), browser?.isActive == true else {
            print("No verified visible result \(number)")
            scan()
            return
        }
        let error = AXUIElementPerformAction(row, kAXPressAction as CFString)
        print("result \(number) AXPress status \(error.rawValue)")
        schedule()
    }

    func detach() {
        pending?.cancel()
        if let observer { CFRunLoopRemoveSource(CFRunLoopGetMain(), AXObserverGetRunLoopSource(observer), .defaultMode) }
        observer = nil
        app = nil
        browser = nil
        setBar(nil)
    }

    func connect() {
        let trusted = AXIsProcessTrusted()
        if lastTrust != trusted { print(trusted ? "Accessibility ready" : "Waiting for ArdiaBridge Accessibility permission"); lastTrust = trusted }
        guard trusted, let browser = NSRunningApplication.runningApplications(withBundleIdentifier: bundle).first else { return }
        let app = AXUIElementCreateApplication(browser.processIdentifier)
        AXUIElementSetMessagingTimeout(app, 0.12)
        var result: AXObserver?
        guard AXObserverCreate(browser.processIdentifier, { _, _, name, ptr in
            guard let ptr else { return }
            let bridge = Unmanaged<Bridge>.fromOpaque(ptr).takeUnretainedValue()
            if name as String == "AXApplicationDeactivated" { bridge.setBar(nil); return }
            bridge.schedule()
        }, &result) == .success, let observer = result else { return }
        for event in ["AXFocusedUIElementChanged", "AXFocusedWindowChanged", "AXApplicationActivated", "AXApplicationDeactivated"] {
            let rc = AXObserverAddNotification(observer, app, event as CFString, Unmanaged.passUnretained(self).toOpaque())
            if rc != .success { print(event, rc.rawValue) }
            if event == "AXFocusedUIElementChanged" && rc != .success { return }
        }
        self.browser = browser
        self.app = app
        self.observer = observer
        CFRunLoopAddSource(CFRunLoopGetMain(), AXObserverGetRunLoopSource(observer), .defaultMode)
        print("observing Ardia")
    }

    func schedule() {
        pending?.cancel()
        let job = DispatchWorkItem { [weak self] in self?.scan() }
        pending = job
        DispatchQueue.main.asyncAfter(deadline: .now() + .milliseconds(12), execute: job)
    }

    func scan() {
        if browser?.isTerminated == true { detach() }
        if browser == nil { connect() }
        setBar(field()?.1)
    }

    func start() {
        guard notify_register_check(leaseName, &token) == NOTIFY_STATUS_OK else { exit(2) }
        setBar(nil, force: true)
        for digit in 1...9 {
            var t: Int32 = 0
            let rc = notify_register_dispatch("dev.arthurlin.ArdiaBridge.pick.\(digit)", &t, .main) { [weak self] _ in self?.pick(digit) }
            guard rc == NOTIFY_STATUS_OK else { exit(2) }
            receivers.append(t)
        }
        for sig in [SIGINT, SIGTERM] {
            signal(sig, SIG_IGN)
            let source = DispatchSource.makeSignalSource(signal: sig, queue: .main)
            source.setEventHandler { [weak self] in
                self?.detach()
                self?.switches.sync {}
                exit(0)
            }
            source.resume()
            signals.append(source)
        }
        let center = NSWorkspace.shared.notificationCenter
        for name in [NSWorkspace.didLaunchApplicationNotification, NSWorkspace.didTerminateApplicationNotification,
                     NSWorkspace.didActivateApplicationNotification, NSWorkspace.didDeactivateApplicationNotification,
                     NSWorkspace.didWakeNotification, NSWorkspace.willSleepNotification] {
            workspaceTokens.append(center.addObserver(forName: name, object: nil, queue: .main) { [weak self] note in
                guard let self else { return }
                if let changed = note.userInfo?[NSWorkspace.applicationUserInfoKey] as? NSRunningApplication,
                   changed.bundleIdentifier != bundle { return }
                switch note.name {
                case NSWorkspace.didTerminateApplicationNotification: self.detach()
                case NSWorkspace.didDeactivateApplicationNotification, NSWorkspace.willSleepNotification:
                    self.pending?.cancel()
                    self.setBar(nil)
                default: self.schedule()
                }
            })
        }
        scan()
    }
}

setbuf(stdout, nil)
if CommandLine.arguments.contains("--test-rows") {
    let bounds = CGRect(x: 0, y: 0, width: 200, height: 180)
    let rows = (-1...9).map { CGRect(x: 0, y: $0 * 20, width: 200, height: 20) }
    for n in 1...9 { precondition(rowIndex(n, bounds, rows) == n) }
    precondition(rowIndex(9, bounds, Array(rows.prefix(9))) == nil)
    precondition(rowIndex(1, bounds, []) == nil)
    precondition(rowIndex(1, bounds, [rows[1], rows[1]]) == nil)
    precondition(rowIndex(3, bounds, [rows[3], rows[1], rows[2]]) == 0)
    let field = CGRect(x: 100, y: 50, width: 500, height: 28)
    let tabRows = (0..<9).map { CGRect(x: 70, y: 100 + $0 * 36, width: 548, height: 36) }
    let panelBounds = CGRect(x: 65, y: 90, width: 560, height: 420)
    for n in 1...9 {
        precondition(isResult(tabRows[n-1], under: field))
        precondition(rowIndex(n, panelBounds, tabRows) == n-1)
    }
    // Start at row 3's top, not the center of row 2 (which is still selectable).
    let scrolled = CGRect(x: 65, y: 172, width: 560, height: 216)
    precondition(rowIndex(1, scrolled, tabRows) == 2)
    precondition(rowIndex(6, scrolled, tabRows) == 7)
    precondition(rowIndex(7, scrolled, tabRows) == nil)
    precondition(rowIndex(2, panelBounds, [tabRows[0], tabRows[2], tabRows[1]]) == 2)
    precondition(rowIndex(3, panelBounds, Array(tabRows.prefix(2))) == nil)
    precondition(!isResult(CGRect(x: 70, y: 90, width: 548, height: 16), under: field))
    precondition(!isResult(CGRect(x: 0, y: 100, width: 150, height: 36), under: field))
    precondition(Panel(rawValue: "Search Tabs") == .tabs && Panel(rawValue: "Search or enter address") == .command)
    precondition(Panel(rawValue: "Search Settings") == nil)
    print("Visible-row selection passed")
} else {
    let bridge = Bridge()
    bridge.start()
    withExtendedLifetime(bridge) { RunLoop.main.run() }
}
