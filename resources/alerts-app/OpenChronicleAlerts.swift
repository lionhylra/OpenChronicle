// OpenChronicle Alerts: posts one macOS notification under OpenChronicle's
// own name and icon, then quits.
//
//   open -n -g -a "OpenChronicle Alerts.app" --args "<title>" "<message>"
//
// Launched with no arguments (for example by double-clicking), it only asks
// for permission to send notifications, so the permission can be granted
// before the first real alert. OpenChronicle's alerts module launches it
// for every failure and recovery notification when it is installed.

import AppKit
import Foundation
import UserNotifications

final class Delegate: NSObject, UNUserNotificationCenterDelegate {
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

let arguments = Array(CommandLine.arguments.dropFirst())
let center = UNUserNotificationCenter.current()
let delegate = Delegate()
center.delegate = delegate

func finish(_ code: Int32) {
    // Give the notification server a moment to take the request before
    // the process goes away.
    DispatchQueue.main.asyncAfter(deadline: .now() + 1.0) { exit(code) }
}

center.requestAuthorization(options: [.alert, .sound]) { granted, error in
    if let error {
        FileHandle.standardError.write("authorization failed: \(error)\n".data(using: .utf8)!)
        finish(2)
        return
    }
    guard granted else {
        FileHandle.standardError.write("notifications are not allowed for OpenChronicle\n".data(using: .utf8)!)
        finish(1)
        return
    }
    guard let title = arguments.first else {
        finish(0)  // permission request only
        return
    }
    let content = UNMutableNotificationContent()
    content.title = title
    content.body = arguments.dropFirst().joined(separator: " ")
    content.sound = .default
    let request = UNNotificationRequest(identifier: UUID().uuidString, content: content, trigger: nil)
    center.add(request) { error in
        if let error {
            FileHandle.standardError.write("posting failed: \(error)\n".data(using: .utf8)!)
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
