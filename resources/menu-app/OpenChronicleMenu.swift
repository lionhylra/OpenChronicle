// OpenChronicle Menu: a menu bar icon that shows whether the daemon is
// capturing and whether its models answer, with Start, Stop and Restart.
//
// Every 15 seconds it runs `openchronicle status --json --no-ping`, which
// reads only local files and the process list. The models are checked
// (`status --json`, one tiny LLM call per distinct model) only when the menu
// is opened, and at most once every 5 minutes; in between, the menu shows the
// last result and how long ago it was taken.
//
// Start goes through launchd (`launchctl kickstart` of the daemon's
// LaunchAgent), never by spawning the daemon here. macOS grants
// Accessibility to the top of a process tree, so a daemon started as a child
// of this app would run without OpenChronicle.app's grant and capture blind.

import AppKit
import Foundation
import ServiceManagement

// MARK: - Status JSON

struct Status: Decodable {
    struct Daemon: Decodable {
        let running: Bool
        let pid: Int?
        let uptime: String
        let launcher: String?
    }
    struct Watcher: Decodable {
        let enabled: Bool
        let running: Bool
        let pid: Int?
    }
    struct Capture: Decodable {
        let paused: Bool
        let accessibility: String
        let last_capture_age_seconds: Int?
    }
    struct Health: Decodable {
        let label: String
        let level: String
    }
    struct Model: Decodable {
        let stage: String
        let model: String
        let route: String
        let ok: Bool
        let latency_ms: Int?
        let error: String?
    }
    struct Fallback: Decodable {
        let name: String
        let model: String
        let ok: Bool
        let detail: String
    }
    let daemon: Daemon
    let watcher: Watcher
    let capture: Capture
    let health: Health
    let models: [Model]?
    let fallbacks: [Fallback]?
}

struct ModelCheck {
    let models: [Status.Model]
    let fallbacks: [Status.Fallback]
    let at: Date
}

enum Level { case ok, warn, error, stopped }

// MARK: - Running commands

struct CommandResult {
    let status: Int32
    let stdout: Data
    let stderr: String
}

func runCommand(_ path: String, _ args: [String], captureStderr: Bool = true) -> CommandResult {
    let process = Process()
    process.executableURL = URL(fileURLWithPath: path)
    process.arguments = args
    let out = Pipe()
    let err = Pipe()
    process.standardOutput = out
    process.standardError = captureStderr ? err : FileHandle.nullDevice
    do {
        try process.run()
    } catch {
        return CommandResult(status: -1, stdout: Data(), stderr: "\(error)")
    }
    // Read stderr on another thread so neither pipe can fill up and stall the child.
    var errData = Data()
    let group = DispatchGroup()
    if captureStderr {
        group.enter()
        DispatchQueue.global().async {
            errData = err.fileHandleForReading.readDataToEndOfFile()
            group.leave()
        }
    }
    let outData = out.fileHandleForReading.readDataToEndOfFile()
    process.waitUntilExit()
    group.wait()
    return CommandResult(
        status: process.terminationStatus,
        stdout: outData,
        stderr: String(data: errData, encoding: .utf8) ?? ""
    )
}

// MARK: - Locations

let files = FileManager.default
let home = files.homeDirectoryForCurrentUser.path
let daemonLabel = "io.openchronicle.daemon"
let daemonPlist = "\(home)/Library/LaunchAgents/\(daemonLabel).plist"
let launchDomain = "gui/\(getuid())"

/// The install root: the folder holding this app when it has a venv beside
/// it, as `install.sh` lays it out, otherwise ~/.openchronicle.
let installRoot: String = {
    let beside = (Bundle.main.bundlePath as NSString).deletingLastPathComponent
    if files.isExecutableFile(atPath: "\(beside)/venv/bin/openchronicle") {
        return beside
    }
    return "\(home)/.openchronicle"
}()
let cli = "\(installRoot)/venv/bin/openchronicle"

// MARK: - App

final class MenuController: NSObject, NSMenuDelegate {
    let pollSeconds: TimeInterval = 15
    let modelCheckSeconds: TimeInterval = 5 * 60

    let item = NSStatusBar.system.statusItem(withLength: NSStatusItem.squareLength)
    let menu = NSMenu()
    var status: Status?
    var statusError: String?
    var modelCheck: ModelCheck?
    var checkingModels = false
    var lastModelCheckStart: Date?
    var busy: String?  // "Starting…", "Stopping…" while an action runs
    var menuOpen = false
    let work = DispatchQueue(label: "openchronicle.menu.work")

