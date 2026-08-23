// Get base URL based on user preference or fallback to staging
const getBaseUrl = async () => {
    try {
        const result = await chrome.storage.local.get(['backendEnvironment']);
        // Default to the cloud (staging) so the extension matches the iOS app.
        const environment = result.backendEnvironment || 'staging';

        if (environment === 'development') {
            return 'http://localhost:8000';
        }
        return 'https://stg.api.icognition.ai';
    } catch (error) {
        console.log('[ERROR]', 'Error getting base URL:', error);
        return 'https://stg.api.icognition.ai'; // Default to cloud on error
    }
};

// Synchronous base URL for immediate use (will be updated asynchronously)
let base_url = import.meta.env.VITE_BASE_URL || 'http://localhost:8000';

// Update base_url asynchronously
getBaseUrl().then(url => {
    base_url = url;
    console.log('Base URL set to:', base_url);
});

const Endpoints = {
    bookmark: '/bookmark',
    document: '/bookmark/{ID}/document',
    entities: '/document_plus/{ID}'
}