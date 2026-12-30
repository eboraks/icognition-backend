//
//  LibraryView.swift
//  iso-app
//
//  Main library view for displaying saved articles with search and filtering
//

import SwiftUI
import os.log
import TreePicker

/// Main library view for displaying saved articles with search and filtering
struct LibraryView: View {
    @StateObject private var contentProcessor = ContentProcessor.shared
    @StateObject private var contentManager = ContentManager.shared

    // Offline-first: Core Data (contentManager.articles) is the source of truth;
    // backend documents enrich/merge on top when the backend is reachable.
    @State private var backendDocuments: [ArticleData] = []
    @State private var documents: [ArticleData] = []   // merged (local + backend)
    @State private var filteredArticles: [ArticleData] = []
    @State private var isLoading = false
    @State private var isSyncing = false
    @State private var isOnline = false
    @State private var searchText = ""
    @State private var showingEntityTreeFilter = false
    @State private var selectedArticle: ArticleData?
    @State private var showingDebugFiles = false
    @State private var showingChats = false
    @State private var entityTree: EntityTreeResponse?
    @State private var selectedEntityIds: Set<Int> = []
    @State private var showNewslettersOnly = false

    private var newsletterCount: Int {
        documents.filter { $0.isNewsletter }.count
    }

    /// Local articles not yet pushed to the backend (Unsynced).
    private var unsyncedCount: Int {
        contentManager.articles.filter { $0.backendBookmarkId == nil }.count
    }
    
    var body: some View {
        NavigationView {
            VStack(spacing: 0) {
                // App Header with Logo and User Menu
                AppHeaderView()
                
                // Custom Header "My Library" - reduced size
                HStack {
                    Text("My Library")
                        .font(.title2)
                        .fontWeight(.bold)
                    Spacer()

                    // Library-wide chat + past conversations (previously the Q&A tab).
                    Button(action: { showingChats = true }) {
                        Image(systemName: "bubble.left.and.bubble.right")
                            .foregroundColor(.blue)
                    }
                    .accessibilityLabel("Chats")
                }
                .padding(.horizontal)
                .padding(.top, 4)
                
                // Filter + Sync Bar
                HStack(spacing: 12) {
                    Button(action: {
                        showingEntityTreeFilter = true
                    }) {
                        VStack(spacing: 4) {
                            Text("Filter")
                                .font(.subheadline)
                                .foregroundColor(.primary)
                            Rectangle()
                                .fill(selectedEntityIds.isEmpty ? Color.clear : Color.blue)
                                .frame(height: 2)
                        }
                    }

                    if newsletterCount > 0 {
                        Button(action: {
                            showNewslettersOnly.toggle()
                        }) {
                            HStack(spacing: 4) {
                                Image(systemName: "envelope.fill")
                                    .font(.caption2)
                                Text("Newsletters (\(newsletterCount))")
                                    .font(.caption)
                                    .fontWeight(.medium)
                            }
                            .padding(.horizontal, 10)
                            .padding(.vertical, 5)
                            .background(showNewslettersOnly ? Color.indigo : Color(.secondarySystemBackground))
                            .foregroundColor(showNewslettersOnly ? .white : .indigo)
                            .clipShape(Capsule())
                        }
                    }

                    Spacer()

                    // Connection status
                    HStack(spacing: 6) {
                        Circle()
                            .fill(isOnline ? Color.green : Color.gray)
                            .frame(width: 8, height: 8)
                        Text(isOnline ? "Online" : "Offline")
                            .font(.caption)
                            .foregroundColor(.secondary)
                    }

                    // Sync button (badge shows count of Unsynced local articles)
                    Button(action: {
                        Task { await syncNow() }
                    }) {
                        HStack(spacing: 4) {
                            if isSyncing {
                                ProgressView().scaleEffect(0.7)
                            } else {
                                Image(systemName: "arrow.triangle.2.circlepath")
                            }
                            if unsyncedCount > 0 {
                                Text("\(unsyncedCount)")
                                    .font(.caption)
                                    .fontWeight(.semibold)
                            }
                            Text("Sync")
                                .font(.subheadline)
                        }
                        .foregroundColor(isOnline && !isSyncing ? .blue : .secondary)
                    }
                    .disabled(!isOnline || isSyncing)
                }
                .padding(.horizontal)
                .padding(.vertical, 8)
                
                Divider()
                
                // Content
                if isLoading {
                    loadingView
                } else if filteredArticles.isEmpty {
                    emptyStateView
                } else {
                    articlesList
                }
            }
            .navigationBarHidden(true) // Hide default navigation bar
            .sheet(isPresented: $showingChats) {
                ChatSessionListView(isModal: true)
            }
            .sheet(isPresented: $showingEntityTreeFilter) {
                NavigationStack {
                    EntityTreeFilterView(
                        selectedEntityIds: $selectedEntityIds,
                        isPresented: $showingEntityTreeFilter
                    )
                }
            }
            .sheet(item: $selectedArticle) { article in
                DocumentDetailView(article: article)
            }
            .onAppear {
                loadLocalCacheImmediately()
                Task {
                    await refreshLibrary()
                    await fetchEntityTree()
                }
            }
            .refreshable {
                await refreshLibrary()
            }
            .onReceive(contentManager.$articles) { newArticles in
                // A new capture (or sync) updated Core Data — remerge immediately.
                rebuildAndFilter(local: newArticles)
            }
            .onChange(of: searchText) { _ in
                filterArticles()
            }
            .onChange(of: selectedEntityIds) { _ in
                filterArticles()
            }
            .onChange(of: showNewslettersOnly) { _ in
                filterArticles()
            }
        }
    }
    
