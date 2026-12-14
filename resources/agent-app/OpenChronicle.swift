// OpenChronicle.app: the menu bar app that runs the OpenChronicle daemon.
//
// It has two modes.
//
//   openchronicle-agent
//       Shows a book-stack icon in the menu bar and runs
//       `openchronicle start --foreground` as a child process. The menu shows
//       whether the daemon is capturing and whether its models answer, and
//       has Start, Stop, Restart and Quit. Quit stops the daemon too.
//
//   openchronicle-agent --notify <title> <message>
//       Posts one macOS notification under OpenChronicle's name and icon,
//       then quits. The daemon's alerts module launches it this way with
//       `open -n -g -W -a OpenChronicle.app --args --notify ...`.
//
// Why the daemon is a child of this app: macOS attributes Accessibility and
// Screen Recording grants to a process tree's *responsible process*, which
// children inherit. The grant therefore lives on this app, and Python
// underneath can be upgraded freely. A daemon started any other way (a
// terminal, launchd running Python directly) does not get the grant, and its
// AX watcher is refused at start and never comes back.
//
// A grant is pinned to the app's code signature. Signed with a development
// certificate, the grant follows the certificate and survives a rebuild;
// signed ad hoc, it is pinned to this exact binary and a rebuild voids it.
//
// Every 15 seconds the app runs `openchronicle status --json --no-ping`,
// which reads only local files and the process list. The models are checked
// (`status --json`, one tiny LLM call per distinct model) only when the menu
// is opened, and at most once every 5 minutes.

import AppKit
import Foundation
import UserNotifications

// MARK: - Locations

let files = FileManager.default
let home = files.homeDirectoryForCurrentUser.path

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

func printError(_ text: String) {
    FileHandle.standardError.write("\(text)\n".data(using: .utf8)!)
}

// MARK: - Notify mode

final class NotificationDelegate: NSObject, UNUserNotificationCenterDelegate {
    // Show the banner even though this app is technically in the foreground
    // while it posts.
    func userNotificationCenter(
        _ center: UNUserNotificationCenter,
        willPresent notification: UNNotification,
        withCompletionHandler completionHandler: @escaping (UNNotificationPresentationOptions) -> Void
    ) {
        completionHandler([.banner, .list, .sound])
    }
}

let notificationDelegate = NotificationDelegate()

func runNotify(_ arguments: [String]) -> Never {
    let center = UNUserNotificationCenter.current()
    center.delegate = notificationDelegate

    func finish(_ code: Int32) {
        // Give the notification server a moment to take the request before
        // the process goes away.
        DispatchQueue.main.asyncAfter(deadline: .now() + 1.0) { exit(code) }
    }

    center.requestAuthorization(options: [.alert, .sound]) { granted, error in
        if let error {
            printError("authorization failed: \(error)")
            finish(2)
            return
        }
        guard granted else {
            printError("notifications are not allowed for OpenChronicle")
            finish(1)
            return
        }
        guard let title = arguments.first else {
            finish(0)
            return
        }
        let content = UNMutableNotificationContent()
        content.title = title
        content.body = arguments.dropFirst().joined(separator: " ")
        content.sound = .default
        let request = UNNotificationRequest(identifier: UUID().uuidString, content: content, trigger: nil)
        center.add(request) { error in
            if let error {
                printError("posting failed: \(error)")
                finish(3)
            } else {
                finish(0)
            }
        }
    }

    // Safety net: never linger if the notification server does not answer.
    DispatchQueue.main.asyncAfter(deadline: .now() + 30) { exit(4) }
    NSApplication.shared.setActivationPolicy(.accessory)
    NSApplication.shared.run()
    exit(0)
}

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

/// True while any daemon of this install is alive, ours or not. Matching the
/// CLI's full path keeps out unrelated processes that merely mention
/// "openchronicle start", such as a shell script that waits for one.
func anyDaemonProcess() -> Bool {
    runCommand("/usr/bin/pgrep", ["-f", "\(cli) start"]).status == 0
}

// MARK: - The daemon child

final class Daemon {
    private(set) var pid: pid_t = 0
    private var exitSource: DispatchSourceProcess?
    var onExit: ((Int32) -> Void)?

    var running: Bool { pid > 0 }

