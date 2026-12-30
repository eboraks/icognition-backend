//
//  ChatStore.swift
//  iso-app
//
//  Created by AI Assistant on 12/5/25.
//

import Foundation
import Combine

@MainActor
class ChatStore: ObservableObject {
    @Published var sessions: [ICChatSession] = []
    @Published var activeSession: ICChatSession?
    @Published var messages: [ICChatMessage] = []
    @Published var isLoading = false
    @Published var streamingContent = ""
    @Published var isStreaming = false
    @Published var statusText: String?

    // Quoted passage selected from an article or chat answer to include in the next message
    @Published var quotedText: String?
    @Published var composerFocusTrigger = UUID()

    // YAML-driven model & thinking level selection (hydrated from GET /api/v1/chat/config)
    @Published var chatConfig: ChatAgentConfig = .fallback
    @Published var selectedModel: String
    @Published var selectedThinkingLevel: String

    private static let modelDefaultsKey = "icog_chat_model"
    private static let thinkingDefaultsKey = "icog_chat_thinking_level"
    private static var isSyncingChatsInBackground = false
    private var configLoaded = false

    private let apiService = ChatAPIService.shared
    private let messageService = ChatMessageService.shared
    private let localCache = LocalCacheStore.shared

    init() {
        let storedModel = UserDefaults.standard.string(forKey: Self.modelDefaultsKey)
        let storedThinking = UserDefaults.standard.string(forKey: Self.thinkingDefaultsKey)
        self.selectedModel = storedModel ?? ChatAgentConfig.fallback.defaultModel
        self.selectedThinkingLevel = storedThinking ?? ChatAgentConfig.fallback.defaultThinkingLevel ?? "medium"
        // Hydrate chat sessions from on-device cache immediately (offline-first)
        self.sessions = LocalCacheStore.shared.loadChatSessions()
    }

    var currentModelOption: ChatModelOption? {
        chatConfig.models.first(where: { $0.id == selectedModel }) ?? chatConfig.models.first
    }

    var availableThinkingLevels: [String] {
        currentModelOption?.thinkingLevels ?? []
    }

    func loadChatConfig(force: Bool = false) async {
        if configLoaded && !force { return }
        do {
            let fetched = try await apiService.fetchChatConfig()
            if !fetched.models.isEmpty {
                chatConfig = fetched
                configLoaded = true

                if !fetched.models.contains(where: { $0.id == selectedModel }) {
                    selectedModel = fetched.defaultModel
                    UserDefaults.standard.set(selectedModel, forKey: Self.modelDefaultsKey)
                }

                let allowed = availableThinkingLevels
                if !allowed.isEmpty && !allowed.contains(selectedThinkingLevel) {
                    let next = (selectedModel == fetched.defaultModel ? fetched.defaultThinkingLevel : nil)
                        ?? currentModelOption?.defaultThinkingLevel
                        ?? allowed.first
                        ?? ""
                    selectedThinkingLevel = next
                    UserDefaults.standard.set(next, forKey: Self.thinkingDefaultsKey)
                }
            }
        } catch {
            print("⚠️ ChatStore: Failed to load /api/v1/chat/config, using fallback: \(error)")
        }
    }

    func setSelectedModel(_ modelId: String) {
        selectedModel = modelId
        UserDefaults.standard.set(modelId, forKey: Self.modelDefaultsKey)
        let allowed = availableThinkingLevels
        if !allowed.contains(selectedThinkingLevel) {
            let next = currentModelOption?.defaultThinkingLevel ?? allowed.first ?? ""
            selectedThinkingLevel = next
            UserDefaults.standard.set(next, forKey: Self.thinkingDefaultsKey)
        }
    }

    func setSelectedThinkingLevel(_ level: String) {
        selectedThinkingLevel = level
        UserDefaults.standard.set(level, forKey: Self.thinkingDefaultsKey)
    }

    func addSelectionToChat(_ text: String) {
        let cleaned = text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !cleaned.isEmpty else { return }
        quotedText = cleaned
        composerFocusTrigger = UUID()
    }

    func clearQuotedText() {
        quotedText = nil
    }
    
    // MARK: - Sessions
    
