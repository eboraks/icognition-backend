//
//  AIContentCacheService.swift
//  iso-app
//
//  Local on-device persistence for backend articles, AI insights, entity tree,
//  chat sessions, and chat messages (offline-first).
//

import Foundation
import os.log

// MARK: - Local Cache Store (Disk-Backed, Environment-Scoped)

struct LocalCacheStats {
    let articleCount: Int
    let chatSessionCount: Int
    let chatMessageCount: Int
    let totalBytes: Int64

    var formattedSize: String {
        ByteCountFormatter.string(fromByteCount: totalBytes, countStyle: .file)
    }
}

/// Persists backend-synced articles, AI markdown, entity tree, chat sessions,
/// and chat messages locally in Application Support so they remain available
/// immediately on launch and fully offline.
final class LocalCacheStore {
    static let shared = LocalCacheStore()

    private let queue = DispatchQueue(label: "com.icognition.localCacheStore", qos: .userInitiated)
    private let fileManager = FileManager.default

    private init() {}

    // MARK: - Paths

    private var environmentFolderName: String {
        let raw = BackendEnvironmentManager.shared.currentEnvironment.rawValue
        let safe = raw.replacingOccurrences(of: "[^A-Za-z0-9_-]", with: "_", options: .regularExpression)
        return safe.isEmpty ? "default" : safe
    }

    private func baseDirectoryURL() -> URL? {
        guard let appSupport = fileManager.urls(for: .applicationSupportDirectory, in: .userDomainMask).first else {
            return nil
        }
        let dir = appSupport
            .appendingPathComponent("iCognitionLocalCache", isDirectory: true)
            .appendingPathComponent(environmentFolderName, isDirectory: true)

        if !fileManager.fileExists(atPath: dir.path) {
            do {
                try fileManager.createDirectory(at: dir, withIntermediateDirectories: true)
                var mutableDir = dir
                var resourceValues = URLResourceValues()
                resourceValues.isExcludedFromBackup = true
                try? mutableDir.setResourceValues(resourceValues)
            } catch {
                AppLogger.storage("LocalCacheStore: failed to create directory: \(error.localizedDescription)", level: .error)
                return nil
            }
        }
        return dir
    }

    private func subdirectoryURL(_ name: String) -> URL? {
        guard let base = baseDirectoryURL() else { return nil }
        let sub = base.appendingPathComponent(name, isDirectory: true)
        if !fileManager.fileExists(atPath: sub.path) {
            try? fileManager.createDirectory(at: sub, withIntermediateDirectories: true)
        }
        return sub
    }

    private func articlesFileURL() -> URL? {
        baseDirectoryURL()?.appendingPathComponent("articles.json")
    }

    private func readOverridesFileURL() -> URL? {
        baseDirectoryURL()?.appendingPathComponent("read_overrides.json")
    }

    private func entityTreeFileURL() -> URL? {
        baseDirectoryURL()?.appendingPathComponent("entity_tree.json")
    }

    private func chatSessionsFileURL() -> URL? {
        baseDirectoryURL()?.appendingPathComponent("chat_sessions.json")
    }

    private func chatMessagesFileURL(sessionId: Int) -> URL? {
        subdirectoryURL("chat_messages")?.appendingPathComponent("session_\(sessionId).json")
    }

    private func markdownFileURL(documentId: String) -> URL? {
        let safeId = documentId.replacingOccurrences(of: "[^A-Za-z0-9_-]", with: "_", options: .regularExpression)
        return subdirectoryURL("article_markdown")?.appendingPathComponent("doc_\(safeId).md")
    }

    private func makeEncoder() -> JSONEncoder {
        let encoder = JSONEncoder()
        encoder.dateEncodingStrategy = .iso8601
        return encoder
    }

    private func makeDecoder() -> JSONDecoder {
        let decoder = JSONDecoder()
        decoder.dateDecodingStrategy = .iso8601
        return decoder
    }

    // MARK: - Backend Articles

    func loadBackendArticles() -> [ArticleData] {
        queue.sync {
            loadBackendArticlesUnlocked()
        }
    }

    private func loadBackendArticlesUnlocked() -> [ArticleData] {
        guard let url = articlesFileURL(),
              let data = try? Data(contentsOf: url) else {
            return []
        }
        do {
            return try makeDecoder().decode([ArticleData].self, from: data)
        } catch {
            AppLogger.storage("LocalCacheStore: failed to decode articles.json: \(error.localizedDescription)", level: .error)
            return []
        }
    }

