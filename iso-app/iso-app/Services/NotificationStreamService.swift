//
//  NotificationStreamService.swift
//  iso-app
//
//  Persistent, user-scoped SSE client for real-time backend notifications
//  (GET /api/v1/notifications/stream). Replaces per-document polling with a
//  single realtime stream; DocumentPollingService remains an offline fallback.
//

import Foundation
import FirebaseAuth

/// Maintains one long-lived Server-Sent-Events connection to the backend's
/// notification stream and rebroadcasts events via NotificationCenter using the
/// same contract the old polling service used (`.aiContentReady`), so existing
/// observers (e.g. DocumentDetailView) keep working unchanged.
///
/// Event payloads (see backend `bookmarks.py` / `notifications.py`):
/// - `document_ready`   → data has `id` (happy path) or `document_id` (not_available)
/// - `progress_percentage` → data is an Int (0–100)
/// - `error`            → data is a String
/// - `connected` / `heartbeat` → keep-alive, ignored
final class NotificationStreamService: NSObject {
    static let shared = NotificationStreamService()

    private var session: URLSession!
    private var task: URLSessionDataTask?
    private var buffer = ""
    private var reconnectAttempts = 0

    /// True while an SSE connection is established and receiving data.
    private(set) var isConnected = false
    /// True while the stream should stay up (set by start/stop).
    private var shouldRun = false

    private let aiContentCacheService = AIContentCacheService.shared

    override init() {
        super.init()
        let config = URLSessionConfiguration.default
        config.timeoutIntervalForRequest = TimeInterval.infinity  // keep the stream open
        config.timeoutIntervalForResource = TimeInterval.infinity
        self.session = URLSession(configuration: config, delegate: self, delegateQueue: nil)
    }

    // MARK: - Lifecycle

    /// Ensure the stream is running for the current user. Idempotent.
    func start() {
        guard !shouldRun else { return }
        shouldRun = true
        reconnectAttempts = 0
        connect()
    }

    /// Tear down the stream (e.g. on background or sign-out).
    func stop() {
        shouldRun = false
        isConnected = false
        task?.cancel()
        task = nil
        buffer = ""
    }

    // MARK: - Connection

    private func connect() {
        guard shouldRun else { return }

        Task {
            guard let user = Auth.auth().currentUser else {
                // Not signed in yet — retry soon without escalating backoff.
                AppLogger.network("Notification stream: no user yet; retrying shortly", level: .debug)
                try? await Task.sleep(nanoseconds: 3_000_000_000)
                connect()
                return
            }

            do {
                let token = try await user.getIDToken()
                let baseURL = HTTPClient.shared.baseURL
                guard let url = URL(string: "\(baseURL)/api/v1/notifications/stream") else { return }

                var request = URLRequest(url: url)
                request.httpMethod = "GET"
                request.setValue("text/event-stream", forHTTPHeaderField: "Accept")
                request.setValue("no-cache", forHTTPHeaderField: "Cache-Control")
                request.setValue("keep-alive", forHTTPHeaderField: "Connection")
                request.setValue("Bearer \(token)", forHTTPHeaderField: "Authorization")

                buffer = ""
                task?.cancel()
                task = session.dataTask(with: request)
                task?.resume()
                AppLogger.network("Notification stream: connecting to \(url)", level: .info)
            } catch {
                AppLogger.network("Notification stream: token error: \(error.localizedDescription)", level: .error)
                scheduleReconnect()
            }
        }
    }

    private func scheduleReconnect() {
        guard shouldRun else { return }
        isConnected = false
        reconnectAttempts += 1
        // Exponential backoff capped at 30s: 2, 4, 8, 16, 32→30…
        let delay = min(30.0, pow(2.0, Double(min(reconnectAttempts, 5))))
        AppLogger.network("Notification stream: reconnecting in \(Int(delay))s (attempt \(reconnectAttempts))", level: .debug)
        Task {
            try? await Task.sleep(nanoseconds: UInt64(delay * 1_000_000_000))
            connect()
        }
    }