    func loadSessions() async {
        // Hydrate from disk first so sessions appear immediately & survive offline mode
        if sessions.isEmpty {
            sessions = localCache.loadChatSessions()
        }
        let showSpinner = sessions.isEmpty
        if showSpinner { isLoading = true }
        defer { if showSpinner { isLoading = false } }
        
        do {
            let fetchedSessions = try await apiService.fetchSessions()
            // Sort by most recent first (updatedAt descending)
            let sorted = fetchedSessions.sorted { $0.updatedAt > $1.updatedAt }
            sessions = sorted
            localCache.saveChatSessions(sorted)

            // Pre-cache message histories for recently updated sessions in the background
            Task.detached(priority: .utility) {
                await Self.cacheRecentSessionMessages(sessions: Array(sorted.prefix(15)))
            }
        } catch {
            print("Error loading sessions (using local cache): \(error)")
            if let decodingError = error as? DecodingError {
                print("Decoding error details: \(decodingError)")
            }
            // Keep locally cached sessions if fetch fails
        }
    }

    /// Background helper that pulls chat sessions and recent messages to on-device
    /// storage so chats created on web/Chrome extension are available offline too.
    static func syncChatsToLocalCache() async {
        guard !isSyncingChatsInBackground else { return }
        isSyncingChatsInBackground = true
        defer { isSyncingChatsInBackground = false }

        do {
            let fetched = try await ChatAPIService.shared.fetchSessions()
            let sorted = fetched.sorted { $0.updatedAt > $1.updatedAt }
            LocalCacheStore.shared.saveChatSessions(sorted)
            await cacheRecentSessionMessages(sessions: Array(sorted.prefix(15)))
        } catch {
            print("Background chat cache sync skipped: \(error.localizedDescription)")
        }
    }

    /// Downloads messages only for sessions not yet cached or updated since last cache write.
    private static func cacheRecentSessionMessages(sessions: [ICChatSession]) async {
        let cache = LocalCacheStore.shared
        let api = ChatAPIService.shared

        for session in sessions {
            if let cachedAt = cache.cachedMessagesModifiedAt(sessionId: session.id),
               cachedAt >= session.updatedAt {
                continue
            }
            do {
                let msgs = try await api.fetchMessages(sessionId: session.id)
                cache.saveChatMessages(msgs, forSessionId: session.id)
            } catch {
                // Stop early on connectivity/auth failures rather than hammering backend
                break
            }
        }
    }
    
    func createSession(title: String, scopeType: ChatScopeType, scopeId: Int? = nil) async {
        isLoading = true
        defer { isLoading = false }
        
        do {
            let session = try await apiService.createSession(title: title, scopeType: scopeType, scopeId: scopeId)
            sessions.insert(session, at: 0)
            localCache.upsertChatSession(session)
            activeSession = session
            messages = []
        } catch {
            print("Error creating session: \(error)")
        }
    }
    
    /// Create a new session with default name and return it immediately
    func createSessionAndReturn(scopeType: ChatScopeType = .allLibrary, scopeId: Int? = nil) async -> ICChatSession? {
        // Generate default title based on current date/time
        let formatter = DateFormatter()
        formatter.dateStyle = .medium
        formatter.timeStyle = .short
        let defaultTitle = "Chat \(formatter.string(from: Date()))"
        
        do {
            let session = try await apiService.createSession(title: defaultTitle, scopeType: scopeType, scopeId: scopeId)
            localCache.upsertChatSession(session)
            // Reload sessions to get the updated list with proper sorting
            await loadSessions()
            activeSession = session
            messages = []
            return session
        } catch {
            print("Error creating session: \(error)")
            return nil
        }
    }
    
    func deleteSession(_ session: ICChatSession) async {
        do {
            try await apiService.deleteSession(id: session.id)
            sessions.removeAll { $0.id == session.id }
            localCache.deleteChatSession(id: session.id)
            if activeSession?.id == session.id {
                activeSession = nil
                messages = []
            }
        } catch {
            print("Error deleting session: \(error)")
        }
    }
    
