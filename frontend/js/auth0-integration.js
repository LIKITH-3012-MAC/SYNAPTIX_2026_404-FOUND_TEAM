/**
 * RESOLVIT - Stable Auth0 OAuth Integration (Vanilla JS)
 * Supports: Google, GitHub, Twitter/X via Auth0
 *
 * REQUIREMENTS:
 * 1. Load SDK BEFORE this file:
 *    <script src="js/libs/auth0-spa-js.production.min.js"></script>
 * 2. Inject config BEFORE SDK/init:
 *    <script>
 *      window.AUTH0_CONFIG = {
 *        domain: "resolvit-ai.us.auth0.com",
 *        clientId: "wBl9vRriwj4qiDMAQeyPzDAxFF5O3tvI",
 *        redirectUri: "https://resolvit-app-2026.vercel.app"
 *      };
 *    </script>
 * 3. Backend endpoint:
 *    POST /api/auth/oauth-login
 */

const Auth0Integration = {
  _client: null,
  _initPromise: null,
  _bootPromise: null,

  get config() {
    const c = window.AUTH0_CONFIG || {};
    
    // CRITICAL FIX: To prevent "Invalid State" errors from cross-subdomain local storage mismatches
    // we MUST use the exact running origin for the redirect callback, as long as it's whitelisted in Auth0.
    const cand = window.location.origin.replace(/\/$/, "");

    // Auth0 Callback Mismatch Debugging
    console.log("[Auth0] Config Origin:", location.origin);
    console.log("[Auth0] Config RedirectURI:", cand);

    return {
      domain: c.domain || "resolvit-ai.us.auth0.com",
      clientId: c.clientId || "wBl9vRriwj4qiDMAQeyPzDAxFF5O3tvI",
      redirectUri: cand,
      cacheLocation: "localstorage"
    };
  },

  _getFactory() {
    if (typeof createAuth0Client === "function") return createAuth0Client;
    if (window.auth0 && typeof window.auth0.createAuth0Client === "function") {
      return window.auth0.createAuth0Client;
    }
    return null;
  },

  async init() {
    if (this._client) return this._client;
    if (this._initPromise) return this._initPromise;

    this._initPromise = (async () => {
      const factory = this._getFactory();
      if (!factory) {
        throw new Error(
          "Auth0 SDK not loaded. Make sure js/libs/auth0-spa-js.production.min.js is loaded before auth0-integration.js"
        );
      }

      const conf = this.config;

      this._client = await factory({
        domain: conf.domain,
        clientId: conf.clientId,
        cacheLocation: conf.cacheLocation,
        authorizationParams: {
          redirect_uri: conf.redirectUri
        }
      });

      return this._client;
    })();

    return this._initPromise;
  },

  async boot() {
    if (this._bootPromise) return this._bootPromise;

    this._bootPromise = (async () => {
      const client = await this.init();

      const params = new URLSearchParams(window.location.search);
      const isCallback = params.has("code") && params.has("state");
      const isLogout = params.has("logout");

      try {
        if (isLogout) {
          console.log("[Auth0] Logout parameter detected. Initiating Auth0 signout...");
          await this.logout();
          return;
        }
        if (isCallback) {
          console.log("[Auth0] Handling redirect callback...");
          await client.handleRedirectCallback();

          // Clean callback params immediately
          window.history.replaceState({}, document.title, window.location.pathname);

          const user = await client.getUser();
          if (user) {
            await this.syncWithBackend(user, false);
          }
        } else {
          const isAuthenticated = await client.isAuthenticated();
          if (isAuthenticated) {
            const user = await client.getUser();
            if (user) {
              const hasLocalSession = !!localStorage.getItem("resolvit_user");
              if (!hasLocalSession) {
                console.log("[Auth0] Restoring missing local session...");
                await this.syncWithBackend(user, true);
              } else {
                this.refreshNavbarOnly();
              }
            }
          } else {
            this.refreshNavbarOnly();
          }
        }
      } catch (err) {
        console.error("[Auth0] Boot/callback error:", err);
        window.history.replaceState({}, document.title, window.location.pathname);
        if (typeof showToast === "function") {
          showToast(`❌ Login failed: ${err.message}`, "error");
        }
      }
    })();

    return this._bootPromise;
  },

  async syncWithBackend(auth0User, silent = false) {
    const provider = this.detectProvider(auth0User);
    const backendBase =
      typeof BASE_URL !== "undefined"
        ? BASE_URL
        : (window.BASE_URL || "https://synaptix-2026-404-found-team-9svx.onrender.com");

    const tokenClaims = await this._client.getIdTokenClaims();
    const idToken = tokenClaims && tokenClaims.__raw;
    if (!idToken) {
      throw new Error("Auth0 did not return a signed ID token. Please sign in again.");
    }
    // Identity, email and provider subject are verified by the backend from this token.
    const payload = { id_token: idToken, provider: "auth0" };

    let data;
    if (typeof API !== "undefined" && API.post) {
      // Use robust API utility to handle Render cold-starts gracefully
      try {
        data = await API.post("/api/auth/oauth-login", payload, { silent: silent });
      } catch (err) {
        throw new Error(err.message || "Backend synchronization failed");
      }
    } else {
      // Fallback for isolated testing without api.js
      const res = await fetch(`${backendBase}/api/auth/oauth-login`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload)
      });

      if (!res.ok) {
        let msg = `Backend responded ${res.status}`;
        try {
          const errData = await res.json();
          msg = errData.detail || msg;
        } catch (_) {}
        throw new Error(msg);
      }
      data = await res.json();
    }

    localStorage.setItem("resolvit_token", data.access_token);
    localStorage.setItem(
      "resolvit_user",
      JSON.stringify({
        id: data.user_id,
        username: data.username,
        role: data.role,
        department: data.department || null,
        picture: auth0User.picture || "",
        auth_provider: "auth0",
        email: data.email || auth0User.email || null,
        name: data.full_name || auth0User.name || auth0User.nickname || null
      })
    );

    this.refreshNavbarOnly();

    if (!silent && typeof showToast === "function") {
      showToast(`✅ Welcome back, ${data.username}!`, "success");
    }

    // Check if login was triggered from copilot (OAuth redirect flow)
    const copilotPending = sessionStorage.getItem('copilot_login_pending');
    if (copilotPending) {
      // Don't clear yet — let the copilot's checkPostLoginResume() also detect it
      // The copilot will clean up its own flags
      sessionStorage.removeItem('copilot_login_pending');
      // Fire event after a longer delay so copilot has time to fully initialize,
      // recover its draft, and set up event listeners
      setTimeout(() => {
        console.log('[Auth0] Dispatching resolvit-auth-success for copilot resume');
        window.dispatchEvent(new CustomEvent('resolvit-auth-success'));
      }, 1000);
      return data;
    }

    if (!silent) {
      setTimeout(() => {
        if (data.role === "admin") {
          window.location.href = "admin.html";
        } else if (data.role === "authority") {
          window.location.href = "authority.html";
        } else {
          window.location.href = "dashboard.html";
        }
      }, 500);
    }

    return data;
  },

  detectProvider(user) {
    const sub = user?.sub || "";
    if (sub.startsWith("google-oauth2|")) return "google";
    if (sub.startsWith("github|")) return "github";
    if (sub.startsWith("twitter|") || sub.startsWith("x|")) return "twitter";
    return "auth0";
  },

  refreshNavbarOnly() {
    if (typeof Auth !== "undefined" && typeof Auth.updateNavbar === "function") {
      try {
        Auth.updateNavbar();
      } catch (e) {
        console.warn("[Auth0] Navbar refresh warning:", e);
      }
    }
  },

  async login(connection, event) {
    const btn = event?.currentTarget || null;
    const oldHtml = btn ? btn.innerHTML : null;

    try {
      if (btn) {
        btn.disabled = true;
        btn.innerHTML = "⏳ Connecting...";
      }

      // Preserve copilot pending state across OAuth redirect
      if (window.Auth && Auth._copilotPendingLogin) {
        sessionStorage.setItem('copilot_login_pending', 'true');
        Auth._copilotPendingLogin = false;
      }

      const client = await this.init();
      await client.loginWithRedirect({
        authorizationParams: {
          connection,
          redirect_uri: this.config.redirectUri
        }
      });
    } catch (err) {
      console.error(`[Auth0] ${connection} login failed:`, err);
      if (btn) {
        btn.disabled = false;
        btn.innerHTML = oldHtml || "Continue";
      }
      if (typeof showToast === "function") {
        showToast(`❌ ${connection} login failed: ${err.message}`, "error");
      }
    }
  },

  async loginWithGoogle(event) {
    return this.login("google-oauth2", event);
  },

  async loginWithGitHub(event) {
    return this.login("github", event);
  },


  async logout() {
    const token = localStorage.getItem("resolvit_token");
    const backendBase =
      typeof BASE_URL !== "undefined"
        ? BASE_URL
        : (window.BASE_URL || "https://synaptix-2026-404-found-team-9svx.onrender.com");
    if (token) {
      try {
        await fetch(`${backendBase}/api/auth/logout`, {
          method: "POST",
          headers: { Authorization: `Bearer ${token}` }
        });
      } catch (err) {
        console.warn("[Auth0] Server-side session revocation was unavailable.", err);
      }
    }
    localStorage.removeItem("resolvit_token");
    localStorage.removeItem("resolvit_user");

    try {
      const client = await this.init();
      await client.logout({
        logoutParams: {
          returnTo: `${window.location.origin}/index.html`
        }
      });
    } catch (err) {
      console.warn("[Auth0] Logout error:", err);
      window.location.href = "index.html";
    }
  }
};

// Global handlers for inline onclick usage
window.Auth0Integration = Auth0Integration;
window.loginWithGoogle = function (e) {
  return Auth0Integration.loginWithGoogle(e);
};
window.loginWithGitHub = function (e) {
  return Auth0Integration.loginWithGitHub(e);
};

// Boot only after DOM is ready
document.addEventListener("DOMContentLoaded", () => {
  Auth0Integration.boot();
});
