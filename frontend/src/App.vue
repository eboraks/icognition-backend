<template>
  <div id="siteWrapper" class="clearfix site-wrapper surface-100">
    <Toast />
    <ConfirmDialog />
    <div v-if="isBackendWarming" class="warming-banner">
      <span class="warming-dot"></span>
      Starting service… waking the server (this can take ~20s on first use)
    </div>
    <AppLayout />
  </div>
</template>

<script lang="ts">
  import AppLayout from './components/layout/AppLayout.vue';
  import Toast from 'primevue/toast';
  import ConfirmDialog from 'primevue/confirmdialog';
  import { isBackendWarming } from './services/backendStatus';

  export default {
    name: 'app',
    components: {
      'AppLayout': AppLayout,
      'Toast': Toast,
      'ConfirmDialog': ConfirmDialog,
    },
    setup() {
      return { isBackendWarming };
    },
  };
</script>

<style scoped>
  .warming-banner {
    position: fixed;
    top: 0;
    left: 0;
    right: 0;
    z-index: 2000;
    display: flex;
    align-items: center;
    justify-content: center;
    gap: 8px;
    padding: 6px 12px;
    background: #4F46E5;
    color: #fff;
    font-size: 0.85rem;
    box-shadow: 0 1px 4px rgba(0, 0, 0, 0.15);
  }

  .warming-dot {
    width: 8px;
    height: 8px;
    border-radius: 50%;
    background: #fff;
    animation: warmpulse 1s ease-in-out infinite;
  }

  @keyframes warmpulse {
    0%, 100% { opacity: 0.3; }
    50% { opacity: 1; }
  }
</style>
