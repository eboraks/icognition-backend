//
//  BrowserCaptureStore.swift
//  iso-app
//
//  Tracks the AI-capture status of every URL the in-app browser has seen, keyed
//  by canonical URL so it survives tab switches, navigation and app restarts.
//
//  Status flows in from three places:
//   • WebCaptureService — capturing → processing (or error) when the POST returns
//   • NotificationStreamService (SSE) — .aiContentReady / .documentProgress
//   • ContentManager — a URL already in the library is ready on sight
//

import Foundation
import Combine

@MainActor
final class BrowserCaptureStore: ObservableObject {
    static let shared = BrowserCaptureStore()

    enum Status: Equatable {
        case idle                                              // never captured
        case capturing                                         // reading the page + POSTing it
        case processing(documentId: String?, percentage: Int?) // backend is generating AI content
        case ready(documentId: String)                         // AI content available — chat enabled
        case offline                                           // saved locally, backend unreachable
        case error(String)

        var isBusy: Bool {
            switch self {
            case .capturing, .processing: return true
            default: return false
            }
        }

        var isReady: Bool {
            if case .ready = self { return true }
            return false
        }

        /// The backend document, as soon as one exists — even mid-processing.
        var documentId: String? {
            switch self {
            case .ready(let id): return id
            case .processing(let id, _): return id
            default: return nil
            }
        }
    }

    @Published private(set) var statuses: [String: Status] = [:]

    /// documentId → canonical URL, so id-only SSE events map back to a browser tab.
    private var documentKeys: [String: String] = [:]
    /// Canonical URLs currently waiting on the backend, newest last. Progress
    /// events carry no document id, so they apply to the most recent one.
    private var pendingKeys: [String] = []

    private init() {
        NotificationCenter.default.addObserver(
            forName: .aiContentReady, object: nil, queue: .main
        ) { [weak self] note in
            guard let documentId = note.userInfo?["documentId"] as? String else { return }
            Task { @MainActor in self?.markReady(documentId: documentId) }
        }

        NotificationCenter.default.addObserver(
            forName: .documentProgress, object: nil, queue: .main
        ) { [weak self] note in
            guard let percentage = note.userInfo?["percentage"] as? Int else { return }
            Task { @MainActor in self?.applyProgress(percentage) }
        }

        NotificationCenter.default.addObserver(
            forName: .aiContentTimeout, object: nil, queue: .main
        ) { [weak self] note in
            guard let documentId = note.userInfo?["documentId"] as? String else { return }
            Task { @MainActor in
                guard let key = self?.documentKeys[documentId] else { return }
                self?.set(.error("AI processing timed out — tap to retry"), for: key)
            }
        }
    }

    // MARK: - Lookup

    static func key(for url: String) -> String { URLCanonical.clean(url) }

    /// Status for a URL, falling back to the library: a URL already bookmarked
    /// with a backend document is ready to chat with even in a fresh session.
    /// Read-only on purpose — view bodies call this every update.
    func status(for url: String?) -> Status {
        guard let url, !url.isEmpty else { return .idle }
        let key = Self.key(for: url)
        if let known = statuses[key] { return known }
        if let documentId = libraryDocumentId(for: key) {
            return .ready(documentId: documentId)
        }
        return .idle
    }

    /// A backend document id for this URL from the local library, if any.
    private func libraryDocumentId(for key: String) -> String? {
        ContentManager.shared.articles.first {
            Self.key(for: $0.url) == key
                && ($0.backendDocumentId?.isEmpty == false)
        }?.backendDocumentId
    }

    // MARK: - Transitions

    func set(_ status: Status, for url: String) {
        let key = Self.key(for: url)
        statuses[key] = status
        if status.isBusy {
            pendingKeys.removeAll { $0 == key }
            pendingKeys.append(key)
        } else {
            pendingKeys.removeAll { $0 == key }
        }
    }

    func markCapturing(url: String) {
        set(.capturing, for: url)
    }

    /// Capture accepted by the backend — AI generation is now running. We wait
    /// for the real `document_ready` rather than promoting an older cached
    /// summary, so an explicit capture always shows the new analysis.
    func markProcessing(url: String, documentId: String?) {
        if let documentId {
            documentKeys[documentId] = Self.key(for: url)
        }
        set(.processing(documentId: documentId, percentage: nil), for: url)
    }

    func markReady(url: String, documentId: String) {
        documentKeys[documentId] = Self.key(for: url)
        set(.ready(documentId: documentId), for: url)
    }

    func markError(url: String, message: String) {
        set(.error(message), for: url)
    }

    /// SSE said this document is done — promote whichever URL it belongs to.
    private func markReady(documentId: String) {
        guard let key = documentKeys[documentId] ?? pendingKeys.last else { return }
        documentKeys[documentId] = key
        statuses[key] = .ready(documentId: documentId)
        pendingKeys.removeAll { $0 == key }
    }

    /// Progress events are user-scoped, not document-scoped, so they update the
    /// most recent still-pending capture.
    private func applyProgress(_ percentage: Int) {
        guard let key = pendingKeys.last, let current = statuses[key], current.isBusy else { return }
        statuses[key] = .processing(documentId: current.documentId, percentage: percentage)
    }
}
