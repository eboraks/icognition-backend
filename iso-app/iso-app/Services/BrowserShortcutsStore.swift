//
//  BrowserShortcutsStore.swift
//  iso-app
//
//  Persisted shortcuts for the in-app browser's Chrome-style home screen.
//

import Foundation

struct BrowserShortcut: Identifiable, Codable, Equatable {
    var id = UUID()
    var name: String
    var url: String

    /// Host without a leading "www." (used for the letter fallback / labels).
    var host: String {
        URL(string: url)?.host?.replacingOccurrences(of: "www.", with: "") ?? url
    }

    /// Google's favicon service — gives a Chrome-like tile icon (letter fallback if it fails).
    var faviconURL: URL? {
        guard let host = URL(string: url)?.host else { return nil }
        return URL(string: "https://www.google.com/s2/favicons?domain=\(host)&sz=128")
    }

    static let defaults: [BrowserShortcut] = [
        BrowserShortcut(name: "WSJ", url: "https://www.wsj.com"),
        BrowserShortcut(name: "The Free Press", url: "https://www.thefp.com"),
        BrowserShortcut(name: "X", url: "https://x.com"),
        BrowserShortcut(name: "Substack", url: "https://substack.com"),
    ]
}

final class BrowserShortcutsStore: ObservableObject {
    static let shared = BrowserShortcutsStore()

    @Published var shortcuts: [BrowserShortcut] = []
    private let storageKey = "browserShortcuts_v1"

    init() { load() }

    private func load() {
        if let data = UserDefaults.standard.data(forKey: storageKey),
           let saved = try? JSONDecoder().decode([BrowserShortcut].self, from: data) {
            shortcuts = saved
        } else {
            shortcuts = BrowserShortcut.defaults  // seed on first run
            persist()
        }
    }

    func add(name: String, url: String) {
        var cleanURL = url.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !cleanURL.isEmpty else { return }
        if !cleanURL.lowercased().hasPrefix("http://") && !cleanURL.lowercased().hasPrefix("https://") {
            cleanURL = "https://" + cleanURL
        }
        let cleanName = name.trimmingCharacters(in: .whitespacesAndNewlines)
        let displayName = cleanName.isEmpty
            ? (URL(string: cleanURL)?.host?.replacingOccurrences(of: "www.", with: "") ?? cleanURL)
            : cleanName
        shortcuts.append(BrowserShortcut(name: displayName, url: cleanURL))
        persist()
    }

    func remove(_ shortcut: BrowserShortcut) {
        shortcuts.removeAll { $0.id == shortcut.id }
        persist()
    }

    private func persist() {
        if let data = try? JSONEncoder().encode(shortcuts) {
            UserDefaults.standard.set(data, forKey: storageKey)
        }
    }
}
