//
//  DocumentDetailView.swift
//  iso-app
//
//  Detailed view for a single document with tabs for key points and chat
//

import SwiftUI
import os.log

// MARK: - Document Tab Enum

enum DocumentTab: String, CaseIterable {
    case keyPoints = "Key Points"
    case chat = "Chat"
}

// MARK: - Document Detail View

struct DocumentDetailView: View {
    let article: ArticleData
    @Environment(\.presentationMode) var presentationMode
    @State private var isLoading = true
    @State private var errorMessage: String?
    @State private var showingError = false
    
    // Chat
    @StateObject private var chatStore = ChatStore()
    @State private var activeChatSession: ICChatSession?
    
    // AI content from backend
    @State private var aiMarkdownContent: String?

    // In-app browser — read the original page (logged-in, paywall included).
    @State private var showingBrowser = false

    // Backend document id resolved at runtime when the article was missing it
    // locally (bookmark exists but no backendDocumentId — e.g. synced during a
    // cold start). Lets AI insights + chat work and self-heals the record.
    @State private var resolvedDocumentId: String?

    // Tab selection
    @State private var selectedTab: DocumentTab = .keyPoints
    
    var body: some View {
        NavigationView {
            VStack(spacing: 0) {
                // Article header
                articleHeaderView
                
                // Tab selector
                tabSelectorView
                
                // Tab content
                tabContentView
            }
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .navigationBarTrailing) {
                    HStack {
                        // Read the original — opens the in-app browser (logged-in)
                        // on this page. Analyzing it again is the browser's AI
                        // button, so simply reading the source costs nothing.
                        Button(action: {
                            showingBrowser = true
                        }) {
                            Image(systemName: "doc.text.magnifyingglass")
                        }

                        // AI Refresh Button
                        Button(action: {
                            Task {
                                await refreshAIContent()
                            }
                        }) {
                            Image(systemName: "sparkles")
                        }

                        Button("Done") {
                            presentationMode.wrappedValue.dismiss()
                        }
                    }
                }
            }
            .sheet(isPresented: $showingBrowser, onDismiss: {
                // The user may have re-analyzed the page in there — reload.
                Task { await loadArticleContent() }
            }) {
                InAppBrowserView(openURL: article.url) { showingBrowser = false }
            }
            .onAppear {
                Task {
                    await markOpenedIfNeeded()
                    await loadArticleContent()
                }
            }
            .onReceive(NotificationCenter.default.publisher(for: .aiContentReady)) { notification in
                // Check if this notification is for our article
                if let documentId = notification.userInfo?["documentId"] as? String,
                   documentId == article.backendDocumentId {
                    AppLogger.ui("AI content ready for current article, refreshing...", level: .info)
                    Task {
                        await loadArticleContent()
                    }
                }
            }
            .alert("Error", isPresented: $showingError) {
                Button("OK") { }
            } message: {
                Text(errorMessage ?? "Unknown error occurred")
            }
        }
    }
    
    // MARK: - Tabbed Interface Views
    
    // One consistent, compact header for both tabs (Key Points / Chat): 2-line
    // title + a single metadata line. Same on both so switching doesn't shift
    // the layout, while staying compact enough to leave room for chat.
    private var articleHeaderView: some View {
        VStack(alignment: .leading, spacing: 6) {
            Text(article.title)
                .font(.headline)
                .fontWeight(.semibold)
                .lineLimit(2)
                .multilineTextAlignment(.leading)

            if article.isNewsletter || !article.displayTags.isEmpty {
                ScrollView(.horizontal, showsIndicators: false) {
                    HStack(spacing: 6) {
                        if article.isNewsletter {
                            Label("Newsletter", systemImage: "envelope.fill")
                                .font(.caption2)
                                .fontWeight(.semibold)
                                .padding(.horizontal, 8)
                                .padding(.vertical, 3)
                                .background(Color.indigo.opacity(0.12))
                                .foregroundColor(.indigo)
                                .clipShape(Capsule())
                        }
                        ForEach(article.displayTags, id: \.self) { tag in
                            Text(tag)
                                .font(.caption2)
                                .fontWeight(.medium)
                                .padding(.horizontal, 8)
                                .padding(.vertical, 3)
                                .background(Color(.secondarySystemBackground))
                                .foregroundColor(.secondary)
                                .clipShape(Capsule())
                        }
                    }
                }
            }

            HStack(spacing: 6) {
                Image(systemName: article.isNewsletter ? "envelope" : "newspaper")
                    .foregroundColor(.secondary)
                    .font(.caption2)

                Text(article.domain)
                    .font(.caption)
                    .foregroundColor(.secondary)

                Text("•")
                    .font(.caption)
                    .foregroundColor(.secondary)

                Text(article.savedAt, formatter: dateFormatter)
                    .font(.caption)
                    .foregroundColor(.secondary)
            }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .padding(.horizontal)
        .padding(.vertical, 8)
        .background(Color(.systemBackground))
    }
    
    private var tabSelectorView: some View {
        HStack(spacing: 0) {
            ForEach(DocumentTab.allCases, id: \.self) { tab in
                Button(action: {
                    selectedTab = tab
                }) {
                    VStack(spacing: 4) {
                        Text(tab.rawValue)
                            .font(.subheadline)
                            .fontWeight(selectedTab == tab ? .semibold : .regular)
                            .foregroundColor(selectedTab == tab ? .primary : .secondary)
                        
                        Rectangle()
                            .fill(selectedTab == tab ? Color.primary : Color.clear)
                            .frame(height: 2)
                    }
                }
                .frame(maxWidth: .infinity)
            }
        }
        .padding(.horizontal)
        .background(Color(.systemBackground))
    }
    
    private var tabContentView: some View {
        Group {
            switch selectedTab {
            case .keyPoints:
                keyPointsView
            case .chat:
                chatView
            }
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity)
    }
    
    private var keyPointsView: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 16) {
                if isLoading {
                    WarmingProgressView(message: "Loading AI insights…")
                } else {
                    // AI analysis section
                    if let markdown = aiMarkdownContent, !markdown.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
                        VStack(alignment: .leading, spacing: 12) {
                            HStack {
                                Image(systemName: "text.alignleft")
                                    .foregroundColor(.blue)
                                Text("AI Analysis")
                                    .font(.headline)
                                    .foregroundColor(.blue)
                            }

                            MarkdownText(markdown: markdown) { selected in
                                chatStore.addSelectionToChat(selected)
                                selectedTab = .chat
                                if activeChatSession == nil && !chatStore.isLoading {
                                    Task {
                                        await startChat()
                                    }
                                }
                            }
                            .padding()
                            .background(Color(.systemGray6))
                            .clipShape(RoundedRectangle(cornerRadius: 12, style: .continuous))
                        }
                    }

                    // Empty state if no AI content
                    if aiMarkdownContent == nil || aiMarkdownContent!.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
                        VStack(spacing: 16) {
                            Image(systemName: "brain.head.profile")
                                .font(.system(size: 48))
                                .foregroundColor(.secondary)
                            
                            Text("No AI insights available")
                                .font(.headline)
                                .foregroundColor(.secondary)
                            
                            Text("AI processing may still be in progress, or this document doesn't have AI-generated content yet.")
                                .font(.body)
                                .foregroundColor(.secondary)
                                .multilineTextAlignment(.center)
                        }
                        .padding()
                        .frame(maxWidth: .infinity, maxHeight: .infinity)
                    }
                }
            }
            .padding()
        }
    }
    
    private var chatView: some View {
        Group {
            if let session = activeChatSession {
                SessionChatView(session: session, store: chatStore)
            } else {
                VStack(spacing: 16) {
                    if chatStore.isLoading {
                        ProgressView()
                            .scaleEffect(1.2)
                    } else {
                        Image(systemName: "message.circle")
                            .font(.system(size: 48))
                            .foregroundColor(.secondary)
                        
                        Text("Start Chat")
                            .font(.headline)
                            .foregroundColor(.secondary)
                        
                        Text("Chat with this document using AI.")
                            .font(.body)
                            .foregroundColor(.secondary)
                            .multilineTextAlignment(.center)
                        
                        Button(action: {
                            Task {
                                await startChat()
                            }
                        }) {
                            Text("Start Conversation")
                                .fontWeight(.semibold)
                                .foregroundColor(.white)
                                .padding(.horizontal, 24)
                                .padding(.vertical, 12)
                                .background(Color.blue)
                                .cornerRadius(24)
                        }
                    }
                }
                .padding()
                .frame(maxWidth: .infinity, maxHeight: .infinity)
            }
        }
        .onAppear {
            if selectedTab == .chat && activeChatSession == nil && !chatStore.isLoading {
                Task {
                    await startChat()
                }
            }
        }
    }
    
    // MARK: - Helper Methods
    
    /// The article's backend document id — from Core Data, a prior resolution, or
    /// resolved now from the backend by URL (self-healing a missing id).
    private func effectiveDocumentId() async -> String? {
        if let id = article.backendDocumentId, !id.isEmpty { return id }
        if let id = resolvedDocumentId { return id }
        guard !article.url.isEmpty else { return nil }
        AppLogger.ui("No local document id — resolving from backend by URL...", level: .info)
        if let resolved = await BackendSyncService.shared.resolveDocumentId(forURL: article.url) {
            await MainActor.run { self.resolvedDocumentId = resolved }
            return resolved
        }
        return nil
    }

    private func startChat() async {
        guard let documentIdString = await effectiveDocumentId(),
              let documentId = Int(documentIdString) else {
            // Cannot start chat without a document ID (e.g. never synced, or backend
            // has no document for this URL yet).
            AppLogger.ui("Cannot start chat: No valid backend document ID", level: .warning)
            return
        }

        if let session = await chatStore.getOrCreateSession(
            scopeType: .document,
            scopeId: documentId,
            title: article.title
        ) {
            await MainActor.run {
                self.activeChatSession = session
            }
        }
    }
    
    private func refreshAIContent() async {
        isLoading = true
        
        // Fetch fresh document from backend using document ID
        if let documentId = await effectiveDocumentId() {
            AppLogger.ui("Refreshing document content for document: \(documentId)", level: .info)
            
            if let documentData = await DocumentAPIService.shared.fetchDocument(documentId: documentId) {
                if let md = documentData.aiMarkdownContent,
                   !md.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
                    LocalCacheStore.shared.saveArticleMarkdown(documentId: documentId, markdown: md)
                }
                await updateArticleWithAIContent(markdownContent: documentData.aiMarkdownContent)
                AppLogger.ui("Successfully refreshed & cached AI insights", level: .info)
            } else {
                AppLogger.ui("Failed to fetch fresh document data", level: .error)
                errorMessage = "Failed to refresh document content. Please try again."
                showingError = true
            }
        } else {
            AppLogger.ui("No document ID available for refresh", level: .warning)
            errorMessage = "No document ID available. Please ensure the document has been synced with the backend."
            showingError = true
        }
        
        isLoading = false
    }
    
    /// Marks this document as read once opened (immediately updates local cache/UI,
    /// then persists `opened_at` to the backend Postgres database).
    private func markOpenedIfNeeded() async {
        guard !article.isRead else { return }

        let now = Date()
        let docId = await effectiveDocumentId()

        // 1. Persist locally & notify LibraryView immediately (works offline too)
        LocalCacheStore.shared.updateArticleOpenedAt(
            url: article.url,
            documentId: docId,
            openedAt: now
        )
        await MainActor.run {
            NotificationCenter.default.post(
                name: .articleReadStateChanged,
                object: nil,
                userInfo: [
                    "url": article.url,
                    "documentId": docId as Any,
                    "openedAt": now
                ]
            )
        }

        // 2. Sync opened_at to backend DB when reachable
        if let docId {
            _ = await DocumentAPIService.shared.markDocumentRead(documentId: docId, isRead: true)
        }
    }

    /// Offline-first load of this document's AI insights: displays locally cached
    /// markdown immediately when available, then silently refreshes from the backend
    /// and updates the on-device cache.
    private func loadArticleContent() async {
        AppLogger.ui("Loading AI insights (documentId: \(article.backendDocumentId ?? "nil"))", level: .info)

        errorMessage = nil

        // 1. Show locally saved AI markdown immediately (zero wait / works offline)
        let localDocId = article.backendDocumentId ?? resolvedDocumentId
        let cachedLocalMarkdown: String? = {
            if let docId = localDocId,
               let diskMD = LocalCacheStore.shared.loadArticleMarkdown(documentId: docId) {
                return diskMD
            }
            if let inlineMD = article.aiMarkdownContent,
               !inlineMD.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
                return inlineMD
            }
            return nil
        }()

        if let cachedLocalMarkdown {
            await updateArticleWithAIContent(markdownContent: cachedLocalMarkdown)
            await MainActor.run { self.isLoading = false }
        } else {
            await MainActor.run { self.isLoading = true }
        }

        // 2. Refresh from backend when reachable and persist locally
        let documentId = await effectiveDocumentId()

        if let documentId,
           let documentData = await DocumentAPIService.shared.fetchDocument(documentId: documentId) {
            if let freshMD = documentData.aiMarkdownContent,
               !freshMD.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
                LocalCacheStore.shared.saveArticleMarkdown(documentId: documentId, markdown: freshMD)
                await updateArticleWithAIContent(markdownContent: freshMD)
            } else if cachedLocalMarkdown == nil {
                await updateArticleWithAIContent(markdownContent: documentData.aiMarkdownContent)
            }
        } else if cachedLocalMarkdown == nil {
            // Offline, unsynced, or the fetch failed — fall back to whatever
            // insights were stored locally.
            AppLogger.ui("Using locally stored AI insights", level: .info)
            await updateArticleWithAIContent(markdownContent: article.aiMarkdownContent)
        }

        await MainActor.run { self.isLoading = false }
    }

    /// Updates the article with AI content
    private func updateArticleWithAIContent(markdownContent: String?) async {
        AppLogger.ui("Updating article with AI content...", level: .info)

        await MainActor.run {
            self.aiMarkdownContent = markdownContent
            AppLogger.ui("AI Markdown content set: \(markdownContent != nil)", level: .debug)
        }
    }
    
    private var dateFormatter: DateFormatter {
        let formatter = DateFormatter()
        formatter.dateStyle = .short
        formatter.timeStyle = .short
        return formatter
    }
}