    /// Spawn `openchronicle start --foreground` as a child of this app.
    func start() -> String? {
        if running { return nil }
        var attr: posix_spawnattr_t?
        posix_spawnattr_init(&attr)
        defer { posix_spawnattr_destroy(&attr) }
        // Give the child default signal handling and an empty mask, whatever
        // this process has set up, so `openchronicle stop` can reach it.
        var defaults = sigset_t()
        sigemptyset(&defaults)
        for sig in [SIGTERM, SIGINT, SIGHUP] { sigaddset(&defaults, sig) }
        posix_spawnattr_setsigdefault(&attr, &defaults)
        var mask = sigset_t()
        sigemptyset(&mask)
        posix_spawnattr_setsigmask(&attr, &mask)
        posix_spawnattr_setflags(&attr, Int16(POSIX_SPAWN_SETSIGDEF | POSIX_SPAWN_SETSIGMASK))

        let argv: [UnsafeMutablePointer<CChar>?] = [strdup(cli), strdup("start"), strdup("--foreground"), nil]
        defer { argv.forEach { free($0) } }
        var child: pid_t = 0
        let rc = posix_spawn(&child, cli, nil, &attr, argv, environ)
        if rc != 0 {
            return "Could not start \(cli): \(String(cString: strerror(rc)))"
        }
        pid = child
        let source = DispatchSource.makeProcessSource(identifier: child, eventMask: .exit, queue: .main)
        source.setEventHandler { [weak self] in
            guard let self else { return }
            var status: Int32 = 0
            waitpid(child, &status, 0)
            self.exitSource?.cancel()
            self.exitSource = nil
            self.pid = 0
            self.onExit?(status)
        }
        exitSource = source
        source.resume()
        return nil
    }

    func terminate() {
        if running { kill(pid, SIGTERM) }
    }

    /// Wait for the child to exit without the main queue, which the exit
    /// source needs. Returns true once it has exited.
    func waitForExit(timeout: TimeInterval) -> Bool {
        guard running else { return true }
        let deadline = Date().addingTimeInterval(timeout)
        var status: Int32 = 0
        while Date() < deadline {
            if waitpid(pid, &status, WNOHANG) == pid {
                exitSource?.cancel()
                exitSource = nil
                pid = 0
                return true
            }
            Thread.sleep(forTimeInterval: 0.2)
        }
        return false
    }
}

// MARK: - App

final class AppController: NSObject, NSApplicationDelegate, NSMenuDelegate {
    let pollSeconds: TimeInterval = 15
    let modelCheckSeconds: TimeInterval = 5 * 60
    let stopTimeout: TimeInterval = 90

    let item = NSStatusBar.system.statusItem(withLength: NSStatusItem.squareLength)
    let menu = NSMenu()
    let daemon = Daemon()
    var status: Status?
    var statusError: String?
    var modelCheck: ModelCheck?
    var checkingModels = false
    var lastModelCheckStart: Date?
    var busy: String?  // "starting…", "stopping…" while an action runs
    var unexpectedExit: String?  // how the daemon failed when it stopped on its own
    var stopping = false
    var menuOpen = false
    let work = DispatchQueue(label: "openchronicle.app.work")
    var signalSources: [DispatchSourceSignal] = []

    func applicationDidFinishLaunching(_ notification: Notification) {
        menu.delegate = self
        menu.autoenablesItems = false
        item.menu = menu
        daemon.onExit = { [weak self] status in self?.daemonExited(status) }

        // launchctl stop and logout send SIGTERM: stop the daemon, then quit.
        for sig in [SIGTERM, SIGINT] {
            signal(sig, SIG_IGN)
            let source = DispatchSource.makeSignalSource(signal: sig, queue: .main)
            source.setEventHandler { NSApp.terminate(nil) }
            source.resume()
            signalSources.append(source)
        }

        // Ask once for notification permission, which the --notify mode uses.
        UNUserNotificationCenter.current().requestAuthorization(options: [.alert, .sound]) { _, _ in }

        updateIcon()
        rebuildMenu()
        if anyDaemonProcess() {
            refresh()  // a daemon is already running; show it rather than start a second one
        } else {
            perform("starting…") { self.startOnMain() }
        }
        let timer = Timer(timeInterval: pollSeconds, repeats: true) { [weak self] _ in self?.refresh() }
        RunLoop.main.add(timer, forMode: .common)
    }

