/**
 * Backend warm-up status.
 *
 * The backend runs on Cloud Run + Neon, both of which scale to zero when idle.
 * The first request after idle can take ~20s while they wake. This module tracks
 * requests that stay pending past a threshold and exposes a reactive flag that
 * drives a "Starting service…" banner (see App.vue + httpClient.ts).
 */
import { ref } from 'vue';

/** True while one or more requests have been pending long enough to imply a cold start. */
export const isBackendWarming = ref(false);

/** How long a request must be pending before we assume the backend is warming. */
export const WARMUP_THRESHOLD_MS = 4000;

let slowCount = 0;

export function beginSlowRequest(): void {
  slowCount += 1;
  isBackendWarming.value = true;
}

export function endSlowRequest(): void {
  slowCount = Math.max(0, slowCount - 1);
  if (slowCount === 0) {
    isBackendWarming.value = false;
  }
}