    /// Persist backend articles locally, preserving any already-cached AI markdown
    /// if an incoming list entry omits it.
    func saveBackendArticles(_ articles: [ArticleData]) {
        queue.sync {
            let existing = loadBackendArticlesUnlocked()
            var existingMarkdownByDocId: [String: String] = [:]
            for item in existing {
                if let docId = item.backendDocumentId,
                   let md = item.aiMarkdownContent,
                   !md.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
                    existingMarkdownByDocId[docId] = md
                }
            }

            let readOverrides = loadReadOverridesUnlocked()

            let merged: [ArticleData] = articles.map { item in
                let hasIncomingMD = !(item.aiMarkdownContent?.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty ?? true)
                let resolvedMD: String?
                if hasIncomingMD {
                    resolvedMD = item.aiMarkdownContent
                } else if let docId = item.backendDocumentId, let cachedMD = existingMarkdownByDocId[docId] {
                    resolvedMD = cachedMD
                } else {
                    resolvedMD = item.aiMarkdownContent
                }

                // Preserve local offline read timestamp if backend hasn't synced it yet
                let canonicalKey = URLCanonical.clean(item.url)
                let resolvedOpenedAt = item.openedAt ?? readOverrides[canonicalKey]

                if resolvedMD == item.aiMarkdownContent && resolvedOpenedAt == item.openedAt {
                    return item
                }
                return ArticleData(
                    url: item.url,
                    title: item.title,
                    domain: item.domain,
                    content: item.content,
                    metadata: item.metadata,
                    savedAt: item.savedAt,
                    backendBookmarkId: item.backendBookmarkId,
                    backendDocumentId: item.backendDocumentId,
                    aiMarkdownContent: resolvedMD,
                    htmlFilePath: item.htmlFilePath,
                    hasLocalHTML: item.hasLocalHTML,
                    contentSource: item.contentSource,
                    newsletterCategory: item.newsletterCategory,
                    newsletterSources: item.newsletterSources,
                    tags: item.tags,
                    openedAt: resolvedOpenedAt
                )
            }

            writeBackendArticlesUnlocked(merged)
        }
    }

    /// Update the local read/unread state for an article (works immediately offline and online).
    func updateArticleOpenedAt(url articleURL: String, documentId: String?, openedAt: Date?) {
        queue.sync {
            let targetKey = URLCanonical.clean(articleURL)

            var overrides = loadReadOverridesUnlocked()
            if let openedAt {
                overrides[targetKey] = openedAt
            } else {
                overrides.removeValue(forKey: targetKey)
            }
            writeReadOverridesUnlocked(overrides)

            var articles = loadBackendArticlesUnlocked()
            var changed = false
            for idx in articles.indices {
                let matchesURL = URLCanonical.clean(articles[idx].url) == targetKey
                let matchesDoc = documentId != nil && articles[idx].backendDocumentId == documentId
                if matchesURL || matchesDoc {
                    articles[idx] = articles[idx].withOpenedAt(openedAt)
                    changed = true
                }
            }
            if changed {
                writeBackendArticlesUnlocked(articles)
            }
        }
    }

    /// Returns locally recorded read timestamps keyed by canonical URL (for offline captures too).
    func loadReadOverrides() -> [String: Date] {
        queue.sync {
            loadReadOverridesUnlocked()
        }
    }

    private func loadReadOverridesUnlocked() -> [String: Date] {
        guard let url = readOverridesFileURL(),
              let data = try? Data(contentsOf: url),
              let decoded = try? makeDecoder().decode([String: Date].self, from: data) else {
            return [:]
        }
        return decoded
    }

    private func writeReadOverridesUnlocked(_ overrides: [String: Date]) {
        guard let url = readOverridesFileURL(),
              let data = try? makeEncoder().encode(overrides) else {
            return
        }
        try? data.write(to: url, options: .atomic)
    }

    private func writeBackendArticlesUnlocked(_ articles: [ArticleData]) {
        guard let url = articlesFileURL() else { return }
        do {
            let data = try makeEncoder().encode(articles)
            try data.write(to: url, options: .atomic)
            AppLogger.storage("LocalCacheStore: saved \(articles.count) backend articles locally", level: .debug)
        } catch {
            AppLogger.storage("LocalCacheStore: failed to save articles.json: \(error.localizedDescription)", level: .error)
        }
    }

    func removeCachedArticle(url articleURL: String) {
        queue.sync {
            let targetKey = URLCanonical.clean(articleURL)
            var current = loadBackendArticlesUnlocked()
            let removed = current.filter { URLCanonical.clean($0.url) == targetKey }
            current.removeAll { URLCanonical.clean($0.url) == targetKey }
            writeBackendArticlesUnlocked(current)

            for item in removed {
                if let docId = item.backendDocumentId, let mdURL = markdownFileURL(documentId: docId) {
                    try? fileManager.removeItem(at: mdURL)
                }
            }
        }
    }

    // MARK: - Per-Document AI Markdown

    func loadArticleMarkdown(documentId: String) -> String? {
        queue.sync {
            if let mdURL = markdownFileURL(documentId: documentId),
               let text = try? String(contentsOf: mdURL, encoding: .utf8),
               !text.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
                return text
            }
            // Fallback to articles.json snapshot
            let articles = loadBackendArticlesUnlocked()
            if let match = articles.first(where: { $0.backendDocumentId == documentId }),
               let md = match.aiMarkdownContent,
               !md.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
                return md
            }
            return nil
        }
    }

    func saveArticleMarkdown(documentId: String, markdown: String) {
        let trimmed = markdown.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return }
        queue.sync {
            if let mdURL = markdownFileURL(documentId: documentId) {
                try? markdown.write(to: mdURL, atomically: true, encoding: .utf8)
            }
            // Also keep the article snapshot in sync if present
            var articles = loadBackendArticlesUnlocked()
            if let idx = articles.firstIndex(where: { $0.backendDocumentId == documentId }) {
                let old = articles[idx]
                if old.aiMarkdownContent != markdown {
                    articles[idx] = ArticleData(
                        url: old.url,
                        title: old.title,
                        domain: old.domain,
                        content: old.content,
                        metadata: old.metadata,
                        savedAt: old.savedAt,
                        backendBookmarkId: old.backendBookmarkId,
                        backendDocumentId: old.backendDocumentId,
                        aiMarkdownContent: markdown,
                        htmlFilePath: old.htmlFilePath,
                        hasLocalHTML: old.hasLocalHTML,
                        contentSource: old.contentSource,
                        newsletterCategory: old.newsletterCategory,
                        newsletterSources: old.newsletterSources,
                        tags: old.tags,
                        openedAt: old.openedAt
                    )
                    writeBackendArticlesUnlocked(articles)
                }
            }
        }
    }

    func removeArticleMarkdown(documentId: String) {
        queue.sync {
            if let mdURL = markdownFileURL(documentId: documentId) {
                try? fileManager.removeItem(at: mdURL)
            }
        }
    }

    // MARK: - Entity Tree

    func loadEntityTree() -> EntityTreeResponse? {
        queue.sync {
            guard let url = entityTreeFileURL(),
                  let data = try? Data(contentsOf: url) else {
                return nil
            }
            return try? makeDecoder().decode(EntityTreeResponse.self, from: data)
        }
    }

    func saveEntityTree(_ tree: EntityTreeResponse) {
        queue.sync {
            guard let url = entityTreeFileURL() else { return }
            if let data = try? makeEncoder().encode(tree) {
                try? data.write(to: url, options: .atomic)
            }
        }
    }

    // MARK: - Chat Sessions

    func loadChatSessions() -> [ICChatSession] {
        queue.sync {
            loadChatSessionsUnlocked()
        }
    }

    private func loadChatSessionsUnlocked() -> [ICChatSession] {
        guard let url = chatSessionsFileURL(),
              let data = try? Data(contentsOf: url) else {
            return []
        }
        do {
            let decoded = try makeDecoder().decode([ICChatSession].self, from: data)
            return decoded.sorted { $0.updatedAt > $1.updatedAt }
        } catch {
            AppLogger.storage("LocalCacheStore: failed to decode chat_sessions.json: \(error.localizedDescription)", level: .error)
            return []
        }
    }

    func saveChatSessions(_ sessions: [ICChatSession]) {
        queue.sync {
            writeChatSessionsUnlocked(sessions.sorted { $0.updatedAt > $1.updatedAt })
        }
    }

    func upsertChatSession(_ session: ICChatSession) {
        queue.sync {
            var current = loadChatSessionsUnlocked()
            if let idx = current.firstIndex(where: { $0.id == session.id }) {
                current[idx] = session
            } else {
                current.insert(session, at: 0)
            }
            writeChatSessionsUnlocked(current.sorted { $0.updatedAt > $1.updatedAt })
        }
    }

    func deleteChatSession(id: Int) {
        queue.sync {
            var current = loadChatSessionsUnlocked()
            current.removeAll { $0.id == id }
            writeChatSessionsUnlocked(current)
            if let msgURL = chatMessagesFileURL(sessionId: id) {
                try? fileManager.removeItem(at: msgURL)
            }
        }
    }

    private func writeChatSessionsUnlocked(_ sessions: [ICChatSession]) {
        guard let url = chatSessionsFileURL() else { return }
        do {
            let data = try makeEncoder().encode(sessions)
            try data.write(to: url, options: .atomic)
            AppLogger.storage("LocalCacheStore: saved \(sessions.count) chat sessions locally", level: .debug)
        } catch {
            AppLogger.storage("LocalCacheStore: failed to save chat_sessions.json: \(error.localizedDescription)", level: .error)
        }
    }

    // MARK: - Chat Messages

    func loadChatMessages(sessionId: Int) -> [ICChatMessage] {
        queue.sync {
            guard let url = chatMessagesFileURL(sessionId: sessionId),
                  let data = try? Data(contentsOf: url) else {
                return []
            }
            do {
                return try makeDecoder().decode([ICChatMessage].self, from: data)
            } catch {
                AppLogger.storage("LocalCacheStore: failed to decode messages for session \(sessionId): \(error.localizedDescription)", level: .error)
                return []
            }
        }
    }

    func saveChatMessages(_ messages: [ICChatMessage], forSessionId sessionId: Int) {
        // Persist only authoritative messages (exclude temporary id <= 0 streaming/welcome placeholders)
        let persisted = messages.filter { $0.id > 0 }
        queue.sync {
            guard let url = chatMessagesFileURL(sessionId: sessionId) else { return }
            do {
                let data = try makeEncoder().encode(persisted)
                try data.write(to: url, options: .atomic)
                AppLogger.storage("LocalCacheStore: saved \(persisted.count) messages for session \(sessionId)", level: .debug)
            } catch {
                AppLogger.storage("LocalCacheStore: failed to save messages for session \(sessionId): \(error.localizedDescription)", level: .error)
            }
        }
    }

    /// Last-modified timestamp of the local message file for a session (nil if not cached yet).
    func cachedMessagesModifiedAt(sessionId: Int) -> Date? {
        queue.sync {
            guard let url = chatMessagesFileURL(sessionId: sessionId),
                  let attrs = try? fileManager.attributesOfItem(atPath: url.path) else {
                return nil
            }
            return attrs[.modificationDate] as? Date
        }
    }

    // MARK: - Maintenance & Stats

    func stats() -> LocalCacheStats {
        queue.sync {
            let articles = loadBackendArticlesUnlocked()
            let sessions = loadChatSessionsUnlocked()

            var messageCount = 0
            if let msgDir = subdirectoryURL("chat_messages"),
               let files = try? fileManager.contentsOfDirectory(at: msgDir, includingPropertiesForKeys: nil) {
                let decoder = makeDecoder()
                for file in files where file.pathExtension == "json" {
                    if let data = try? Data(contentsOf: file),
                       let msgs = try? decoder.decode([ICChatMessage].self, from: data) {
                        messageCount += msgs.count
                    }
                }
            }

            var totalBytes: Int64 = 0
            if let base = baseDirectoryURL(),
               let enumerator = fileManager.enumerator(
                   at: base,
                   includingPropertiesForKeys: [.fileSizeKey],
                   options: [.skipsHiddenFiles]
               ) {
                for case let fileURL as URL in enumerator {
                    if let values = try? fileURL.resourceValues(forKeys: [.fileSizeKey]),
                       let size = values.fileSize {
                        totalBytes += Int64(size)
                    }
                }
            }

            return LocalCacheStats(
                articleCount: articles.count,
                chatSessionCount: sessions.count,
                chatMessageCount: messageCount,
                totalBytes: totalBytes
            )
        }
    }

    /// Removes all cached backend articles, markdown, entity trees, and chats for the current environment.
    func clearCurrentEnvironment() {
        queue.sync {
            if let base = baseDirectoryURL() {
                try? fileManager.removeItem(at: base)
                AppLogger.storage("LocalCacheStore: cleared local cache for \(environmentFolderName)", level: .info)
            }
        }
    }

    /// Removes all cached backend data across all environments (e.g. on sign-out).
    func clearAllEnvironments() {
        queue.sync {
            if let appSupport = fileManager.urls(for: .applicationSupportDirectory, in: .userDomainMask).first {
                let root = appSupport.appendingPathComponent("iCognitionLocalCache", isDirectory: true)
                try? fileManager.removeItem(at: root)
                AppLogger.storage("LocalCacheStore: cleared all local caches across environments", level: .info)
            }
        }
    }
}

