# iOS App Offline-First Sync & Style Plan

This document outlines the implementation plan to convert the iPhone application to an **offline-first local-storage model**, enabling manual/automatic syncing to the local development backend when connected, and updates its visual design to match the modern web application's new styling.

---

## Part 1: Offline-First Architecture & Sync Lifecycle

Currently, the iOS app acts as a thin client that depends on the backend to load and store articles. If the backend is offline (which is the case when you are away from your development computer), the app fails to display saved articles.

We will modify the app to treat **Core Data as the Source of Truth**, storing saved bookmarks and raw HTML contents locally on the device, and syncing them to the backend when a connection is established.

### 1. Data Model Sync States
We will leverage the existing Core Data properties on the `Article` entity to track sync status:
* `backendBookmarkId` (String?): Present if synced.
* `backendDocumentId` (String?): Present if synced and document is created.
* `lastSyncedAt` (Date?): The timestamp of the last successful sync.

Each article card will show one of three sync states:
1. **Unsynced/Local Only**: `backendBookmarkId == nil`.
2. **Synced**: `backendBookmarkId != nil` and `backendDocumentId != nil`.
3. **Syncing**: Currently transferring payload to backend.

```mermaid
stateDiagram-v2
    [*] --> Unsynced: Saved via Share Extension or App
    Unsynced --> Syncing: Connected & Sync Started
    Syncing --> Synced: Sync Success (IDs Saved)
    Syncing --> Unsynced: Sync Failed (Offline/Timeout)
```

---

### 2. Core Components to Modify

#### A. `LibraryView.swift` (Source of Truth change)
* **Current Behavior**: Fetches documents from the backend API via `DocumentsAPIService.shared.fetchAllDocuments()`.
* **Proposed Behavior**: 
  - Change to fetch articles directly from local Core Data using `@FetchRequest` or a reactive binding to `ContentManager.shared.articles`.
  - When the app launches or pull-to-refresh is triggered, reload from Core Data.
  - Implement a connectivity checker using `NetworkConnectivityTest.shared.testCurrentBackend()`.
  - Add a **Sync Status Banner** and a **Sleek Sync Button** to the header.

#### B. `ContentProcessor.swift`
* **Current Behavior**: Automatically calls `syncToBackend(articleData:)` immediately in the background as soon as a shared content item is loaded from the App Group.
* **Proposed Behavior**:
  - Disable automatic background sync on Share Extension processing if the backend server is unreachable.
  - Simply save the article and raw HTML locally to Core Data (the Share Extension already handles writing HTML to the App Group disk cache).
  - Leave the article in the `Unsynced` state.

#### C. `BackendSyncService.swift`
* **Proposed Behavior**:
  - Add `syncAllArticles()` that runs sequentially or concurrently for all unsynced local articles.
  - For each unsynced article:
    1. Read the local HTML content from the App Group disk path (`html_cache/...`).
    2. Call `POST /bookmarks/` sending the URL, title, and HTML content payload.
    3. The backend's `create_bookmark` endpoint will automatically create the bookmark and kick off its background content/entity extraction and embedding tasks.
    4. Save the returned `bookmark_id` and `document_id` to Core Data, updating `lastSyncedAt`.
    5. Trigger `DocumentPollingService.shared.startPolling(documentId:)` to retrieve the generated AI summaries and key points once the backend finishes processing them, saving the resulting Markdown content directly in Core Data so it is accessible offline!

#### D. `DocumentDetailView.swift` (Local HTML Viewer)
* **Proposed Behavior**:
  - If the article is not synced or the backend is offline, load the HTML content from the local App Group disk cache (`html_cache/\(htmlFilePath)`) using `String(contentsOf: url)` and render it in the `Source` tab.
  - This guarantees that the user can read the full text of saved pages offline even before syncing.
  - Display a clean offline info banner: *"AI insights will be generated when you sync this article to your computer."*

---

## Part 2: Visual Style Upgrade (The "New Style")

The web app design system utilizes Aura/Lara flat aesthetics, clean cards, modern typography, and distinctive status badges. We will update the iOS app to match these premium aesthetics.

### 1. Color Palette & Theming
Create a unified color scheme inside the asset catalog or a `Color` extension:
* **Primary Accent (Indigo)**: `#4F46E5` (used for active states, primary buttons, and headers).
* **AI Highlight (Violet)**: `#7C3AED` (used for AI summaries, sparkles, and intelligence features).
* **Background Gray**: `#F9FAFB` (light mode library background) / `#111827` (dark mode slate background).
* **Borders**: `#E5E7EB` (soft separators and card boundaries).

### 2. UI Component Redesigns

#### A. App Header
* Replace the large default title header with a clean, low-height custom bar:
  - **Left**: Mini stylized logo.
  - **Center**: Backend connection status capsule:
    - 🟢 *Connected*
    - ⚪ *Offline Mode*
  - **Right**: Floating **Sync Button** (icon changes to a rotating wheel when syncing) + User Profile Initials Avatar.

#### B. Search Bar
* Redesign search to match the web app's look: a borderless input field nested in a soft-gray rounded capsule with an elegant left search icon.

#### C. Article Cards
* Round card corners to `12pt` with a thin border and a very subtle drop shadow.
* Remove plain gray separators.
* Add **Status Pills**:
  - Unsynced: `Local` (Gray background, border, text).
  - Syncing: `Syncing...` (Blue spinner, animating).
  - Synced: `Synced` (Green checkmark, green text).
* Display the publication date and source domain cleanly in a horizontal metadata bar.

#### D. Document Details Views
* Redesign `DocumentTab` selector as a segmented sliding tab bar with a thin indicator line underneath the active tab.
* In the **Key Points** tab:
  - Present the AI summary inside a card with a subtle gradient background and a sparkling border.
  - Format bullet points with custom chevron list icons instead of default system dots.
* In the **Source** tab:
  - Ensure the embedded `WKWebView` matches the reader stylesheet (margins, line-height, text size, and dark-mode compatibility).

---

## Part 3: Implementation Steps & Phased Plan

### Phase 1: Core Data & Offline Persistence
1. Update `SharedDataManager.swift` and `ContentProcessor.swift` to ensure that raw HTML is always saved to disk, and the Core Data entry is successfully saved offline without attempting immediate network requests.
2. Update `DocumentDetailView.swift` to read local HTML from the App Group container and render it when offline.

### Phase 2: Synchronization Engine
1. Refactor `BackendSyncService.swift` to support batch uploading of local unsynced articles when triggered.
2. Integrate `DocumentPollingService` to fetch and store AI summaries locally on completion of a sync, saving them directly to Core Data.
3. Hook up connection-monitoring tasks that check if the computer's local backend port is available.

### Phase 3: Visual Polish & Redesign
1. Define the color palette assets (`Color.themePrimary`, etc.).
2. Rewrite `LibraryView` to bind to the local Core Data store and display the status indicators.
3. Design and build the top toolbar with the connection state indicator and manual sync triggers.
4. Style cards and detail views to match the premium Aura theme look.