    // MARK: - Articles List
    
    private var articlesList: some View {
        List {
            ForEach(filteredArticles, id: \.url) { article in
                ArticleCardView(article: article) {
                    AppLogger.ui("Article tapped - \(article.title)", level: .info)
                    selectedArticle = article
                }
                .listRowSeparator(.hidden)
                .listRowInsets(EdgeInsets(top: 8, leading: 16, bottom: 8, trailing: 16))
                .swipeActions(edge: .trailing, allowsFullSwipe: false) {
                    Button("Delete") {
                        Task {
                            await deleteArticleAsync(article)
                        }
                    }
                    .tint(.red)
                }
            }
        }
        .listStyle(PlainListStyle())
        .refreshable {
            await refreshLibrary()
        }
    }
    
    // MARK: - Loading View
    
    private var loadingView: some View {
        VStack(spacing: 16) {
            ProgressView()
                .scaleEffect(1.2)
            
            Text("Loading articles...")
                .font(.subheadline)
                .foregroundColor(.secondary)
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity)
    }
    
    // MARK: - Empty State View
    
    private var emptyStateView: some View {
        VStack(spacing: 20) {
            Image(systemName: "doc.text")
                .font(.system(size: 60))
                .foregroundColor(.secondary)
            
            VStack(spacing: 8) {
                Text("No Articles Found")
                    .font(.title2)
                    .fontWeight(.semibold)
                
                Text("Use the Share Extension to save articles and URLs")
                    .font(.body)
                    .foregroundColor(.secondary)
                    .multilineTextAlignment(.center)
            }
            
            Button("Refresh") {
                refreshContent()
            }
            .buttonStyle(.borderedProminent)
        }
        .padding()
        .frame(maxWidth: .infinity, maxHeight: .infinity)
    }
    
    // MARK: - Helper Methods
    
    /// Hydrate backend articles & entity tree from on-device cache immediately on appear
    /// so the library is usable with zero delay, including when completely offline.
    private func loadLocalCacheImmediately() {
        let cachedArticles = LocalCacheStore.shared.loadBackendArticles()
        if !cachedArticles.isEmpty {
            backendDocuments = cachedArticles
        }
        if entityTree == nil, let cachedTree = LocalCacheStore.shared.loadEntityTree() {
            entityTree = cachedTree
        }
        rebuildAndFilter()
    }