// MARK: - Warming Progress View

/// A loading spinner that, after a short delay, explains the backend may be
/// waking up (Cloud Run + Neon scale-to-zero cold start, ~20s on first use).
struct WarmingProgressView: View {
    let message: String
    var warmupDelay: Double = 4.0
    @State private var warming = false

    var body: some View {
        VStack(spacing: 16) {
            ProgressView()
                .scaleEffect(1.2)
            Text(warming ? "Starting service…" : message)
                .font(.headline)
                .foregroundColor(.secondary)
            if warming {
                Text("The server was idle and is waking up — this can take ~20s on first use.")
                    .font(.caption)
                    .foregroundColor(.secondary)
                    .multilineTextAlignment(.center)
                    .padding(.horizontal, 32)
            }
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .task {
            try? await Task.sleep(nanoseconds: UInt64(warmupDelay * 1_000_000_000))
            withAnimation { warming = true }
        }
    }
}

// MARK: - Document Errors

enum DocumentError: LocalizedError {
    case invalidURL
    case invalidResponse
    case invalidData
    case httpError(Int)
    case networkError
    
    var errorDescription: String? {
        switch self {
        case .invalidURL:
            return "Invalid document URL"
        case .invalidResponse:
            return "Invalid response from server"
        case .invalidData:
            return "Invalid data received"
        case .httpError(let code):
            return "HTTP error: \(code)"
        case .networkError:
            return "Network connection error"
        }
    }
}

// MARK: - Preview

#Preview {
    DocumentDetailView(article: ArticleData(
        url: "https://example.com/article",
        title: "Sample Document",
        domain: "example.com",
        content: "This is a sample document content.",
        metadata: ArticleMetadata(description: "A sample document for preview")
    ))
}

