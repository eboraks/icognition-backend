import { defineStore } from 'pinia'
import { ref, computed } from 'vue'
import { knowledgeService } from '@/services/knowledgeService'
import { useGraphStore } from './graphStore'
import { useChatStore } from './chat_store'
import type { DocumentSummary, ThemeSummary, ResearchSessionSummary } from '@/types/graph'

export interface SourceFolder {
  site_name: string
  count: number
}

export const useHubStore = defineStore('hub', () => {
  const graphStore = useGraphStore()
  const chatStore = useChatStore()

  // Hub-specific state
  const selectedEntityId = ref<number | null>(null)
  const selectedEntityName = ref<string | null>(null)
  const selectedDocumentId = ref<number | null>(null)
  const chatPanelOpen = ref(false)
  const sourceFilter = ref<string | null>(null)
  const sources = ref<SourceFolder[]>([])
  const themeFilter = ref<number | null>(null)
  const themes = ref<ThemeSummary[]>([])
  const researchFilter = ref<number | null>(null)
  const researchSessions = ref<ResearchSessionSummary[]>([])
  const selectedResearchDetail = ref<any>(null)
  const requestChatTab = ref(false)   // Signal for chat panel to switch to chat tab
  const requestDetailsTab = ref(false) // Signal for chat panel to switch to details tab
  const relatedBookmarks = ref<DocumentSummary[]>([])
  const initialLoading = ref(false)

  const hasSelection = computed(() => selectedEntityId.value !== null || selectedDocumentId.value !== null)

  async function loadDiscoveryGraph(source?: string, theme?: number, research?: number) {
    initialLoading.value = true
    try {
      graphStore.resetGraph()
      const params: { source?: string; theme?: number; research?: number; limit?: number } = { limit: 30 }
      if (source) params.source = source
      if (theme) params.theme = theme
      if (research) params.research = research
      const resp = await knowledgeService.getDiscoveryGraph(params)
      const data = resp.data

      graphStore.entities.push(...(data.entities || []))
      graphStore.relationships.push(...(data.relationships || []))
      graphStore.documents.push(...(data.documents || []))
      graphStore.entityDocumentLinks.push(
        ...(data.entity_document_links || []).map(
          (l: any) => ({ entityId: l.entity_id, documentId: l.document_id })
        )
      )
    } catch (err) {
      console.error('Failed to load discovery graph:', err)
    } finally {
      initialLoading.value = false
    }
  }

  async function loadSources() {
    try {
      const resp = await knowledgeService.getDocumentSources()
      sources.value = resp.data.sources
    } catch (err) {
      console.error('Failed to load sources:', err)
    }
  }

  async function selectEntity(entityId: number) {
    selectedEntityId.value = entityId
    selectedDocumentId.value = null

    // Select in graph store (highlights node, loads details)
    await graphStore.selectEntity(String(entityId))

    // Get entity name from graph store
    const entity = graphStore.selectedElement
    if (entity && 'name' in entity) {
      selectedEntityName.value = (entity as any).name
    }

    // Load related bookmarks
    try {
      const resp = await knowledgeService.getGraphEntityDocuments(entityId, 20)
      relatedBookmarks.value = resp.data
    } catch (err) {
      console.error('Failed to load related bookmarks:', err)
      relatedBookmarks.value = []
    }

    // Open chat panel
    chatPanelOpen.value = true

    // Ensure we have a chat session ready
    if (!chatStore.activeSession) {
      await chatStore.createSession('Knowledge Explorer', 'all_library')
    }
  }

  async function selectDocument(docId: number) {
    selectedDocumentId.value = docId
    selectedEntityId.value = null
    selectedEntityName.value = null

    await graphStore.selectDocument(`doc-${docId}`)
    chatPanelOpen.value = true

    // Ensure we have a chat session ready
    if (!chatStore.activeSession) {
      await chatStore.createSession('Knowledge Explorer', 'all_library')
    }
  }

  function clearSelection() {
    selectedEntityId.value = null
    selectedEntityName.value = null
    selectedDocumentId.value = null
    relatedBookmarks.value = []
    graphStore.clearSelection()
    // Keep chat panel open if user has an active session
  }

  async function filterBySource(siteName: string | null) {
    sourceFilter.value = siteName
    themeFilter.value = null
    researchFilter.value = null
    selectedResearchDetail.value = null
    await loadDiscoveryGraph(siteName || undefined)
  }

  async function loadThemes() {
    try {
      const resp = await knowledgeService.getThemes()
      themes.value = resp.data.themes
    } catch (err) {
      console.error('Failed to load themes:', err)
    }
  }

  async function filterByTheme(themeId: number | null) {
    themeFilter.value = themeId
    sourceFilter.value = null
    researchFilter.value = null
    selectedResearchDetail.value = null
    await loadDiscoveryGraph(undefined, themeId || undefined)
  }

  async function loadResearchSessions() {
    try {
      const resp = await knowledgeService.getResearchSessions()
      researchSessions.value = resp.data.research_sessions
    } catch (err) {
      console.error('Failed to load research sessions:', err)
    }
  }

  async function filterByResearch(researchId: number | null) {
    researchFilter.value = researchId
    sourceFilter.value = null
    themeFilter.value = null
    selectedResearchDetail.value = null
    await loadDiscoveryGraph(undefined, undefined, researchId || undefined)
    if (researchId) {
      try {
        const resp = await knowledgeService.getResearchSession(researchId)
        selectedResearchDetail.value = resp.data
        // Open right panel and show Details tab (not Chat)
        chatPanelOpen.value = true
        requestDetailsTab.value = true
      } catch (err) {
        console.error('Failed to load research detail:', err)
      }
    }
  }

  async function deleteResearchSession(researchId: number) {
    try {
      await knowledgeService.deleteResearchSession(researchId)
      researchSessions.value = researchSessions.value.filter(rs => rs.id !== researchId)
      // Clear filter if we just deleted the active one
      if (researchFilter.value === researchId) {
        researchFilter.value = null
        selectedResearchDetail.value = null
        await loadDiscoveryGraph()
      }
    } catch (err) {
      console.error('Failed to delete research session:', err)
    }
  }

  async function reassignDocument(documentId: number, fromThemeId: number, toThemeId: number) {
    try {
      await knowledgeService.reassignDocument(fromThemeId, {
        document_id: documentId,
        to_theme_id: toThemeId,
      })
      // Refresh themes to update counts
      await loadThemes()
      // Reload graph if filtering by theme
      if (themeFilter.value) {
        await loadDiscoveryGraph(undefined, themeFilter.value)
      }
    } catch (err) {
      console.error('Failed to reassign document:', err)
    }
  }

  async function reclusterThemes() {
    try {
      await knowledgeService.reclusterThemes()
      await loadThemes()
      // Reload graph if a theme filter was active
      if (themeFilter.value) {
        await loadDiscoveryGraph(undefined, themeFilter.value)
      }
    } catch (err) {
      console.error('Failed to recluster themes:', err)
    }
  }

  function closeChatPanel() {
    chatPanelOpen.value = false
  }

  function openChatPanel() {
    chatPanelOpen.value = true
  }

  return {
    // State
    selectedEntityId,
    selectedEntityName,
    selectedDocumentId,
    chatPanelOpen,
    sourceFilter,
    sources,
    themeFilter,
    themes,
    researchFilter,
    researchSessions,
    selectedResearchDetail,
    requestChatTab,
    requestDetailsTab,
    relatedBookmarks,
    initialLoading,
    hasSelection,
    // Actions
    loadDiscoveryGraph,
    loadSources,
    loadThemes,
    loadResearchSessions,
    selectEntity,
    selectDocument,
    clearSelection,
    filterBySource,
    filterByTheme,
    filterByResearch,
    deleteResearchSession,
    reassignDocument,
    reclusterThemes,
    closeChatPanel,
    openChatPanel,
  }
})
