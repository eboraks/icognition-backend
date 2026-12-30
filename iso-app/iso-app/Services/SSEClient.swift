//
//  SSEClient.swift
//  iso-app
//
//  Handles Server-Sent Events (SSE) streaming from /api/v1/chat/sessions/{id}/stream
//  Supports current backend protocol: token, content, draft_replace, status, done, error
//  (plus legacy stream_chunk / end_stream fallback) with line buffering across TCP chunks.
//

import Foundation
import FirebaseAuth

enum SSEError: Error {
    case connectionFailed
    case invalidResponse
    case streamTerminated
    case notAuthenticated
}

class SSEClient: NSObject {
    static let shared = SSEClient()

    private var session: URLSession!
    private var activeTask: URLSessionDataTask?
    private var onToken: ((String) -> Void)?
    private var onContent: ((String) -> Void)?
    private var onDraftReplace: (() -> Void)?
    private var onStatus: ((String) -> Void)?
    private var onEnd: (() -> Void)?
    private var onError: ((Error) -> Void)?

    // Buffered SSE parsing state across partial TCP packets
    private var lineBuffer = ""
    private var currentEventType: String?
    private var didFinish = false

    override init() {
        super.init()
        let config = URLSessionConfiguration.default
        config.timeoutIntervalForRequest = TimeInterval.infinity
        config.timeoutIntervalForResource = TimeInterval.infinity
        self.session = URLSession(configuration: config, delegate: self, delegateQueue: nil)
    }

    func streamChatResponse(
        sessionId: Int,
        messageId: Int,
        skill: String? = nil,
        model: String? = nil,
        thinkingLevel: String? = nil,
        onChunk: @escaping (String) -> Void,
        onContent: ((String) -> Void)? = nil,
        onDraftReplace: (() -> Void)? = nil,
        onStatus: ((String) -> Void)? = nil,
        onEnd: @escaping () -> Void,
        onError: @escaping (Error) -> Void
    ) {
        cancelStream()

        self.onToken = onChunk
        self.onContent = onContent ?? onChunk
        self.onDraftReplace = onDraftReplace
        self.onStatus = onStatus
        self.onEnd = onEnd
        self.onError = onError
        self.lineBuffer = ""
        self.currentEventType = nil
        self.didFinish = false

        let baseURL = HTTPClient.shared.baseURL
        var queryItems = [URLQueryItem(name: "message_id", value: String(messageId))]
        if let skill = skill?.trimmingCharacters(in: .whitespacesAndNewlines), !skill.isEmpty {
            queryItems.append(URLQueryItem(name: "skill", value: skill))
        }
        if let model = model?.trimmingCharacters(in: .whitespacesAndNewlines), !model.isEmpty {
            queryItems.append(URLQueryItem(name: "model", value: model))
        }
        if let thinking = thinkingLevel?.trimmingCharacters(in: .whitespacesAndNewlines), !thinking.isEmpty {
            queryItems.append(URLQueryItem(name: "thinking_level", value: thinking))
        }

        var components = URLComponents(string: "\(baseURL)/api/v1/chat/sessions/\(sessionId)/stream")
        components?.queryItems = queryItems
        guard let url = components?.url else {
            onError(SSEError.invalidResponse)
            return
        }

        Task {
            do {
                guard let user = Auth.auth().currentUser else {
                    throw SSEError.notAuthenticated
                }
                let token = try await user.getIDToken()
                startRequest(url: url, token: token)
            } catch {
                onError(error)
            }
        }
    }

    private func startRequest(url: URL, token: String) {
        print("🚀 SSE: Starting request to \(url)")

        var request = URLRequest(url: url)
        request.httpMethod = "GET"
        request.setValue("text/event-stream", forHTTPHeaderField: "Accept")
        request.setValue("keep-alive", forHTTPHeaderField: "Connection")
        request.setValue("no-cache", forHTTPHeaderField: "Cache-Control")
        request.setValue("Bearer \(token)", forHTTPHeaderField: "Authorization")

        activeTask = session.dataTask(with: request)
        activeTask?.resume()
    }

    func cancelStream() {
        activeTask?.cancel()
        activeTask = nil
        lineBuffer = ""
        currentEventType = nil
        onToken = nil
        onContent = nil
        onDraftReplace = nil
        onStatus = nil
        onEnd = nil
        onError = nil
    }
}

extension SSEClient: URLSessionDataDelegate {

    func urlSession(_ session: URLSession, dataTask: URLSessionDataTask, didReceive data: Data) {
        guard let chunkString = String(data: data, encoding: .utf8) else {
            return
        }

        lineBuffer += chunkString
        let normalized = lineBuffer.replacingOccurrences(of: "\r\n", with: "\n")
        var lines = normalized.components(separatedBy: "\n")
        // Keep incomplete trailing line in buffer for next packet
        lineBuffer = lines.popLast() ?? ""

        for line in lines {
            if line.isEmpty {
                currentEventType = nil
                continue
            }
            if line.hasPrefix(":") {
                continue // SSE comment
            }
            if line.hasPrefix("event:") {
                currentEventType = String(line.dropFirst(6)).trimmingCharacters(in: .whitespaces)
            } else if line.hasPrefix("data:") {
                let dataContent = String(line.dropFirst(5)).trimmingCharacters(in: .whitespaces)
                handleEvent(type: currentEventType, data: dataContent)
            }
        }
    }

    func urlSession(_ session: URLSession, task: URLSessionTask, didCompleteWithError error: Error?) {
        if let error = error {
            if (error as NSError).code != NSURLErrorCancelled, !didFinish {
                didFinish = true
                onError?(error)
            }
        } else if !didFinish {
            didFinish = true
            onEnd?()
        }
    }

    private func handleEvent(type: String?, data: String) {
        guard let jsonData = data.data(using: .utf8),
              let payload = try? JSONDecoder().decode(SSEEventPayload.self, from: jsonData) else {
            return
        }

        let resolvedType = type ?? payload.type ?? ""
        switch resolvedType {
        case "token", "stream_chunk":
            if let text = payload.content, !text.isEmpty {
                onToken?(text)
            }
        case "content":
            if let text = payload.content, !text.isEmpty {
                onContent?(text)
            }
        case "draft_replace":
            onDraftReplace?()
        case "status":
            if let text = payload.content, !text.isEmpty {
                onStatus?(text)
            }
        case "done", "end_stream":
            if !didFinish {
                didFinish = true
                onEnd?()
            }
            cancelStream()
        case "error":
            if !didFinish {
                didFinish = true
                onError?(SSEError.streamTerminated)
            }
            cancelStream()
        default:
            break
        }
    }
}

private struct SSEEventPayload: Decodable {
    let type: String?
    let content: String?
}
