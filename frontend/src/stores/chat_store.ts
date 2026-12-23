import { defineStore } from 'pinia';
import { ref, watch } from 'vue';
import { getAuth } from 'firebase/auth';
import { chatService } from '@/services/chatService.js';
import { useAuthStore } from './auth_store.js';

export interface ChatModelOption {
  id: string;
  label: string;
  short_label: string;
  description?: string;
  model_id?: string;
  thinking_levels: string[];
  default_thinking_level: string | null;
}

export interface ChatAgentConfig {
  default_model: string;
  default_thinking_level: string | null;
  research_model: string;
  research_thinking_level: string | null;
  models: ChatModelOption[];
}

const FALLBACK_CHAT_CONFIG: ChatAgentConfig = {
  default_model: 'hydrogen',
  default_thinking_level: 'medium',
  research_model: 'neon',
  research_thinking_level: 'high',
  models: [
    {
      id: 'hydrogen',
      label: 'Gemini 4 Hydrogen',
      short_label: 'Hydrogen',
      thinking_levels: ['minimal', 'low', 'medium', 'high', 'xhigh'],
      default_thinking_level: 'medium',
    },
    {
      id: 'neon',
      label: 'Gemini 4 Neon',
      short_label: 'Neon',
      thinking_levels: ['low', 'medium', 'high', 'xhigh'],
      default_thinking_level: 'high',
    },
  ],
};

// One web citation chip, attached to a message after the `done` event.
export interface WebCitation {
  id: string;       // cite-... — matches the <source web_id="..."/> marker
  title: string;
  url: string;
  domain: string;
  snippet: string;
}

// Define the shape of a message and a session to match vue-advanced-chat
export interface ChatMessage {
  _id: string;
  content: string;
  senderId: string;
  timestamp: string;
  date: string;
  pending?: boolean;
  statusText?: string;
  webCitations?: WebCitation[];
}

export interface ChatSession {
  id: number;
  title: string;
  scope_type?: string;
  scope_id?: number | null;
  // Add other session properties as needed
  messages: ChatMessage[]; // Added for direct message storage
}

const escapeHtml = (unsafe: string) =>
  unsafe
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#039;');

const toParagraphHtml = (content: string) => `<p>${escapeHtml(content)}</p>`;