    /// Stop the daemon before quitting, on the main thread.
    ///
    /// This blocks for as long as the daemon takes to exit (up to 90 s), with
    /// the menu unresponsive meanwhile. Waiting asynchronously would deadlock:
    /// after `.terminateLater` AppKit runs the main run loop in a mode that does
    /// not drain the main dispatch queue, so neither the reply nor any work
    /// queued on main would run.
    func applicationShouldTerminate(_ sender: NSApplication) -> NSApplication.TerminateReply {
        stopping = true
        if daemon.running {
            daemon.terminate()
            _ = daemon.waitForExit(timeout: stopTimeout)
        } else if anyDaemonProcess() {
            _ = runCommand(cli, ["stop"])
            let deadline = Date().addingTimeInterval(stopTimeout)
            while anyDaemonProcess() && Date() < deadline {
                Thread.sleep(forTimeInterval: 1)
            }
        }
        return .terminateNow
    }

    /// A daemon that exits on its own with a failure shows red until the next start.
    /// A clean exit (status 0, for example after `openchronicle stop`) does not.
    func daemonExited(_ status: Int32) {
        let signal = status & 0x7f
        let code = (status >> 8) & 0xff
        if busy == nil && !stopping && (signal != 0 || code != 0) {
            unexpectedExit = signal != 0 ? "killed by signal \(signal)" : "exit status \(code)"
        }
        updateIcon()
        refresh()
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
        if !s.daemon.running { return unexpectedExit != nil ? .error : .stopped }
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
        } else if let code = unexpectedExit, status?.daemon.running != true {
            title = "OpenChronicle: daemon stopped, \(code)"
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
                menu.addItem(info("Daemon: stopped", unexpectedExit != nil ? .systemRed : .systemGray))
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
        let quit = action("Quit OpenChronicle", #selector(quit), enabled: idle)
        quit.keyEquivalent = "q"
        menu.addItem(quit)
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

    /// Spawn the daemon on the main queue, where the child's exit is handled.
    func startOnMain() -> String? {
        var error: String?
        DispatchQueue.main.sync {
            self.unexpectedExit = nil
            error = self.daemon.start()
        }
        return error
    }

    /// Stop the daemon and wait up to 90 s for every daemon process to exit.
    /// A daemon finishing an LLM call can take a while, and a start issued
    /// before it has gone would find it still running.
    func stopDaemon() -> String? {
        var ours = false
        DispatchQueue.main.sync {
            ours = self.daemon.running
            self.daemon.terminate()
        }
        // A daemon started some other way is stopped through its pid file.
        let stop = ours ? nil : runCommand(cli, ["stop"])
        let deadline = Date().addingTimeInterval(stopTimeout)
        while Date() < deadline {
            if !anyDaemonProcess() { return nil }
            Thread.sleep(forTimeInterval: 1)
        }
        if let stop, stop.status != 0 {
            return "openchronicle stop failed: \(stop.stderr)"
        }
        return "The daemon is still running 90 seconds after it was asked to stop."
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
        perform("starting…") { self.startOnMain() }
    }

    @objc func stop() {
        perform("stopping…") { self.stopDaemon() }
    }

    @objc func restart() {
        perform("restarting…") { self.stopDaemon() ?? self.startOnMain() }
    }

    @objc func openLogs() {
        NSWorkspace.shared.open(URL(fileURLWithPath: "\(installRoot)/logs"))
    }

    @objc func quit() {
        NSApp.terminate(nil)
    }
}

// MARK: - Entry point

let arguments = Array(CommandLine.arguments.dropFirst())
if arguments.first == "--notify" {
    runNotify(Array(arguments.dropFirst()))
}

// One menu bar instance at a time. The lock is released when the process exits.
let lockPath = "\(installRoot)/OpenChronicle.lock"
// O_CLOEXEC keeps the daemon from inheriting the lock, which would block the
// next launch if this app were killed while the daemon kept running.
let lockFD = open(lockPath, O_CREAT | O_RDWR | O_CLOEXEC, 0o644)
if lockFD < 0 || flock(lockFD, LOCK_EX | LOCK_NB) != 0 {
    printError("OpenChronicle is already running")
    exit(0)
}

let app = NSApplication.shared
let controller = AppController()
app.delegate = controller
app.setActivationPolicy(.accessory)
app.run()