    override init() {
        super.init()
        menu.delegate = self
        menu.autoenablesItems = false
        item.menu = menu
        updateIcon()
        rebuildMenu()
        refresh()
        let timer = Timer(timeInterval: pollSeconds, repeats: true) { [weak self] _ in self?.refresh() }
        RunLoop.main.add(timer, forMode: .common)
    }

    // MARK: Status

    func refresh() {
        work.async {
            let result = runCommand(cli, ["status", "--json", "--no-ping"], captureStderr: false)
            let decoded = try? JSONDecoder().decode(Status.self, from: result.stdout)
            DispatchQueue.main.async {
                if let decoded {
                    self.status = decoded
                    self.statusError = nil
                } else {
                    self.status = nil
                    self.statusError = files.isExecutableFile(atPath: cli)
                        ? "openchronicle status failed (exit \(result.status))"
                        : "openchronicle not found at \(cli)"
                }
                self.updateIcon()
                if self.menuOpen { self.rebuildMenu() }
            }
        }
    }

    /// Check the models if the last check started at least 5 minutes ago.
    func checkModelsIfDue() {
        if checkingModels { return }
        if let started = lastModelCheckStart, Date().timeIntervalSince(started) < modelCheckSeconds { return }
        checkingModels = true
        lastModelCheckStart = Date()
        work.async {
            let result = runCommand(cli, ["status", "--json"], captureStderr: false)
            let decoded = try? JSONDecoder().decode(Status.self, from: result.stdout)
            DispatchQueue.main.async {
                self.checkingModels = false
                if let decoded {
                    self.status = decoded
                    self.modelCheck = ModelCheck(
                        models: decoded.models ?? [], fallbacks: decoded.fallbacks ?? [], at: Date()
                    )
                }
                self.updateIcon()
                if self.menuOpen { self.rebuildMenu() }
            }
        }
    }

    var modelsOK: Bool? {
        guard let check = modelCheck else { return nil }
        return check.models.allSatisfy(\.ok) && check.fallbacks.allSatisfy(\.ok)
    }

    var level: Level {
        guard let s = status else { return .error }
        if !s.daemon.running { return .stopped }
        switch s.health.level {
        case "error": return .error
        case "warn": return .warn
        default: break
        }
        if s.daemon.launcher == "other" { return .error }
        if s.capture.paused || modelsOK == false { return .warn }
        return .ok
    }

    // MARK: Icon

    func updateIcon() {
        guard let button = item.button else { return }
        let lvl = busy != nil ? Level.ok : level
        let symbol = lvl == .stopped ? "books.vertical" : "books.vertical.fill"
        let config = NSImage.SymbolConfiguration(pointSize: 14, weight: .regular)
        guard let base = NSImage(systemSymbolName: symbol, accessibilityDescription: "OpenChronicle")?
            .withSymbolConfiguration(config) else { return }
        button.appearsDisabled = lvl == .stopped
        let dot: NSColor? = switch lvl {
        case .warn: .systemOrange
        case .error: .systemRed
        default: nil
        }
        guard let dot else {
            base.isTemplate = true
            button.image = base
            return
        }
        let size = NSSize(width: base.size.width + 3, height: base.size.height)
        let image = NSImage(size: size, flipped: false) { rect in
            let book = NSImage(size: base.size, flipped: false) { r in
                base.draw(in: r)
                NSColor.labelColor.set()
                r.fill(using: .sourceAtop)
                return true
            }
            book.draw(in: NSRect(origin: .zero, size: base.size))
            let d: CGFloat = 7
            dot.setFill()
            NSBezierPath(ovalIn: NSRect(x: rect.maxX - d, y: 0, width: d, height: d)).fill()
            return true
        }
        image.isTemplate = false
        button.image = image
    }

    // MARK: Menu

    func menuWillOpen(_ menu: NSMenu) {
        menuOpen = true
        refresh()
        checkModelsIfDue()
        rebuildMenu()
    }

    func menuDidClose(_ menu: NSMenu) {
        menuOpen = false
    }

    // Status rows are custom views: macOS greys out the title of a disabled
    // item whatever its colour, and an enabled item would highlight on hover.
    static let dotLeading: CGFloat = 26
    static let textLeading: CGFloat = 43
    static let rowHeight: CGFloat = 22

