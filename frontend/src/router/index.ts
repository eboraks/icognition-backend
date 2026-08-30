import { createRouter, createWebHistory } from 'vue-router'
import { RouteRecordRaw } from "vue-router";
import { useAuthStore } from '../stores/auth_store.js';

// Route guard for protected routes (requires authentication)
const requireAuth = (to: any, from: any, next: any) => {
  const authStore = useAuthStore();

  if (!authStore.isAuthenticated) {
    console.log('Route guard: User not authenticated, redirecting to home');
    next({ name: 'home' });
  } else {
    console.log('Route guard: User authenticated, allowing access');
    next();
  }
};

// Route guard for guest-only routes (redirect if already authenticated)
const guestOnly = (to: any, from: any, next: any) => {
  const authStore = useAuthStore();

  console.log('Guest-only route guard - Auth status:', authStore.isAuthenticated, 'User:', authStore.currentUser);

  if (authStore.isAuthenticated) {
    console.log('Route guard: User already authenticated, redirecting to library');
    next({ name: 'library' });
  } else {
    console.log('Route guard: User not authenticated, allowing access to guest route');
    next();
  }
};


const routes: Array<RouteRecordRaw> = [
  {
    path: '/',
    name: 'home',
    component: () => import("../views/HomeView.vue")
  },
  // {
  //   path: '/:pathMatch(.*)*',
  //   name: '404',
  //   component: () => import("@/views/NotFound.vue"),
  //   beforeEnter: authenticated
  // },
  {
    path: '/library',
    name: 'library',
    component: () => import("../views/DocumentContainer.vue")
  },
  {
    path: '/knowledge-graph',
    name: 'knowledge-graph',
    component: () => import("../views/DiscoveryHub.vue")
  },
  // Legacy routes. Anything that depends on the graph's canvas or chat panel
  // goes to the graph tab; document-centric links go to the library tab.
  {
    path: '/chats/:id?',
    redirect: (to) => ({
      name: 'knowledge-graph',
      query: to.params.id ? { chat: to.params.id as string } : {},
    }),
  },
  {
    path: '/learning-qa',
    redirect: { name: 'knowledge-graph' }
  },
  {
    path: '/knowledge-explorer',
    redirect: { name: 'knowledge-graph' }
  },
  {
    path: '/docxray/:id',
    redirect: { name: 'library' }
  },
  {
    path: '/privacy-policy',
    name: 'privacy-policy',
    component: () => import("../components/PrivacyPolicy.vue"),
  },
  {
    path: '/terms-of-use',
    name: 'terms-of-use',
    component: () => import("../components/TermsOfUse.vue"),
  },
];

const router = createRouter({
  history: createWebHistory(),
  routes
});

// Global navigation guard to ensure auth state is initialized and handle redirects
router.beforeEach(async (to, from, next) => {
  const authStore = useAuthStore();

  // Wait for auth initialization if not already done
  if (!authStore.initialized) {
    console.log('Router: Waiting for auth initialization...');
    await authStore.initAuth();
  }

  console.log('Global router guard - going to:', to.name, 'authenticated:', authStore.isAuthenticated);

  // Handle automatic redirects based on auth state
  const protectedRoutes = ['library', 'knowledge-graph', 'search', 'collections', 'document', 'analyze', 'profile'];
  const guestRoutes = ['home'];

  if (authStore.isAuthenticated && guestRoutes.includes(to.name as string) && !authStore.isAuthDisabled) {
    console.log('Authenticated user accessing guest route, redirecting to library');
    next({ name: 'library' });
    return;
  }

  if (!authStore.isAuthenticated && protectedRoutes.includes(to.name as string)) {
    console.log('Unauthenticated user accessing protected route, redirecting to home');
    next({ name: 'home' });
    return;
  }

  next();
});

export default router;
