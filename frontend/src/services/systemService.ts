import axios from 'axios';
import { API_CONFIG } from '@/config/api';

// Was `import.meta.env.VITE_API_URL` — a variable this project never defines
// (everything else uses VITE_APP_API_BASE_URL), so it always fell through to
// the localhost default and auth-status failed in every deployed build.
const API_BASE_URL = API_CONFIG.BASE_URL;

export const systemService = {
    async getAuthStatus() {
        try {
            const response = await axios.get(`${API_BASE_URL}/api/v1/system/auth-status`);
            return response.data;
        } catch (error) {
            console.error('Failed to fetch auth status:', error);
            return { disable_auth: false };
        }
    }
};