    func row(_ text: String, dot: NSColor?, bold: Bool = false, leading: CGFloat = textLeading) -> NSMenuItem {
        let font = bold ? NSFont.boldSystemFont(ofSize: NSFont.systemFontSize) : NSFont.menuFont(ofSize: 0)
        let label = NSTextField(labelWithString: text)
        label.font = font
        label.textColor = .labelColor
        label.sizeToFit()
        let width = leading + label.frame.width + 20
        let view = NSView(frame: NSRect(x: 0, y: 0, width: width, height: Self.rowHeight))
        label.frame.origin = NSPoint(x: leading, y: (Self.rowHeight - label.frame.height) / 2)
        view.addSubview(label)
        if let dot, let img = NSImage(systemSymbolName: "circle.fill", accessibilityDescription: nil)?
            .withSymbolConfiguration(.init(pointSize: 8, weight: .regular).applying(.init(paletteColors: [dot]))) {
            let size = img.size
            let imageView = NSImageView(image: img)
            imageView.frame = NSRect(
                x: Self.dotLeading, y: (Self.rowHeight - size.height) / 2, width: size.width, height: size.height
            )
            view.addSubview(imageView)
        }
        let mi = NSMenuItem(title: text, action: nil, keyEquivalent: "")
        mi.view = view
        return mi
    }

    func info(_ text: String, _ color: NSColor? = nil) -> NSMenuItem {
        row(text, dot: color)
    }

    func action(_ title: String, _ selector: Selector, enabled: Bool) -> NSMenuItem {
        let mi = NSMenuItem(title: title, action: selector, keyEquivalent: "")
        mi.target = self
        mi.isEnabled = enabled
        return mi
    }

    func color(_ ok: Bool) -> NSColor { ok ? .systemGreen : .systemRed }

    func ago(_ seconds: Int) -> String {
        if seconds < 60 { return "\(seconds) s ago" }
        if seconds < 3600 { return "\(seconds / 60) min ago" }
        return "\(seconds / 3600) h ago"
    }

    func shortModel(_ model: String) -> String {
        model.split(separator: "/").last.map(String.init) ?? model
    }