export const useChatStore = defineStore('chat', () => {
  // State
  const sessions = ref<ChatSession[]>([]);
  const activeSession = ref<ChatSession | null>(null);
  const messages = ref<ChatMessage[]>([]);
  const isLoading = ref(false);
  const error = ref<string | null>(null);

  // Chat context for graph filtering
  const chatContextEntityIds = ref<Set<number>>(new Set());
  const chatContextDocumentIds = ref<Set<number>>(new Set());
  const chatFilterActive = ref(false);

  // YAML-driven model & thinking level selection
  const chatConfig = ref<ChatAgentConfig>(FALLBACK_CHAT_CONFIG);
  const chatConfigLoaded = ref(false);
  const selectedModel = ref<string>(
    localStorage.getItem('icog_chat_model') || FALLBACK_CHAT_CONFIG.default_model
  );
  const selectedThinkingLevel = ref<string>(
    localStorage.getItem('icog_chat_thinking_level') ||
      FALLBACK_CHAT_CONFIG.default_thinking_level ||
      'medium'
  );

  async function loadChatConfig(force = false) {
    if (chatConfigLoaded.value && !force) return;
    try {
      const response = await chatService.getChatConfig();
      const data = response.data as ChatAgentConfig;
      if (data && Array.isArray(data.models) && data.models.length > 0) {
        chatConfig.value = data;
        chatConfigLoaded.value = true;

        const storedModel = localStorage.getItem('icog_chat_model');
        if (storedModel && data.models.some((m) => m.id === storedModel)) {
          selectedModel.value = storedModel;
        } else {
          selectedModel.value = data.default_model || data.models[0].id;
        }

        const spec = data.models.find((m) => m.id === selectedModel.value) || data.models[0];
        const allowed = spec.thinking_levels || [];
        const storedThinking = localStorage.getItem('icog_chat_thinking_level');
        if (storedThinking && allowed.includes(storedThinking)) {
          selectedThinkingLevel.value = storedThinking;
        } else if (allowed.length > 0) {
          selectedThinkingLevel.value =
            (selectedModel.value === data.default_model ? data.default_thinking_level : null) ||
            spec.default_thinking_level ||
            allowed[0];
        } else {
          selectedThinkingLevel.value = '';
        }
      }
    } catch (err) {
      console.warn('Failed to load chat model config, using defaults:', err);
    }
  }

  function setSelectedModel(modelId: string) {
    selectedModel.value = modelId;
    localStorage.setItem('icog_chat_model', modelId);
    const spec = chatConfig.value.models.find((m) => m.id === modelId);
    if (spec) {
      const allowed = spec.thinking_levels || [];
      if (!allowed.includes(selectedThinkingLevel.value)) {
        const nextLevel = spec.default_thinking_level || allowed[0] || '';
        selectedThinkingLevel.value = nextLevel;
        localStorage.setItem('icog_chat_thinking_level', nextLevel);
      }
    }
  }

  function setSelectedThinkingLevel(level: string) {
    selectedThinkingLevel.value = level;
    localStorage.setItem('icog_chat_thinking_level', level);
  }
  const authStore = useAuthStore();
  let eventSource: EventSource | null = null;
  let streamingMessageId: string | null = null;
  let streamingBuffer = "";

  // Actions
  async function loadSessions() {
    if (!authStore.currentUser) return;
    isLoading.value = true;
    error.value = null;
    try {
      const response = await chatService.getSessions();
      sessions.value = response.data;
    } catch (err: any) {
      error.value = err.message || 'Failed to load sessions';
    } finally {
      isLoading.value = false;
    }
  }

  async function createSession(title: string, scopeType: string = 'all_library', scopeId: number | null = null): Promise<ChatSession | null> {
    if (!authStore.currentUser) return null;
    isLoading.value = true;
    error.value = null;
    try {
      const response = await chatService.createSession(title, scopeType, scopeId);
      const newSession = { ...response.data, messages: [] }; // Initialize messages array
      sessions.value.push(newSession);
      activeSession.value = newSession;
      return newSession;
    } catch (err: any) {
      error.value = err.message || 'Failed to create session';
      return null;
    } finally {
      isLoading.value = false;
    }
  }

  async function loadMessages(sessionId: number) {
    isLoading.value = true;
    error.value = null;
    try {
      const response = await chatService.getSessionMessages(sessionId);
      const session = sessions.value.find(s => s.id === sessionId);
      if (session) {
        session.messages = response.data.map((msg: any) => ({
          _id: msg.id,
          content: msg.content,
          senderId: msg.role === 'user' ? authStore.currentUser?.uid : 'agent',
          timestamp: new Date(msg.created_at).toLocaleTimeString(),
          date: new Date(msg.created_at).toLocaleDateString(),
        }));
      } else {
        console.warn(`Attempted to load messages for non-existent session ${sessionId}`);
      }
      streamingMessageId = null;
    } catch (err: any) {
      error.value = err.message || 'Failed to load messages';
    } finally {
      isLoading.value = false;
    }
  }

  async function deleteSession(sessionId: number) {
    if (!authStore.currentUser) return;
    isLoading.value = true;
    error.value = null;
    try {
      await chatService.deleteSession(sessionId);
      sessions.value = sessions.value.filter(s => s.id !== sessionId);
      if (activeSession.value?.id === sessionId) {
        activeSession.value = null;
        // messages.value = []; // Messages are now session-specific
        disconnectSSE();
      }
    } catch (err: any) {
      error.value = err.message || 'Failed to delete session';
    } finally {
      isLoading.value = false;
    }
  }

  function addMessage(message: ChatMessage) {
    if (activeSession.value) {
      activeSession.value.messages.push(message);
    } else {
      console.warn('Attempted to add message without an active session.');
    }
  }

  async function sendMessage(
    messageContent: string,
    sessionId?: number,
    skill?: string,
    model?: string,
    thinkingLevel?: string
  ) {
    if (!authStore.currentUser) {
      console.error('No active user.');
      return;
    }

    // If a sessionId is provided, ensure we are on that active session
    if (sessionId && activeSession.value?.id !== sessionId) {
      await switchActiveSession(sessionId);
    }

    if (!activeSession.value) {
      console.error('No active session after attempt to switch.');
      return;
    }

    // Auto-name session from the first user message (matching backend behavior)
    const hasNoUserMessages = !activeSession.value.messages.some(m => m.senderId === authStore.currentUser!.uid);
    if (hasNoUserMessages) {
      activeSession.value.title = messageContent.trim().substring(0, 60) || activeSession.value.title;
    }

    const now = new Date();
    const formattedContent = toParagraphHtml(messageContent);
    const message: ChatMessage = {
      _id: Date.now().toString(),
      content: formattedContent,
      senderId: authStore.currentUser.uid,
      timestamp: now.toLocaleTimeString(),
      date: now.toLocaleDateString(),
    };
    activeSession.value.messages.push(message);

    const placeholderId = `assistant-${Date.now()}`;
    const placeholderMessage: ChatMessage = {
      _id: placeholderId,
      content: '',
      senderId: 'agent',
      timestamp: now.toLocaleTimeString(),
      date: now.toLocaleDateString(),
      pending: true,
    };
    activeSession.value.messages.push(placeholderMessage);
    streamingMessageId = placeholderId;
    streamingBuffer = '';

    try {
      // Send message via REST API
      const savedMessage = await chatService.sendMessage(activeSession.value.id, messageContent);

      // Debug: Log the response structure
      console.log('Saved message response:', savedMessage);
      console.log('Saved message data:', savedMessage.data);
      console.log('Message ID:', savedMessage.data?.id);

      // Extract message ID - handle different possible response structures
      const messageId = savedMessage.data?.id || (savedMessage.data as any)?.data?.id;

      if (!messageId) {
        console.error('Message ID is missing from response. Full response:', savedMessage);
        console.error('Response data:', savedMessage.data);
        throw new Error('Failed to get message ID from server response');
      }

      // Start SSE stream for AI response
      await streamChatResponse(
        activeSession.value.id,
        messageId,
        skill,
        model ?? selectedModel.value,
        thinkingLevel ?? selectedThinkingLevel.value
      );
    } catch (error) {
      console.error('Failed to send message:', error);
      // Update placeholder with error
      if (activeSession.value) {
        const placeholder = activeSession.value.messages.find(msg => msg._id === placeholderId);
        if (placeholder) {
          placeholder.content = 'Failed to send message. Please try again.';
          placeholder.pending = false;
          placeholder.senderId = 'system';
        }
      }
      streamingMessageId = null;
      streamingBuffer = '';
    }
  }

  async function streamChatResponse(
    sessionId: number,
    messageId: number,
    skill?: string,
    model?: string,
    thinkingLevel?: string
  ) {
    const startTime = Date.now();
    const log = (msg: string) => console.log(`[${new Date().toISOString()}] [Chat SSE] ${msg}`);

    log(`Starting SSE stream for session ${sessionId}, message ${messageId}`);

    // Close existing EventSource if any
    if (eventSource) {
      eventSource.close();
      eventSource = null;
    }

    return new Promise<void>(async (resolve, reject) => {
      if (!activeSession.value || !authStore.currentUser) {
        log('ERROR: No active session or user');
        reject(new Error('No active session or user'));
        return;
      }

      const apiBase = import.meta.env.VITE_APP_API_BASE_URL as string;
      log(`API Base URL: ${apiBase}`);

      // Get Firebase ID token
      const auth = getAuth();
      const user = auth.currentUser;
      if (!user) {
        log('ERROR: No authenticated Firebase user');
        reject(new Error('No authenticated user'));
        return;
      }

      let token: string;
      try {
        log('Getting Firebase ID token...');
        token = await user.getIdToken();
        log('Firebase ID token obtained successfully');
      } catch (error) {
        log(`ERROR: Failed to get Firebase token: ${error}`);
        reject(new Error('Failed to get authentication token'));
        return;
      }

      // Create SSE connection with authentication
      const params = new URLSearchParams({ message_id: String(messageId) });
      if (skill) params.set('skill', skill);
      if (model) params.set('model', model);
      if (thinkingLevel) params.set('thinking_level', thinkingLevel);
      const streamUrl = `${apiBase}/api/v1/chat/sessions/${sessionId}/stream?${params.toString()}`;
      log(`Fetching SSE stream from: ${streamUrl}`);

      // Use fetch with ReadableStream for SSE (EventSource doesn't support custom headers)
      fetch(streamUrl, {
        method: 'GET',
        headers: {
          'Authorization': `Bearer ${token}`,
          'Accept': 'text/event-stream',
        },
      }).then(response => {
        log(`SSE response received, status: ${response.status}, ok: ${response.ok}`);
        if (!response.ok) {
          log(`ERROR: SSE response not ok, status: ${response.status}`);
          throw new Error(`HTTP error! status: ${response.status}`);
        }

        const reader = response.body?.getReader();
        const decoder = new TextDecoder();
        let buffer = '';
        let chunkNumber = 0;

        if (!reader) {
          log('ERROR: Response body is not readable');
          throw new Error('Response body is not readable');
        }

        log('SSE reader obtained, starting to process chunks...');

        function processChunk(): Promise<void> {
          return reader!.read().then(({ done, value }) => {
            if (done) {
              const duration = Date.now() - startTime;
              log(`SSE stream completed in ${duration}ms, total chunks processed: ${chunkNumber}`);
              resolve();
              return;
            }

            chunkNumber++;
            const bytesReceived = value?.length || 0;
            log(`SSE chunk #${chunkNumber} received: ${bytesReceived} bytes`);

            buffer += decoder.decode(value, { stream: true });
            const lines = buffer.split('\n');
            buffer = lines.pop() || ''; // Keep incomplete line in buffer

            for (const line of lines) {
              if (line.startsWith('event: ')) {
                const eventType = line.substring(7).trim();
                log(`SSE event type: ${eventType}`);
                continue;
              }

              if (line.startsWith('data: ')) {
                const data = line.substring(6).trim();
                log(`SSE data received (${data.length} chars): ${data.substring(0, 100)}...`);
                try {
                  const messageData = JSON.parse(data);
                  log(`Parsed SSE message: type=${messageData.type}, content_length=${messageData.content?.length || 0}`);
                  handleSSEMessage(messageData);
                } catch (e) {
                  console.error(`[${new Date().toISOString()}] [Chat SSE] ERROR: Failed to parse SSE data:`, data, e);
                }
              }
            }

            return processChunk();
          });
        }

        processChunk().catch(err => {
          log(`ERROR in SSE processChunk: ${err.message}`);
          reject(err);
        });
      }).catch(err => {
        log(`ERROR in SSE fetch: ${err.message}`);
        reject(err);
      });
    });
  }

  function handleSSEMessage(messageData: { type: string; content?: string; message_id?: string }) {
    const log = (msg: string) => console.log(`[${new Date().toISOString()}] [SSE Handler] ${msg}`);
    const { type, content, message_id } = messageData;
    const now = new Date();

    log(`Handling message type: ${type}, content_length: ${content?.length || 0}, message_id: ${message_id}`);

    // Helper: ensure the placeholder/streaming message exists and its _id is in sync.
    const ensureActiveMessage = () => {
      if (!activeSession.value) return null;
      if (!streamingMessageId) {
        streamingMessageId = message_id || `agent-${Date.now()}`;
        activeSession.value.messages.push({
          _id: streamingMessageId,
          content: '',
          senderId: 'agent',
          timestamp: now.toLocaleTimeString(),
          date: now.toLocaleDateString(),
          pending: true,
        });
      }
      if (message_id && streamingMessageId !== message_id) {
        const placeholder = activeSession.value.messages.find(msg => msg._id === streamingMessageId);
        if (placeholder) placeholder._id = message_id;
        streamingMessageId = message_id;
      }
      let msg = activeSession.value.messages.find(m => m._id === streamingMessageId);
      if (!msg) {
        msg = {
          _id: streamingMessageId!,
          content: '',
          senderId: 'agent',
          timestamp: now.toLocaleTimeString(),
          date: now.toLocaleDateString(),
          pending: true,
        };
        activeSession.value.messages.push(msg);
      }
      return msg;
    };

    if (type === "token") {
      // Token delta — append to buffer.
      const msg = ensureActiveMessage();
      if (!msg) return;
      streamingBuffer += (content || '');
      msg.content = streamingBuffer;
      msg.pending = true;
      msg.timestamp = now.toLocaleTimeString();
      msg.date = now.toLocaleDateString();
    } else if (type === "content") {
      // Full-text replacement (research path one-shot — no token stream preceded this).
      const msg = ensureActiveMessage();
      if (!msg) return;
      streamingBuffer = content || '';
      msg.content = streamingBuffer;
      msg.pending = true;
      msg.timestamp = now.toLocaleTimeString();
      msg.date = now.toLocaleDateString();
    } else if (type === "draft_replace") {
      // Reflection rejected the current draft — clear and re-stream the refined version.
      log('Draft rejected by reflection, clearing for refined version...');
      if (activeSession.value && streamingMessageId) {
        const msg = activeSession.value.messages.find(m => m._id === streamingMessageId);
        if (msg) {
          msg.content = '';
          msg.statusText = 'Refining response...';
        }
      }
      streamingBuffer = '';
    } else if (type === "status") {
      log(`STATUS event received: ${content}`);
      if (activeSession.value && streamingMessageId) {
        const msg = activeSession.value.messages.find(m => m._id === streamingMessageId);
        if (msg) msg.statusText = content;
      }
    } else if (type === "done") {
      // End-of-stream + final {entity_ids, document_ids, web_citations}.
      // No full-text payload — streamingBuffer already holds the canonical text.
      log('Processing done event...');
      const entityIds = (messageData as any).entity_ids || [];
      const documentIds = (messageData as any).document_ids || [];
      const webCitations: WebCitation[] = (messageData as any).web_citations || [];
      for (const id of entityIds) chatContextEntityIds.value.add(id);
      for (const id of documentIds) chatContextDocumentIds.value.add(id);

      if (activeSession.value && streamingMessageId) {
        const msg = activeSession.value.messages.find(m => m._id === streamingMessageId);
        if (msg) {
          msg.content = streamingBuffer || msg.content || '';
          msg.pending = false;
          msg.timestamp = now.toLocaleTimeString();
          msg.date = now.toLocaleDateString();
          msg.webCitations = webCitations;
        }
      }
      streamingMessageId = null;
      streamingBuffer = '';

      loadSessions();
      try {
        import('./hubStore').then(({ useHubStore }) => {
          useHubStore().loadResearchSessions();
        });
      } catch (e) {
        // hubStore may not be available in all contexts
      }
    } else if (type === "error") {
      log(`ERROR event received: ${content}`);
      console.error(`[${new Date().toISOString()}] [SSE Handler] Backend SSE error:`, content);
      if (activeSession.value) {
        if (streamingMessageId) {
          const pendingMessage = activeSession.value.messages.find(msg => msg._id === streamingMessageId);
          if (pendingMessage) {
            pendingMessage.content = content || 'An unknown error occurred.';
            pendingMessage.pending = false;
            pendingMessage.senderId = 'system';
            pendingMessage.timestamp = now.toLocaleTimeString();
            pendingMessage.date = now.toLocaleDateString();
          }
        } else {
          activeSession.value.messages.push({
            _id: `error-${Date.now()}`,
            content: content || 'An unknown error occurred.',
            senderId: 'system',
            timestamp: now.toLocaleTimeString(),
            date: now.toLocaleDateString(),
          });
        }
      }
      streamingMessageId = null;
      streamingBuffer = '';
    }
  }

  function disconnectSSE() {
    if (eventSource) {
      eventSource.close();
      eventSource = null;
    }
    streamingMessageId = null;
  }

  function toggleChatFilter() {
    chatFilterActive.value = !chatFilterActive.value;
  }

  function clearChatContext() {
    chatContextEntityIds.value = new Set();
    chatContextDocumentIds.value = new Set();
    chatFilterActive.value = false;
  }

  async function switchActiveSession(sessionId: number) {
    console.log(`Attempting to switch to session ${sessionId}`);
    if (activeSession.value?.id === sessionId) {
      console.log(`Already on session ${sessionId}. No switch needed.`);
      return;
    }

    disconnectSSE();
    clearChatContext();

    let newSession = sessions.value.find(s => s.id === sessionId);
    // Session might not be in the list yet (e.g. just created by research agent)
    if (!newSession) {
      console.log(`Session ${sessionId} not in list, reloading sessions...`);
      await loadSessions();
      newSession = sessions.value.find(s => s.id === sessionId);
    }
    if (newSession) {
      activeSession.value = newSession;
      try {
        console.log(`Loading messages for session ${sessionId}`);
        await loadMessages(sessionId);
      } catch (error) {
        console.error(`Failed to switch to session ${sessionId}:`, error);
      }
    } else {
      console.warn(`Session ${sessionId} not found even after reload.`);
      activeSession.value = null;
    }
  }

  watch(activeSession, (newSession, oldSession) => {
    // Cleanup when session changes
    if (!newSession && oldSession) {
      disconnectSSE();
    }
  });


  async function updateSessionScope(sessionId: number, scopeType: string, scopeId: number | null) {
    try {
      const response = await chatService.updateSessionScope(sessionId, scopeType, scopeId);
      const session = sessions.value.find(s => s.id === sessionId);
      if (session) {
        session.scope_type = response.data.scope_type;
        session.scope_id = response.data.scope_id;
      }
      return response.data;
    } catch (err: any) {
      error.value = err.message || 'Failed to update session scope';
      return null;
    }
  }

  async function renameSession(sessionId: number, title: string) {
    try {
      await chatService.updateSessionTitle(sessionId, title);
      const session = sessions.value.find(s => s.id === sessionId);
      if (session) {
        session.title = title;
      }
    } catch (err) {
      console.error('Failed to rename session:', err);
    }
  }

  async function getOrCreateDocumentSession(documentId: number, documentTitle: string): Promise<ChatSession | null> {
    /**
     * Find or create a chat session scoped to a specific document.
     * The backend POST /sessions already handles "find or create" logic for scoped sessions.
     * Returns the session (existing or new) so the caller can navigate to it.
     */
    if (!authStore.currentUser) return null;
    try {
      const response = await chatService.createSession(documentTitle, 'document', documentId);
      const session = { ...response.data, messages: response.data.messages || [] };
      // Add to local sessions list if not already present
      if (!sessions.value.find(s => s.id === session.id)) {
        sessions.value.unshift(session);
      }
      return session;
    } catch (err: any) {
      error.value = err.message || 'Failed to get or create document session';
      return null;
    }
  }

  return {
    sessions,
    activeSession,
    isLoading,
    error,
    chatContextEntityIds,
    chatContextDocumentIds,
    chatFilterActive,
    chatConfig,
    selectedModel,
    selectedThinkingLevel,
    loadChatConfig,
    setSelectedModel,
    setSelectedThinkingLevel,
    loadSessions,
    createSession,
    loadMessages,
    addMessage,
    sendMessage,
    deleteSession,
    switchActiveSession,
    updateSessionScope,
    renameSession,
    getOrCreateDocumentSession,
    toggleChatFilter,
    clearChatContext,
  };
});
