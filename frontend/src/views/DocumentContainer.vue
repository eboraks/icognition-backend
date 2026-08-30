<template>
    <div class="document-container-view">
        <div class="toolbar-section">
            <LibraryToolbar
                class="w-full"
                @search="onToolbarSearch"
                @semanticSearch="onSemanticSearch"
                @expandAll="onExpandAll"
                @collapseAll="onCollapseAll"
                @upload="onUpload"
            />
        </div>

        <!-- Which of the two searches produced these rows. Typing filters by text;
             Enter searches by meaning — without this the two are indistinguishable. -->
        <div v-if="isTextFiltering" class="search-status-section">
            <div class="search-status">
                <i class="pi pi-filter"></i>
                <span>
                    Matching text: {{ libraryStore.filteredDocuments.length }} of
                    {{ libraryStore.documents.length }} — press Enter to search by meaning
                </span>
            </div>
        </div>
        <div v-else-if="libraryStore.searching || libraryStore.isSemanticSearchActive || libraryStore.searchError" class="search-status-section">
            <div v-if="libraryStore.searching" class="search-status">
                <i class="pi pi-spin pi-spinner"></i>
                <span>Searching your library for &ldquo;{{ search_term }}&rdquo;…</span>
            </div>
            <div v-else-if="libraryStore.searchError" class="search-status search-status-error">
                <i class="pi pi-exclamation-triangle"></i>
                <span>Search failed: {{ libraryStore.searchError }}</span>
                <Button label="Dismiss" text size="small" @click="clearSearch" />
            </div>
            <div v-else class="search-status">
                <i class="pi pi-sparkles"></i>
                <span>
                    {{ libraryStore.semanticResults?.length || 0 }}
                    {{ (libraryStore.semanticResults?.length === 1) ? 'result' : 'results' }}
                    by meaning for &ldquo;{{ libraryStore.semanticQuery }}&rdquo;
                </span>
                <Button label="Clear" icon="pi pi-times" text size="small" @click="clearSearch" />
            </div>
        </div>

        <!-- Main Splitter: Filters | Table -->
        <Splitter class="main-splitter">
            <!-- Filter Sidebar Panel -->
            <SplitterPanel :size="20" :minSize="0" class="filter-panel">
                <div class="filter-section">
                    <LibrarySidebar />
                </div>
            </SplitterPanel>

            <!-- Table Panel -->
            <SplitterPanel :size="80" :minSize="40" class="splitter-panel">
                <div class="table-section">
                    <LibraryTable
                        ref="docsTable"
                        :documents="libraryStore.filteredDocuments"
                        :loading="libraryStore.loading"
                        @refresh="refreshDocuments"
                    />
                </div>
            </SplitterPanel>
        </Splitter>

        <FileUploadDialog v-if="showUploadFileDialog"></FileUploadDialog>
    </div>
</template>

<script lang="ts">
    import LibraryTable from '@/components/library/LibraryTable.vue';
    export default {
        name: 'DocumentContainer',
        components: {
            'LibraryTable': LibraryTable
        }
    }
</script>