    func rebuildMenu() {
        menu.removeAllItems()
        let title: String
        if let busy {
            title = "OpenChronicle: \(busy)"
        } else if let s = status {
            title = "OpenChronicle: \(s.health.label)"
        } else {
            title = "OpenChronicle: \(statusError ?? "checking…")"
        }
        menu.addItem(row(title, dot: nil, bold: true, leading: Self.dotLeading))
        menu.addItem(.separator())

        if let s = status {
            if s.daemon.running {
                menu.addItem(info("Daemon: running, pid \(s.daemon.pid ?? 0), up \(s.daemon.uptime)", .systemGreen))
                switch s.daemon.launcher {
                case "app":
                    menu.addItem(info("Started by OpenChronicle.app", .systemGreen))
                case "other":
                    menu.addItem(info("Not started by OpenChronicle.app: no Accessibility, use Restart", .systemRed))
                default:
                    break
                }
                if !s.watcher.enabled {
                    menu.addItem(info("AX watcher: off in the config", .systemGray))
                } else if s.watcher.running {
                    menu.addItem(info("AX watcher: running, pid \(s.watcher.pid ?? 0)", .systemGreen))
                } else {
                    menu.addItem(info("AX watcher: not running, only heartbeat captures", .systemRed))
                }
                let captureText: String
                if s.capture.paused {
                    captureText = "Capture: paused"
                } else if let age = s.capture.last_capture_age_seconds {
                    captureText = "Capture: last one \(ago(age))"
                } else {
                    captureText = "Capture: none yet"
                }
                let fresh = (s.capture.last_capture_age_seconds ?? Int.max) < 300 && !s.capture.paused
                menu.addItem(info(captureText, fresh ? .systemGreen : .systemOrange))
                let ax = s.capture.accessibility
                menu.addItem(info(
                    "Accessibility data: \(ax == "ok" ? "ok" : ax == "blind" ? "missing from recent captures" : "unknown")",
                    ax == "ok" ? .systemGreen : ax == "blind" ? .systemRed : .systemGray
                ))
            } else {
                menu.addItem(info("Daemon: stopped", .systemGray))
            }
        }

        menu.addItem(.separator())
        addModelItems()

        menu.addItem(.separator())
        let running = status?.daemon.running ?? false
        let idle = busy == nil
        menu.addItem(action("Start", #selector(start), enabled: idle && status != nil && !running))
        menu.addItem(action("Stop", #selector(stop), enabled: idle && running))
        menu.addItem(action("Restart", #selector(restart), enabled: idle && running))

        menu.addItem(.separator())
        menu.addItem(action("Open Logs Folder", #selector(openLogs), enabled: true))
        let login = action("Open Menu at Login", #selector(toggleLogin), enabled: true)
        login.state = SMAppService.mainApp.status == .enabled ? .on : .off
        menu.addItem(login)
        menu.addItem(action("Quit OpenChronicle Menu", #selector(quit), enabled: true))
    }

    func addModelItems() {
        guard let check = modelCheck else {
            menu.addItem(info(checkingModels ? "Models: checking…" : "Models: not checked yet"))
            return
        }
        let age = Int(Date().timeIntervalSince(check.at))
        let suffix = checkingModels ? "checking again…" : "checked \(ago(age))"
        let allOK = modelsOK ?? false
        menu.addItem(info("Models: \(allOK ? "all connected" : "not all connected") (\(suffix))"))

        // One line per distinct model, listing the stages that use it.
        var order: [String] = []
        var groups: [String: [Status.Model]] = [:]
        for m in check.models {
            if groups[m.model] == nil { order.append(m.model) }
            groups[m.model, default: []].append(m)
        }
        for model in order {
            let members = groups[model]!
            let first = members[0]
            let stages = members.map(\.stage).joined(separator: ", ")
            let result = first.ok ? (first.latency_ms.map { "\($0) ms" } ?? "ok") : (first.error ?? "failed")
            menu.addItem(info("\(stages): \(shortModel(model)) via \(first.route), \(result)", color(first.ok)))
        }
        for fb in check.fallbacks {
            menu.addItem(info("Fallback \(fb.name): \(shortModel(fb.model)), \(fb.detail)", color(fb.ok)))
        }
    }

    // MARK: Actions

    func setBusy(_ text: String?) {
        busy = text
        updateIcon()
        rebuildMenu()
    }

    func showError(_ message: String) {
        let alert = NSAlert()
        alert.messageText = "OpenChronicle"
        alert.informativeText = message
        NSApp.activate(ignoringOtherApps: true)
        alert.runModal()
    }

    /// Ask launchd to start the daemon's LaunchAgent, loading it first if needed.
    func startDaemon() -> String? {
        let kick = runCommand("/bin/launchctl", ["kickstart", "\(launchDomain)/\(daemonLabel)"])
        if kick.status == 0 { return nil }
        guard files.fileExists(atPath: daemonPlist) else {
            return "There is no LaunchAgent \(daemonLabel). Create \(daemonPlist) as described in docs/troubleshooting.md under \"Running at login\"."
        }
        // Not loaded (for example after `launchctl bootout`): load it, and RunAtLoad starts it.
        let boot = runCommand("/bin/launchctl", ["bootstrap", launchDomain, daemonPlist])
        if boot.status == 0 { return nil }
        return "launchctl could not start \(daemonLabel): \(kick.stderr) \(boot.stderr)"
    }

    /// Send the daemon SIGTERM and wait up to 90 s for every daemon process to exit.
    /// A daemon finishing an LLM call can take a while; a start issued before it
    /// has gone does nothing.
    func stopDaemon() -> String? {
        let stop = runCommand(cli, ["stop"])
        let deadline = Date().addingTimeInterval(90)
        while Date() < deadline {
            let left = runCommand("/usr/bin/pgrep", ["-f", "openchronicle start"])
            if left.status != 0 { return nil }
            Thread.sleep(forTimeInterval: 1)
        }
        return stop.status == 0
            ? "The daemon is still running 90 seconds after it was asked to stop."
            : "openchronicle stop failed: \(stop.stderr)"
    }

    func perform(_ label: String, _ body: @escaping () -> String?) {
        setBusy(label)
        work.async {
            let error = body()
            // Give the daemon a moment to write its pid file and start the watcher.
            Thread.sleep(forTimeInterval: 3)
            DispatchQueue.main.async {
                self.setBusy(nil)
                self.refresh()
                if let error { self.showError(error) }
            }
        }
    }

    @objc func start() {
        perform("starting…") { self.startDaemon() }
    }

    @objc func stop() {
        perform("stopping…") { self.stopDaemon() }
    }

    @objc func restart() {
        perform("restarting…") { self.stopDaemon() ?? self.startDaemon() }
    }

    @objc func openLogs() {
        NSWorkspace.shared.open(URL(fileURLWithPath: "\(installRoot)/logs"))
    }

    @objc func toggleLogin() {
        do {
            if SMAppService.mainApp.status == .enabled {
                try SMAppService.mainApp.unregister()
            } else {
                try SMAppService.mainApp.register()
            }
        } catch {
            showError("Could not change Open at Login: \(error.localizedDescription)")
        }
        rebuildMenu()
    }

    @objc func quit() {
        NSApp.terminate(nil)
    }
}

let app = NSApplication.shared
app.setActivationPolicy(.accessory)
let controller = MenuController()
app.run()