    func updateSessionTitle(_ session: ICChatSession, newTitle: String) async {
        do {
            let updatedSession = try await apiService.updateSessionTitle(id: session.id, title: newTitle)
            
            // Update in the sessions array
            if let index = sessions.firstIndex(where: { $0.id == session.id }) {
                sessions[index] = updatedSession
            }
            localCache.upsertChatSession(updatedSession)
            
            // Update active session if it's the one being renamed
            if activeSession?.id == session.id {
                activeSession = updatedSession
            }
        } catch {
            print("Error updating session title: \(error)")
        }
    }
    
    func getOrCreateSession(scopeType: ChatScopeType, scopeId: Int?, title: String) async -> ICChatSession? {
        // First, check already-loaded or on-device cached sessions (works offline!)
        if sessions.isEmpty {
            sessions = localCache.loadChatSessions()
        }
        if let existingSession = sessions.first(where: { $0.scopeType == scopeType && $0.scopeId == scopeId }) {
            return existingSession
        }

        isLoading = true
        defer { isLoading = false }
        
        // Refresh from backend and check again
        await loadSessions()
        
        if let existingSession = sessions.first(where: { $0.scopeType == scopeType && $0.scopeId == scopeId }) {
            return existingSession
        }
        
        // Create new session on backend
        do {
            let session = try await apiService.createSession(title: title, scopeType: scopeType, scopeId: scopeId)
            sessions.insert(session, at: 0)
            localCache.upsertChatSession(session)
            return session
        } catch {
            print("Error creating session: \(error)")
            return nil
        }
    }
    
    func fetchWelcomeMessage(for session: ICChatSession) async {
        do {
            let text = try await KnowledgeService.shared.fetchContextualMessage(scopeType: session.scopeType, scopeId: session.scopeId)
            // Add as local message
            let welcomeMsg = ICChatMessage(
                id: -Int.random(in: 1...100000), // Temporary ID
                sessionId: session.id,
                role: .assistant,
                content: text,
                createdAt: Date()
            )
            messages.append(welcomeMsg)
        } catch {
            print("Error fetching welcome message: \(error)")
        }
    }
    
    func switchActiveSession(_ session: ICChatSession) async {
        // Only reload if switching to a different session
        let shouldReload = activeSession?.id != session.id
        activeSession = session
        
        if shouldReload {
            // Show locally cached messages right away before hitting network
            messages = localCache.loadChatMessages(sessionId: session.id)
            await loadMessages(for: session.id)
        }
    }
    
    // MARK: - Messages
    
    func loadMessages(for sessionId: Int) async {
        // 1. Display locally cached messages immediately (works offline with zero delay)
        let cached = localCache.loadChatMessages(sessionId: sessionId)
        if !cached.isEmpty && (messages.isEmpty || activeSession?.id == sessionId) {
            messages = cached
        }

        let showSpinner = messages.isEmpty
        if showSpinner { isLoading = true }
        defer { if showSpinner { isLoading = false } }
        
        // 2. Refresh from backend and persist locally
        do {
            let fetched = try await apiService.fetchMessages(sessionId: sessionId)
            if activeSession == nil || activeSession?.id == sessionId {
                messages = fetched
            }
            localCache.saveChatMessages(fetched, forSessionId: sessionId)
        } catch {
            print("Error loading messages (keeping local cache): \(error)")
        }
    }
    
    func sendMessage(_ content: String) async {
        guard let session = activeSession else { return }

        // Detect a leading slash-command skill (e.g. "/research …") to steer the
        // agent, mirroring the web app. The full content (command included) is
        // still sent as the user message, matching web behavior.
        let skill = Self.skill(from: content)
        if let skill = skill {
            print("🧭 Detected skill command: \(skill)")
        }

        do {
            let userMessage = try await messageService.sendMessage(sessionId: session.id, content: content)
            messages.append(userMessage)
            localCache.saveChatMessages(messages, forSessionId: session.id)

            // Start streaming response
            startStreamingResponse(sessionId: session.id, messageId: userMessage.id, skill: skill)

        } catch {
            print("Error sending message: \(error)")
        }
    }