// MARK: - AIContentCacheService (Unified with LocalCacheStore)

/// Service for pre-fetching and caching AI-generated summaries and bullet points locally.
class AIContentCacheService {
    static let shared = AIContentCacheService()

    private let cacheKey = "ai_content_cache"
    private let sharedDefaults = UserDefaults(suiteName: "group.com.icognition.app")

    private init() {}

    // MARK: - Cached Content Model

    /// Cached AI content structure
    struct CachedAIContent: Codable {
        let documentId: String
        let markdownContent: String?
        let cachedAt: Date
        let expiresAt: Date
    }

    // MARK: - Cache Operations

    /// Pre-fetch AI content and persist locally
    func prefetchAndCache(documentId: String) async {
        if let cached = getCachedContent(documentId: documentId),
           let md = cached.markdownContent,
           !md.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
            AppLogger.ai("Using cached AI content for \(documentId)", level: .info)
            return
        }

        AppLogger.ai("Fetching AI content for document \(documentId)", level: .info)

        if let documentData = await DocumentAPIService.shared.fetchDocument(documentId: documentId),
           let md = documentData.aiMarkdownContent,
           !md.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
            saveMarkdown(documentId: documentId, markdown: md)
            AppLogger.ai("Cached AI content for \(documentId)", level: .info)
        } else {
            AppLogger.ai("Failed to fetch AI content for \(documentId)", level: .warning)
        }
    }

    /// Save AI markdown directly into persistent on-device storage
    func saveMarkdown(documentId: String, markdown: String) {
        LocalCacheStore.shared.saveArticleMarkdown(documentId: documentId, markdown: markdown)
    }

    /// Get cached content if available locally (disk-backed, falls back to legacy UserDefaults)
    func getCachedContent(documentId: String) -> CachedAIContent? {
        if let markdown = LocalCacheStore.shared.loadArticleMarkdown(documentId: documentId) {
            return CachedAIContent(
                documentId: documentId,
                markdownContent: markdown,
                cachedAt: Date(),
                expiresAt: Date.distantFuture
            )
        }

        // Legacy fallback from UserDefaults (using matching ISO8601 decoder)
        let decoder = JSONDecoder()
        decoder.dateDecodingStrategy = .iso8601
        if let data = sharedDefaults?.data(forKey: "\(cacheKey)_\(documentId)"),
           let cached = try? decoder.decode(CachedAIContent.self, from: data),
           let md = cached.markdownContent,
           !md.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
            LocalCacheStore.shared.saveArticleMarkdown(documentId: documentId, markdown: md)
            sharedDefaults?.removeObject(forKey: "\(cacheKey)_\(documentId)")
            return cached
        }
        return nil
    }

    /// Clear cache for specific document
    func clearCache(documentId: String) {
        LocalCacheStore.shared.removeArticleMarkdown(documentId: documentId)
        sharedDefaults?.removeObject(forKey: "\(cacheKey)_\(documentId)")
        AppLogger.ai("Cleared cache for document \(documentId)", level: .debug)
    }

    /// Clear all cached content
    func clearAllCache() {
        LocalCacheStore.shared.clearCurrentEnvironment()
        if let defaults = sharedDefaults {
            let cacheKeys = defaults.dictionaryRepresentation().keys.filter { $0.hasPrefix(cacheKey) }
            for key in cacheKeys {
                defaults.removeObject(forKey: key)
            }
        }
        AppLogger.ai("Cleared all cached AI content", level: .info)
    }

    // MARK: - Batch Operations

    /// Batch pre-fetch for articles missing local AI markdown
    func prefetchAllArticles(articles: [ArticleData]) async {
        let articlesNeedingCache = articles.filter { article in
            guard let docId = article.backendDocumentId else { return false }
            return LocalCacheStore.shared.loadArticleMarkdown(documentId: docId) == nil
        }

        guard !articlesNeedingCache.isEmpty else {
            AppLogger.ai("All articles already cached locally", level: .info)
            return
        }

        AppLogger.ai("Pre-fetching AI content for \(articlesNeedingCache.count) articles", level: .info)

        for (index, article) in articlesNeedingCache.enumerated() {
            if let docId = article.backendDocumentId {
                await prefetchAndCache(documentId: docId)
                if index < articlesNeedingCache.count - 1 {
                    try? await Task.sleep(nanoseconds: 300_000_000)
                }
            }
        }
    }

    // MARK: - Cache Statistics

    func getCacheStatistics() -> (total: Int, expired: Int, valid: Int) {
        let stats = LocalCacheStore.shared.stats()
        return (total: stats.articleCount, expired: 0, valid: stats.articleCount)
    }

    func cleanupExpiredCache() {
        // Disk-backed articles persist offline until refreshed or cleared by the user.
    }
}