    // MARK: - Parsing

    /// Accumulate bytes and dispatch complete SSE events (separated by a blank line).
    private func handleChunk(_ text: String) {
        buffer += text
        while let range = buffer.range(of: "\n\n") {
            let rawEvent = String(buffer[..<range.lowerBound])
            buffer.removeSubrange(buffer.startIndex..<range.upperBound)
            processEvent(rawEvent)
        }
    }

    private func processEvent(_ rawEvent: String) {
        // Join any `data:` lines; ignore optional `event:` line (type lives in the JSON).
        let dataString = rawEvent
            .components(separatedBy: "\n")
            .filter { $0.hasPrefix("data:") }
            .map { String($0.dropFirst(5)).trimmingCharacters(in: .whitespaces) }
            .joined(separator: "\n")

        guard !dataString.isEmpty,
              let jsonData = dataString.data(using: .utf8),
              let obj = try? JSONSerialization.jsonObject(with: jsonData) as? [String: Any],
              let type = obj["type"] as? String else { return }

        switch type {
        case "document_ready":
            handleDocumentReady(obj["data"])
        case "progress_percentage":
            if let pct = obj["data"] as? Int {
                postProgress(percentage: pct)
            }
        case "error":
            let message = obj["data"] as? String ?? "Unknown error"
            AppLogger.ai("Notification stream error event: \(message)", level: .warning)
        case "connected":
            AppLogger.network("Notification stream: server confirmed connection", level: .info)
        case "heartbeat":
            break
        default:
            AppLogger.network("Notification stream: unhandled event type \(type)", level: .debug)
        }
    }

    private func handleDocumentReady(_ data: Any?) {
        guard let dict = data as? [String: Any] else { return }

        // Happy path carries `id`; the not_available path carries `document_id`.
        let documentId: String? = {
            if let s = dict["id"] as? String { return s }
            if let i = dict["id"] as? Int { return String(i) }
            if let s = dict["document_id"] as? String { return s }
            if let i = dict["document_id"] as? Int { return String(i) }
            return nil
        }()
        guard let documentId else { return }

        AppLogger.ai("✅ document_ready via SSE for document \(documentId)", level: .info)

        // Cancel any redundant fallback polling for this document.
        DocumentPollingService.shared.stopPolling(documentId: documentId)

        Task {
            await aiContentCacheService.prefetchAndCache(documentId: documentId)
            await MainActor.run {
                NotificationCenter.default.post(
                    name: .aiContentReady,
                    object: nil,
                    userInfo: ["documentId": documentId]
                )
            }
        }
    }

    private func postProgress(percentage: Int) {
        NotificationCenter.default.post(
            name: .documentProgress,
            object: nil,
            userInfo: ["percentage": percentage]
        )
    }
}

// MARK: - URLSessionDataDelegate

extension NotificationStreamService: URLSessionDataDelegate {

    func urlSession(_ session: URLSession, dataTask: URLSessionDataTask, didReceive data: Data) {
        isConnected = true
        reconnectAttempts = 0
        if let text = String(data: data, encoding: .utf8) {
            handleChunk(text)
        }
    }

    func urlSession(_ session: URLSession, task: URLSessionTask, didCompleteWithError error: Error?) {
        isConnected = false
        // Intentional stop() cancels the task — don't reconnect in that case.
        if let error = error, (error as NSError).code == NSURLErrorCancelled {
            return
        }
        AppLogger.network("Notification stream: disconnected (\(error?.localizedDescription ?? "closed by server"))", level: .warning)
        scheduleReconnect()
    }
}

// MARK: - Notification Names

extension NSNotification.Name {
    /// Posted on `progress_percentage` events. userInfo: ["percentage": Int].
    static let documentProgress = NSNotification.Name("DocumentProgress")
}
