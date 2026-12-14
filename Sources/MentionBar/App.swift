import AppKit
import Combine
import SwiftUI
import UserNotifications

@main
enum MentionBarApp {
    @MainActor static func main() {
        let app = NSApplication.shared
        let delegate = AppDelegate()
        app.delegate = delegate
        app.setActivationPolicy(.accessory)
        withExtendedLifetime(delegate) { app.run() }
    }
}

@MainActor
final class AppDelegate: NSObject, NSApplicationDelegate, UNUserNotificationCenterDelegate, NSWindowDelegate {
    private let model = Monitor()
    private var item: NSStatusItem!
    private var inboxWindow: NSWindow?
    private var connectionsWindow: NSWindow?
    private var explainerWindows: [URL: NSWindow] = [:]
    private var gradeWindows: [String: NSWindow] = [:]
    private var observation: AnyCancellable?

    func applicationWillFinishLaunching(_ notification: Notification) {
        let center = UNUserNotificationCenter.current()
        center.delegate = self
        center.setNotificationCategories(MentionNotificationAction.categories)
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        item = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
        item.button?.target = self
        item.button?.action = #selector(showInbox)
        setUpMenu()
        model.presentConnections = { [weak self] in self?.openConnections() }
        model.presentInbox = { [weak self] in self?.showInbox() }
        model.presentExplainer = { [weak self] row in self?.openExplainer(row) }
        model.presentGrades = { [weak self] row, review, dimension in self?.openGrades(row, review, dimension) }
        observation = model.objectWillChange.sink { [weak self] _ in
            DispatchQueue.main.async { self?.updateItem() }
        }
        updateItem()
        model.start()
        if CommandLine.arguments.contains("--connect-gmail") {
            openGmailSetup()
        } else if let flag = CommandLine.arguments.firstIndex(of: "--explain-pr"),
                  CommandLine.arguments.indices.contains(flag + 1),
                  let row = model.rows.first(where: {
                      PRExplainerLibrary.pullRequest($0)?.absoluteString.lowercased() == CommandLine.arguments[flag + 1].lowercased()
                  }) {
            openExplainer(row)
        } else if connectionsWindow == nil && !Self.launchedAtLogin
                    && notification.userInfo?[NSApplication.launchUserNotificationUserInfoKey] == nil {
            showInbox()
        }
    }

    func applicationWillTerminate(_ notification: Notification) { model.explainers.stop() }

    private func openGmailSetup() {
        openConnections()
        model.gmailSetupPresented = true
    }