    /// Offline-first refresh: Core Data + on-device cached backend articles are always
    /// shown immediately; fresh backend data merges on top and persists locally when online.
    private func refreshLibrary() async {
        // 1. Local Core Data + local disk cache are always loaded first.
        contentManager.loadArticles()
        let cachedBackend = LocalCacheStore.shared.loadBackendArticles()
        await MainActor.run {
            if self.backendDocuments.isEmpty && !cachedBackend.isEmpty {
                self.backendDocuments = cachedBackend
            }
            self.rebuildAndFilter()
        }

        // 2. Probe connectivity; only pull the backend when it's reachable.
        let (online, _) = await NetworkConnectivityTest.shared.testCurrentBackend()
        await MainActor.run { self.isOnline = online }

        guard online else {
            AppLogger.ui("LibraryView: offline — showing local Core Data + \(backendDocuments.count) cached backend articles", level: .info)
            await MainActor.run { rebuildAndFilter() }
            return
        }

        // Only show blocking spinner when nothing is cached yet
        await MainActor.run {
            if self.documents.isEmpty {
                self.isLoading = true
            }
        }

        if let fetched = await DocumentsAPIService.shared.fetchAllDocumentsResult() {
            let converted = fetched.map { DocumentsAPIService.shared.convertToArticleData($0) }
            LocalCacheStore.shared.saveBackendArticles(converted)
            // Read back merged snapshot (preserves any richer per-doc AI markdown)
            let persisted = LocalCacheStore.shared.loadBackendArticles()
            await MainActor.run {
                self.backendDocuments = persisted.isEmpty ? converted : persisted
                AppLogger.ui("LibraryView: fetched & saved \(self.backendDocuments.count) backend docs locally; \(contentManager.articles.count) local captures", level: .info)
                self.isLoading = false
                self.rebuildAndFilter()
            }

            // Also keep recent chat sessions & messages synced locally for offline reading
            Task.detached(priority: .utility) {
                await ChatStore.syncChatsToLocalCache()
            }
        } else {
            await MainActor.run {
                self.isLoading = false
                self.rebuildAndFilter()
            }
        }
    }

    /// Merge local (Core Data) + backend articles, deduped by canonical URL.
    /// Backend wins on collision (it carries AI content + document id); local-only
    /// (Unsynced) articles are preserved so captures show even before syncing.
    private func mergeArticles(local: [ArticleData], backend: [ArticleData]) -> [ArticleData] {
        var byKey: [String: ArticleData] = [:]
        for a in local { byKey[URLCanonical.clean(a.url)] = a }
        for b in backend { byKey[URLCanonical.clean(b.url)] = b }
        return Array(byKey.values)
    }

    /// Recompute the merged list and reapply search/entity filters.
    private func rebuildAndFilter(local: [ArticleData]? = nil) {
        let localArticles = local ?? contentManager.articles
        documents = mergeArticles(local: localArticles, backend: backendDocuments)
        filterArticles()
    }

    /// Manually upload all Unsynced local articles to the backend, then refresh.
    private func syncNow() async {
        guard isOnline, !isSyncing else { return }
        await MainActor.run { isSyncing = true }
        AppLogger.ui("LibraryView: manual sync started (\(unsyncedCount) unsynced)", level: .info)
        await BackendSyncService.shared.syncAllArticles()
        await refreshLibrary()
        await MainActor.run { isSyncing = false }
        AppLogger.ui("LibraryView: manual sync finished", level: .info)
    }
    
    /// Fetch entity tree from backend for filtering and persist locally
    private func fetchEntityTree() async {
        if let treeResponse = await EntityTreeAPIService.shared.fetchEntityTree() {
            LocalCacheStore.shared.saveEntityTree(treeResponse)
            await MainActor.run {
                self.entityTree = treeResponse
            }
        }
    }
    