    /// Maps a leading slash-command to a backend skill key. Mirrors the web app's
    /// SKILL_SHORTCUTS (ChatPanel.vue). Returns nil if there's no recognized command.
    static func skill(from content: String) -> String? {
        let trimmed = content.trimmingCharacters(in: .whitespaces)
        guard trimmed.hasPrefix("/") else { return nil }
        let token = trimmed.split(separator: " ", maxSplits: 1).first.map(String.init) ?? trimmed
        let shortcuts: [String: String] = [
            "/research": "research",
            "/write_post": "write_social_media_post",
            "/write_social_media_post": "write_social_media_post",
            "/social_post": "write_social_media_post",
            "/write_comment": "write_social_media_comment",
            "/write_social_media_comment": "write_social_media_comment",
            "/fact_check": "fact_check",
            "/summary": "summary",
            "/summarize": "summary",
            "/email": "email_draft",
            "/email_draft": "email_draft",
        ]
        return shortcuts[token.lowercased()]
    }

    private func startStreamingResponse(sessionId: Int, messageId: Int, skill: String? = nil) {
        Task { @MainActor in
            isStreaming = true
            streamingContent = ""
            statusText = nil

            let tempMessage = ICChatMessage(
                id: -1,
                sessionId: sessionId,
                role: .assistant,
                content: "",
                createdAt: Date()
            )
            messages.append(tempMessage)

            print("🔵 Starting SSE stream for session \(sessionId), message \(messageId), model=\(selectedModel), thinking=\(selectedThinkingLevel)")
        }

        let activeModel = selectedModel.isEmpty ? nil : selectedModel
        let activeThinking = selectedThinkingLevel.isEmpty ? nil : selectedThinkingLevel

        messageService.streamResponse(
            sessionId: sessionId,
            messageId: messageId,
            skill: skill,
            model: activeModel,
            thinkingLevel: activeThinking,
            onChunk: { [weak self] content in
                Task { @MainActor in
                    guard let self = self else { return }
                    self.statusText = nil
                    self.streamingContent += content
                    self.updateStreamingPlaceholder(sessionId: sessionId, content: self.streamingContent)
                }
            },
            onContent: { [weak self] content in
                Task { @MainActor in
                    guard let self = self else { return }
                    self.statusText = nil
                    self.streamingContent = content
                    self.updateStreamingPlaceholder(sessionId: sessionId, content: self.streamingContent)
                }
            },
            onDraftReplace: { [weak self] in
                Task { @MainActor in
                    guard let self = self else { return }
                    self.streamingContent = ""
                    self.statusText = "Refining response…"
                    self.updateStreamingPlaceholder(sessionId: sessionId, content: "")
                }
            },
            onStatus: { [weak self] status in
                Task { @MainActor in
                    guard let self = self else { return }
                    self.statusText = status
                }
            },
            onEnd: { [weak self] in
                Task { @MainActor in
                    guard let self = self else { return }
                    self.isStreaming = false
                    self.statusText = nil
                    await self.finalizeStreamingMessage(sessionId: sessionId)
                }
            },
            onError: { [weak self] error in
                Task { @MainActor in
                    guard let self = self else { return }
                    print("🔴 Streaming error: \(error)")
                    self.isStreaming = false
                    self.statusText = nil
                    self.messages.removeAll { $0.id == -1 }
                }
            }
        )
    }

    private func updateStreamingPlaceholder(sessionId: Int, content: String) {
        if let lastIndex = messages.lastIndex(where: { $0.id == -1 }) {
            messages[lastIndex] = ICChatMessage(
                id: -1,
                sessionId: sessionId,
                role: .assistant,
                content: content,
                createdAt: Date()
            )
        }
    }
    
    private func finalizeStreamingMessage(sessionId: Int) async {
        let finalStreamedText = streamingContent

        // Fetch authoritative messages from backend and persist locally
        do {
            let fetched = try await apiService.fetchMessages(sessionId: sessionId)
            messages = fetched
            localCache.saveChatMessages(fetched, forSessionId: sessionId)
        } catch {
            // If network dropped right after streaming finished, preserve the streamed answer in view
            print("Error finalizing streamed message (keeping streamed text): \(error)")
            if finalStreamedText.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
                messages.removeAll { $0.id == -1 }
            }
        }
        streamingContent = ""
    }
}