<script lang="ts" setup>
    import LibraryToolbar from '@/components/library/LibraryToolbar.vue';
    import LibrarySidebar from '@/components/library/LibrarySidebar.vue';
    import { useLibraryStore } from '@/stores/library_store';
    import Splitter from 'primevue/splitter';
    import SplitterPanel from 'primevue/splitterpanel';

    import user_state from '@/composables/getUser';
    import { handleFileUpload } from '@/composables/handleFileUpload';
    import { ref, computed, onMounted } from 'vue';
    import { useDocumentStore } from '@/stores/documents_store';
    import FileUploadDialog from '@/components/FileUploadDialog.vue';
    import Button from 'primevue/button';

    const search_term = ref('');
    let isError = false;
    let showUploadFileDialog = ref(false);

    const docsTable = ref<any>(null);
    const onExpandAll = () => {
        if (docsTable.value?.expandedRows) {
            const newExpandedRows: { [key: string]: boolean } = {};
            libraryStore.documents.forEach(doc => {
                newExpandedRows[doc.id] = true;
            });
            docsTable.value.expandedRows = newExpandedRows;
        }
    }
    const onCollapseAll = () => {
        if (docsTable.value?.expandedRows) docsTable.value.expandedRows = {};
    };

    const documentStore = useDocumentStore();
    const libraryStore = useLibraryStore();

    onMounted(async () => {
        try {
            // Fetch documents and entity tree
            await documentStore.fetchDocuments(user_state.user?.uid as string);
            await libraryStore.fetchDocuments();
            await libraryStore.fetchEntityTree();

            console.log("Documents from document store: ", documentStore.getDocuments);
            console.log("Entity tree nodes: ", libraryStore.entityTree.length);
            isError = false;
        } catch (err) {
            isError = true;
            console.log("Error: ", err);
        }
    });

    // Handle refresh after document delete/reprocess
    const refreshDocuments = async () => {
        try {
            await documentStore.fetchDocuments(user_state.user?.uid as string);
            await libraryStore.fetchDocuments();
            await libraryStore.fetchEntityTree();
        } catch (error) {
            console.error('Error refreshing documents:', error);
        }
    };

    // Filters the loaded library client-side (title + summary). The old
    // documentStore.searchDocuments() call was removed: DocumentService has no
    // such method, so it threw on every keystroke, and its results fed
    // documentStore.docs — which this table never reads.
    const onToolbarSearch = (q: string) => {
        search_term.value = q;
        libraryStore.setSearch(q);
    }

    // Enter in the search box: embedding-backed search over the whole library,
    // including documents whose wording never matches the query.
    const onSemanticSearch = async (q: string) => {
        search_term.value = q;
        await libraryStore.runSemanticSearch(q);
    }

    const clearSearch = () => {
        libraryStore.clearSemanticSearch();
    }

    // True while the instant substring filter is narrowing the table, i.e. the
    // user has typed but not yet pressed Enter.
    const isTextFiltering = computed(() =>
        !libraryStore.isSemanticSearchActive
        && !libraryStore.searching
        && (libraryStore.searchText || '').trim().length > 0
    );
const onUpload = (e: any) => {
    console.log('Upload Event: ', e);
    handleFileUpload(e, user_state.user?.uid as string);
};
</script>

<style scoped>
.document-container-view {
    display: flex;
    flex-direction: column;
    /* Same viewport-minus-topbar sizing DiscoveryHub uses, so the table scrolls
       inside the splitter instead of the page. */
    height: calc(100vh - 4rem);
    min-height: 0;
    background: var(--p-surface-ground);
}

.toolbar-section {
    flex-shrink: 0;
    padding: 1rem;
    background: var(--p-surface-0);
    border-bottom: 1px solid var(--p-content-border-color);
}

.search-status-section {
    flex-shrink: 0;
    padding: 0.5rem 1rem;
    background: var(--p-surface-0);
    border-bottom: 1px solid var(--p-content-border-color);
}

.search-status {
    display: flex;
    align-items: center;
    gap: 0.5rem;
    font-size: 0.9rem;
    color: var(--p-text-muted-color);
}

.search-status-error {
    color: var(--p-red-500, #ef4444);
}

.main-splitter {
    flex: 1;
    min-height: 0;
    overflow: hidden;
}

:deep(.main-splitter .p-splitter) {
    height: 100%;
    border: none;
}

:deep(.main-splitter .p-splitter-panel) {
    display: flex;
    flex-direction: column;
    min-height: 0;
    overflow: hidden;
}

.filter-panel {
    display: flex;
    flex-direction: column;
    min-height: 0;
}

.filter-section {
    flex: 1;
    min-height: 0;
    overflow: hidden;
    background: var(--p-surface-0);
    border-right: 1px solid var(--p-content-border-color);
    padding: 1rem;
    display: flex;
    flex-direction: column;
}

.splitter-panel {
    display: flex;
    flex-direction: column;
    min-height: 0;
    overflow: hidden;
}

.table-section {
    flex: 1;
    min-height: 0;
    overflow: auto;
    background: var(--p-surface-0);
}
</style>