    private func filterArticles() {
        var filtered = documents

        if showNewslettersOnly {
            filtered = filtered.filter { $0.isNewsletter }
        }

        if !searchText.isEmpty {
            filtered = filtered.filter { article in
                article.title.localizedCaseInsensitiveContains(searchText) ||
                article.domain.localizedCaseInsensitiveContains(searchText) ||
                article.displayTags.contains(where: { $0.localizedCaseInsensitiveContains(searchText) })
            }
        }
        
        // Apply entity tree filter
        if !selectedEntityIds.isEmpty {
            // Collect all document IDs from selected entities
            var documentIdsToInclude: Set<Int> = []
            
            func collectDocumentIds(from nodes: [EntityTreeNode]) {
                for node in nodes {
                    if let data = node.data, selectedEntityIds.contains(data.entityId) {
                        documentIdsToInclude.formUnion(data.documentIds)
                    }
                    if let children = node.children {
                        collectDocumentIds(from: children)
                    }
                }
            }
            
            if let tree = entityTree {
                collectDocumentIds(from: tree.tree)
            }
            
            // Filter documents by document IDs
            if !documentIdsToInclude.isEmpty {
                filtered = filtered.filter { article in
                    if let docIdString = article.backendDocumentId,
                       let docId = Int(docIdString) {
                        return documentIdsToInclude.contains(docId)
                    }
                    return false
                }
            }
        }
        
        // Apply sorting - always sort by newest first (default)
        filtered.sort { $0.savedAt > $1.savedAt }
        
        filteredArticles = filtered
    }
    
    private func refreshContent() {
        Task {
            await refreshLibrary()
        }
    }
    
    private func deleteArticleAsync(_ article: ArticleData) async {
        LocalCacheStore.shared.removeCachedArticle(url: article.url)
        await MainActor.run {
            backendDocuments.removeAll { URLCanonical.clean($0.url) == URLCanonical.clean(article.url) }
            documents.removeAll { $0.url == article.url }
            filterArticles()
        }
    }
}

// MARK: - Article Card View (New Design)

struct ArticleCardView: View {
    let article: ArticleData
    let onTap: () -> Void

    var body: some View {
        Button(action: onTap) {
            HStack(alignment: .top, spacing: 12) {
                // Icon
                Image(systemName: article.isNewsletter ? "envelope.fill" : "globe")
                    .font(.system(size: 18))
                    .foregroundColor(article.isNewsletter ? .indigo : .secondary)
                    .frame(width: 24, height: 24)
                    .padding(.top, 2)

                // Content
                VStack(alignment: .leading, spacing: 6) {
                    Text(article.title)
                        .font(.headline)
                        .fontWeight(.semibold)
                        .lineLimit(2)
                        .foregroundColor(.primary)

                    if article.isNewsletter || !article.displayTags.isEmpty {
                        ScrollView(.horizontal, showsIndicators: false) {
                            HStack(spacing: 6) {
                                if article.isNewsletter {
                                    Text("Newsletter")
                                        .font(.caption2)
                                        .fontWeight(.semibold)
                                        .padding(.horizontal, 7)
                                        .padding(.vertical, 2)
                                        .background(Color.indigo.opacity(0.12))
                                        .foregroundColor(.indigo)
                                        .clipShape(Capsule())
                                }
                                ForEach(article.displayTags, id: \.self) { tag in
                                    Text(tag)
                                        .font(.caption2)
                                        .fontWeight(.medium)
                                        .padding(.horizontal, 7)
                                        .padding(.vertical, 2)
                                        .background(Color(.secondarySystemBackground))
                                        .foregroundColor(.secondary)
                                        .clipShape(Capsule())
                                }
                            }
                        }
                    }

                    if let desc = article.metadata?.description, !desc.isEmpty {
                        Text(desc)
                            .font(.caption)
                            .foregroundColor(.secondary)
                            .lineLimit(2)
                    }

                    HStack(spacing: 6) {
                        Text(article.domain)
                            .font(.caption)
                            .fontWeight(.medium)
                            .foregroundColor(.blue)
                            .lineLimit(1)

                        Text("•")
                            .font(.caption)
                            .foregroundColor(.secondary)

                        Text(article.savedAt, formatter: dateFormatter)
                            .font(.caption)
                            .foregroundColor(.secondary)
                    }
                }
            }
            .padding()
            .background(Color.white)
            .cornerRadius(8)
            .shadow(color: Color.black.opacity(0.05), radius: 2, x: 0, y: 1)
            .overlay(
                RoundedRectangle(cornerRadius: 8)
                    .stroke(Color(.systemGray5), lineWidth: 1)
            )
        }
        .buttonStyle(PlainButtonStyle())
    }

    private var dateFormatter: DateFormatter {
        let formatter = DateFormatter()
        formatter.dateStyle = .short
        return formatter
    }
}

// MARK: - Preview

#Preview {
    LibraryView()
}