    func application(_ sender: NSApplication, openFiles filenames: [String]) {
        guard filenames.count == 1, let file = filenames.first, file.lowercased().hasSuffix(".json") else {
            sender.reply(toOpenOrPrint: .failure)
            return
        }
        openGmailSetup()
        model.connectGmail(clientFile: URL(fileURLWithPath: file))
        sender.reply(toOpenOrPrint: .success)
    }

    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows flag: Bool) -> Bool {
        showInbox()
        return true
    }

    private func updateItem() {
        guard let button = item.button else { return }
        let count = model.unreadIDs.count
        let issue = model.states.values.contains { $0.kind == .needsAttention } || model.storageError != nil
        let image = NSImage(systemSymbolName: issue && count == 0 ? "at.badge.minus" : "at",
                            accessibilityDescription: "Mentions") ?? NSImage(systemSymbolName: "at", accessibilityDescription: "Mentions")
        image?.isTemplate = true
        button.image = image
        button.imagePosition = .imageLeading
        button.title = count == 0 ? "" : (count > 99 ? " 99+" : " \(count)")
        button.toolTip = model.storageError ?? "MentionBar · \(count) unread\(issue ? " · Connection needs attention" : "")"
        button.setAccessibilityLabel(button.toolTip)
    }

    private static var launchedAtLogin: Bool {
        let event = NSAppleEventManager.shared().currentAppleEvent
        return event?.paramDescriptor(forKeyword: AEKeyword(keyAEPropData))?.enumCodeValue == OSType(keyAELaunchedAsLogInItem)
            || event?.paramDescriptor(forKeyword: AEKeyword(keyAELaunchedAsLogInItem))?.booleanValue == true
    }

    @objc private func showInbox() {
        if inboxWindow == nil {
            inboxWindow = makeWindow("MentionBar Inbox", view: InboxView(model: model),
                                     size: NSSize(width: 840, height: 600),
                                     minimum: NSSize(width: 640, height: 400), frameName: "MentionBarInbox")
        }
        present(inboxWindow)
    }

    private func openExplainer(_ row: Mention) {
        guard let url = PRExplainerLibrary.pullRequest(row) else { return }
        if let existing = explainerWindows[url] { present(existing); return }
        let screen = inboxWindow?.screen ?? NSScreen.main
        let visible = screen?.visibleFrame ?? NSRect(x: 0, y: 0, width: 1280, height: 800)
        let size = NSSize(width: min(1150, visible.width * 0.87), height: min(920, visible.height * 0.86))
        let style: NSWindow.StyleMask = [.titled, .closable, .miniaturizable, .resizable]
        let window = NSWindow(contentRect: NSRect(origin: .zero, size: size), styleMask: style,
                              backing: .buffered, defer: false, screen: screen)
        let path = url.pathComponents
        window.title = "Private explainer · " + path[2] + " #" + path[4]
        window.isReleasedWhenClosed = false
        window.delegate = self
        window.collectionBehavior.insert(.fullScreenPrimary)
        window.contentViewController = NSHostingController(rootView:
            PRExplainerReader(url: url, revision: row.activity?.reviewRevision, close: { [weak window] in window?.close() }))
        window.contentMinSize = NSSize(width: min(560, visible.width * 0.85), height: min(420, visible.height * 0.8))
        window.setContentSize(size)
        window.setFrameOrigin(NSPoint(x: visible.midX - window.frame.width/2, y: visible.midY - window.frame.height/2))
        window.setFrameAutosaveName("MentionBarExplainer-" + path[1...4].joined(separator: "-"))
        explainerWindows[url] = window
        present(window)
    }

    private func openGrades(_ row: Mention, _ review: PRReviewGradeSummary, _ dimension: String) {
        guard [model.drafts.grades(for: row), model.drafts.gradeHistory(for: row)]
            .contains(where: { $0?.requestID == review.requestID }) else { return }
        let reader = PRGradeReader(summary: review, dimension: dimension, drafts: model.drafts)
        if let existing = gradeWindows[review.requestID] {
            existing.contentViewController = NSHostingController(rootView: reader)
            present(existing)
            return
        }
        let visible = (inboxWindow?.screen ?? NSScreen.main)?.visibleFrame.size ?? NSSize(width: 1280, height: 800)
        let size = NSSize(width: min(1060, visible.width * 0.87), height: min(850, visible.height * 0.86))
        let parts = review.url.pathComponents
        let window = makeWindow("Review grades · " + parts[2] + " #" + parts[4], view: reader, size: size,
                                minimum: NSSize(width: min(560, size.width), height: min(400, size.height)),
                                frameName: "MentionBarReviewGrades")
        window.delegate = self
        window.collectionBehavior.insert(.fullScreenPrimary)
        gradeWindows[review.requestID] = window
        present(window)
    }

    func windowWillClose(_ notification: Notification) {
        guard let closed = notification.object as? NSWindow else { return }
        explainerWindows = explainerWindows.filter { $0.value !== closed }
        gradeWindows = gradeWindows.filter { $0.value !== closed }
    }

    @objc private func openConnections() {
        if connectionsWindow == nil {
            connectionsWindow = makeWindow("MentionBar Connections", view: ConnectionsView(model: model),
                                           size: NSSize(width: 510, height: 640),
                                           minimum: NSSize(width: 490, height: 540), frameName: "MentionBarConnections")
        }
        present(connectionsWindow)
    }

    private func makeWindow<Content: View>(_ title: String, view: Content, size: NSSize,
                                           minimum: NSSize, frameName: String) -> NSWindow {
        let window = NSWindow(contentRect: NSRect(origin: .zero, size: size),
                              styleMask: [.titled, .closable, .resizable, .miniaturizable],
                              backing: .buffered, defer: false)
        window.title = title
        window.isReleasedWhenClosed = false
        window.contentViewController = NSHostingController(rootView: view)
        window.setContentSize(size)
        window.contentMinSize = minimum
        window.center()
        window.setFrameAutosaveName(frameName)
        return window
    }

    private func present(_ window: NSWindow?) {
        guard let window else { return }
        NSApp.setActivationPolicy(.regular)
        if window.isMiniaturized { window.deminiaturize(nil) }
        NSApp.activate(ignoringOtherApps: true)
        window.makeKeyAndOrderFront(nil)
    }

    private func setUpMenu() {
        let menu = NSMenu()
        let application = NSMenu()
        menu.addItem(withTitle: "MentionBar", action: nil, keyEquivalent: "").submenu = application
        application.addItem(withTitle: "Connections…", action: #selector(openConnections), keyEquivalent: ",").target = self
        application.addItem(.separator())
        application.addItem(withTitle: "Hide MentionBar", action: #selector(NSApplication.hide(_:)), keyEquivalent: "h")
        application.addItem(withTitle: "Quit MentionBar", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")

        let edit = NSMenu(title: "Edit")
        menu.addItem(withTitle: "Edit", action: nil, keyEquivalent: "").submenu = edit
        edit.addItem(withTitle: "Cut", action: #selector(NSText.cut(_:)), keyEquivalent: "x")
        edit.addItem(withTitle: "Copy", action: #selector(NSText.copy(_:)), keyEquivalent: "c")
        edit.addItem(withTitle: "Paste", action: #selector(NSText.paste(_:)), keyEquivalent: "v")
        edit.addItem(withTitle: "Select All", action: #selector(NSText.selectAll(_:)), keyEquivalent: "a")

        let windows = NSMenu(title: "Window")
        menu.addItem(withTitle: "Window", action: nil, keyEquivalent: "").submenu = windows
        windows.addItem(withTitle: "View Inbox", action: #selector(showInbox), keyEquivalent: "1").target = self
        windows.addItem(withTitle: "Minimize", action: #selector(NSWindow.performMiniaturize(_:)), keyEquivalent: "m")
        windows.addItem(withTitle: "Close", action: #selector(NSWindow.performClose(_:)), keyEquivalent: "w")
        NSApp.windowsMenu = windows
        NSApp.mainMenu = menu
    }

    nonisolated func userNotificationCenter(_ center: UNUserNotificationCenter,
        willPresent notification: UNNotification) async -> UNNotificationPresentationOptions {
        [.banner, .list, .sound]
    }

    nonisolated func userNotificationCenter(_ center: UNUserNotificationCenter,
        didReceive response: UNNotificationResponse) async {
        guard let action = MentionNotificationAction(identifier: response.actionIdentifier,
            userInfo: response.notification.request.content.userInfo) else { return }
        await model.handleNotification(action)
    }
}
