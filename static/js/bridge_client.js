/**
 * bridge_client.js — Tauri Signing Bridge Client
 * Singleton WebSocket connection to the owner enclave bridge. The endpoint is
 * protocol-aware (wss://home.iyou.me:9001/ over HTTPS, ws://127.0.0.1:9001/ on
 * local dev) with an event-driven `_whenSocketOpen()` queue, mutex state
 * machine, Promise-returning `signEvent()`, 60s governance ballot timeout,
 * `enclave_lock_state` / `signing_pending` handlers, fallback modal, and relay
 * broadcast utilities.
 *
 * Exposes: window.bridgeClient
 */
(function () {
    "use strict";

    var RELAY_BROADCAST_TIMEOUT = 3000;
    var CONNECTION_TIMEOUT = 5000;
    var SOCKET_OPEN_TIMEOUT = 6000;
    var OMNI_SIGN_TIMEOUT_MS = 60000;
    var ALIAS_DEBOUNCE_MS = 200;
    var MAX_RESOLVE_KEYS = 256;
    var PERSONA_QUERY_TIMEOUT_MS = 2500;
    var WUN_RELAYS_KEY = "wun_relays";
    var WUN_ACTIVE_PERSONA_KEY = "wun_active_persona";
    var WUN_DASHBOARD_TAB_KEY = "wun_dashboard_active_tab";

    // Protocol-aware owner-enclave bridge endpoint. Over HTTPS the browser
    // forbids mixed-content ws:// so the hardened WSS port on home.iyou.me is
    // used; on local HTTP dev origins the loopback process is reached directly.
    var isHttpsBridge = (typeof window !== "undefined" && window.location && window.location.protocol === "https:");
    var BRIDGE_URL = isHttpsBridge ? "wss://home.iyou.me:9001/" : "ws://127.0.0.1:9001/";

    // Upper bound on the signature-approval handshake. Raised to 15s so the
    // owner enclave has time to surface its approval prompt instead of the
    // client aborting prematurely (aligned with feed_interactions.js).
    var SIGN_TIMEOUT_MS = 15000;
    var SIGN_EVENT_TIMEOUT_MS = SIGN_TIMEOUT_MS;

    // The sovereign local relay (ws://127.0.0.1:9003) is only included on a local
    // HTTP dev origin; over HTTPS we rely solely on the secure public pool.
    function localDevOrigin() {
        return typeof window !== "undefined" && window.location &&
            window.location.protocol === "http:" &&
            (window.location.hostname === "127.0.0.1" || window.location.hostname === "localhost" || window.location.hostname === "0.0.0.0");
    }

    function buildDefaultRelays() {
        var list = [
            "wss://relay.iyou.me",
            "wss://nos.lol",
            "wss://relay.damus.io",
            "wss://relay.primal.net"
        ];
        if (localDevOrigin()) list.push("ws://127.0.0.1:9003");
        return list;
    }

    var DEFAULT_RELAYS = buildDefaultRelays();

    // ---------- Utilities ----------

    function escapeHtml(str) {
        if (str === null || str === undefined) return '';
        var s = String(str);
        return s
            .replace(/&/g, '&amp;')
            .replace(/</g, '&lt;')
            .replace(/>/g, '&gt;')
            .replace(/"/g, '&quot;')
            .replace(/'/g, '&#039;');
    }

    function escapeAttr(str) {
        if (str === null || str === undefined) return '';
        var s = String(str);
        return s
            .replace(/&/g, '&amp;')
            .replace(/'/g, '&#39;')
            .replace(/"/g, '&quot;')
            .replace(/</g, '&lt;')
            .replace(/>/g, '&gt;');
    }

    function getCookie(name) {
        var match = document.cookie.match(new RegExp("(^| )" + name + "=([^;]+)"));
        return match ? decodeURIComponent(match[2]) : "";
    }

    function getCsrfToken() {
        var cookieToken = getCookie("csrftoken");
        if (cookieToken && cookieToken.length >= 32) return cookieToken;
        var input = document.querySelector("[name=csrfmiddlewaretoken]");
        var inputToken = input && input.value ? input.value : "";
        if (inputToken && inputToken.length >= 32) return inputToken;
        return "";
    }

    function getRelays() {
        if (typeof window !== "undefined" && window.relayPool && typeof window.relayPool.getRelays === "function") {
            return sanitizeRelays(window.relayPool.getRelays());
        }
        try {
            var stored = localStorage.getItem(WUN_RELAYS_KEY);
            if (stored) {
                return sanitizeRelays(JSON.parse(stored));
            }
        } catch (e) { /* ignore */ }
        return sanitizeRelays(DEFAULT_RELAYS);
    }

    // Strip unencrypted ws:// relays over HTTPS production to avoid mixed-content.
    function sanitizeRelays(list) {
        if (!Array.isArray(list)) return [];
        if (typeof window !== "undefined" && window.location && window.location.protocol === "https:") {
            return list.filter(function (r) { return String(r).toLowerCase().indexOf("ws://") !== 0; });
        }
        return list;
    }

    function setRelays(list) {
        try {
            localStorage.setItem(WUN_RELAYS_KEY, JSON.stringify(list));
        } catch (e) { /* ignore */ }
    }

    function uuidv4() {
        return "xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx".replace(/x/g, function () {
            return Math.floor(Math.random() * 16).toString(16);
        });
    }

    function isHex64(str) {
        return typeof str === "string" && /^[0-9a-fA-F]{64}$/.test(str);
    }

    // ---------- Pure-JS NIP-19 Bech32 hexToNpub() (zero dependencies) ----------

    var BECH32_CHARSET = "qpzry9x8gf2tvdw0s3jn54khce6mua7l";
    var BECH32_GENERATORS = [0x3b6a57b2, 0x26508e6d, 0x1ea119fa, 0x3d4233dd, 0x2a1462b3];

    function bech32Polymod(values) {
        var chk = 1;
        for (var i = 0; i < values.length; i++) {
            var top = chk >>> 25;
            chk = ((chk & 0x1ffffff) << 5) ^ values[i];
            for (var j = 0; j < 5; j++) {
                if ((top >>> j) & 1) chk ^= BECH32_GENERATORS[j];
            }
        }
        return chk >>> 0;
    }

    function bech32HrpExpand(hrp) {
        var out = [];
        for (var i = 0; i < hrp.length; i++) out.push(hrp.charCodeAt(i) >>> 5);
        out.push(0);
        for (var k = 0; k < hrp.length; k++) out.push(hrp.charCodeAt(k) & 31);
        return out;
    }

    function hexToNpub(pubkeyHex) {
        if (typeof pubkeyHex !== "string") return "";
        var clean = pubkeyHex.trim().toLowerCase();
        if (!/^[0-9a-f]{64}$/.test(clean)) return "";
        var data5 = [];
        var acc = 0;
        var bits = 0;
        for (var i = 0; i < 64; i += 2) {
            var byteVal = parseInt(clean.slice(i, i + 2), 16);
            acc = ((acc << 8) | byteVal) & 0xfff;
            bits += 8;
            while (bits >= 5) {
                bits -= 5;
                data5.push((acc >>> bits) & 31);
            }
        }
        if (bits > 0) {
            data5.push((acc << (5 - bits)) & 31);
        }
        var values = bech32HrpExpand("npub").concat(data5, [0, 0, 0, 0, 0, 0]);
        var polymod = (bech32Polymod(values) ^ 1) >>> 0;
        var checksum = [];
        for (var c = 0; c < 6; c++) {
            checksum.push((polymod >>> (5 * (5 - c))) & 31);
        }
        var combined = data5.concat(checksum);
        var out = "npub1";
        for (var idx = 0; idx < combined.length; idx++) {
            out += BECH32_CHARSET.charAt(combined[idx]);
        }
        return out;
    }

    function bytesToBase64(bytes) {
        var bin = "";
        for (var i = 0; i < bytes.length; i++) bin += String.fromCharCode(bytes[i]);
        return btoa(bin);
    }

    function base64ToBytes(b64) {
        var bin = atob(String(b64).replace(/-/g, "+").replace(/_/g, "/"));
        var bytes = new Uint8Array(bin.length);
        for (var i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
        return bytes;
    }

    // ---------- NIP-04 Web Crypto fallback helpers ----------
    //
    // The iyou_home enclave performs real NIP-04 (ECDH + AES-CBC) encryption.
    // When the bridge is offline and no local private key material exists in
    // memory, these helpers derive a per-conversation AES-256-CBC session key
    // from the in-memory identity pair so offline DMs stay round-trippable.
    // This is a degraded cipher, never a substitute for enclave signing.

    function nip04LocalIdentityHex() {
        var profile = (typeof window !== "undefined" && window.activeProfile) ? window.activeProfile : null;
        if (profile) {
            var hex = profile.nostr_pubkey_hex || profile.pubkey_hex || profile.pubkey || "";
            if (isHex64(hex)) return hex.toLowerCase();
        }
        if (typeof window !== "undefined" && isHex64(window.userPubkey)) {
            return String(window.userPubkey).toLowerCase();
        }
        return "";
    }

    function nip04FallbackSeed(peerHex) {
        // SHA-256 over "<localIdentityHex>:<peerHex>" — stable per conversation pair.
        var local = nip04LocalIdentityHex() || "iyou-local-enclave-fallback";
        return crypto.subtle.digest("SHA-256", new TextEncoder().encode(local + ":" + peerHex));
    }

    function nip04WebCryptoKey(peerHex) {
        if (typeof crypto === "undefined" || !crypto.subtle) {
            return Promise.reject(new Error("Web Crypto unavailable"));
        }
        return nip04FallbackSeed(peerHex)
            .then(function (digest) {
                return crypto.subtle.importKey("raw", digest, { name: "AES-CBC" }, false, ["encrypt", "decrypt"]);
            });
    }

    function nip04WebCryptoEncrypt(peerHex, plaintext) {
        if (typeof crypto === "undefined" || !crypto.subtle) {
            return Promise.reject(new Error("Web Crypto unavailable"));
        }
        var iv = crypto.getRandomValues(new Uint8Array(16));
        return nip04WebCryptoKey(peerHex)
            .then(function (key) {
                return crypto.subtle.encrypt({ name: "AES-CBC", iv: iv }, key, new TextEncoder().encode(plaintext));
            })
            .then(function (cipherBuffer) {
                return bytesToBase64(new Uint8Array(cipherBuffer)) + "?iv=" + bytesToBase64(iv);
            });
    }

    function nip04WebCryptoDecrypt(senderHex, encryptedPayload) {
        if (typeof crypto === "undefined" || !crypto.subtle) {
            return Promise.reject(new Error("Web Crypto unavailable"));
        }
        var parts = String(encryptedPayload || "").split("?iv=");
        if (parts.length !== 2) return Promise.reject(new Error("Invalid NIP-04 payload shape"));
        var cipherBytes = base64ToBytes(parts[0]);
        var ivBytes = base64ToBytes(parts[1]);
        if (!cipherBytes || !ivBytes || ivBytes.length !== 16) {
            return Promise.reject(new Error("Invalid NIP-04 ciphertext or IV"));
        }
        return nip04WebCryptoKey(senderHex)
            .then(function (key) {
                return crypto.subtle.decrypt({ name: "AES-CBC", iv: ivBytes }, key, cipherBytes);
            })
            .then(function (plainBuffer) {
                return new TextDecoder().decode(plainBuffer);
            });
    }

    // ---------- Toast ----------

    function showToast(message, type, duration) {
        if (typeof window !== "undefined" && typeof window.showToast === "function" && window.showToast !== showToast) {
            return window.showToast(message, type, duration);
        }
        var toast = document.getElementById("toast");
        if (!toast) return;
        var span = toast.querySelector("span");
        if (span) span.textContent = message;
        var isError = type === true || type === "error";
        toast.className = toast.className.replace(/bg-\S+/g, "") +
            " fixed top-4 right-4 px-6 py-3 rounded-lg shadow-lg toast " +
            (isError ? "bg-red-500 text-white" : "bg-green-500 text-white");
        toast.classList.remove("hide");
        setTimeout(function () { toast.classList.add("hide"); }, 3000);
    }

    function showSovereignToast(message) {
        var toast = document.getElementById("sovereignToast");
        if (!toast) return;
        var span = toast.querySelector("span");
        if (span) span.textContent = message;
        toast.className = "fixed top-4 right-4 bg-emerald-600 text-white px-6 py-3 rounded-lg shadow-lg toast";
        toast.classList.remove("hide");
        setTimeout(function () { toast.classList.add("hide"); }, 3000);
    }

    // ---------- TauriBridgeClient ----------

    function TauriBridgeClient() {
        this.socket = null;
        this.connectionLock = "IDLE"; // IDLE | CONNECTING | OPEN
        this.pendingEvent = null;
        this.isProcessing = false;
        this.pendingSignedPayload = null;
        this._onMessage = null;
        this._openWaiters = [];                // event-driven socket.onopen waiter queue
        this._signResolvers = [];              // pending sign_event request entries
        this._omniSignResolvers = [];          // pending OMNI_SIGN_REQUEST ballot entries
        this._credResolvers = [];              // pending POLY_CREDENTIAL_REQUEST entries
        this._enclaveLocked = false;           // latest enclave_lock_state push frame
        this._enclaveLockState = null;         // normalized lock-state metadata
        this._signingPending = null;           // active signing_pending push frame metadata
        this.SOCKET_OPEN_TIMEOUT = SOCKET_OPEN_TIMEOUT;
        this.OMNI_SIGN_TIMEOUT_MS = OMNI_SIGN_TIMEOUT_MS;
        // Project Zero Trust Lens alias store (strictly in-memory Map, never persisted)
        this._aliasCache = new Map();          // normalized key -> { nickname, trust_level, badge, is_blocked } | null
        this._aliasQueue = new Set();          // normalized keys awaiting dispatch
        this._aliasInFlight = new Map();       // normalized key -> Promise<entry | null> (single-flight dedupe)
        this._aliasInFlightResolvers = new Map(); // normalized key -> [resolve callbacks]
        this._aliasPendingBatches = [];        // FIFO of { keys } sent over the wire
        this._aliasTimer = null;
        this._personaQueryTimer = null;        // enclave persona list query timeout
        this._personaQueryActive = false;      // waiting on an enclave persona list response
        this._isSwitchingPersona = false;      // in-flight mutex lock for /api/auth/persona-switch/
        this._lastSwitchedProfileId = null;    // frame deduplication cache
        this._initLifecycle();
    }

    TauriBridgeClient.prototype._initLifecycle = function () {
        if (typeof window === "undefined" || typeof document === "undefined") return;
        var self = this;
        var resumeHandler = function () {
            self.handleResume();
        };
        document.addEventListener("visibilitychange", function () {
            if (!document.hidden) resumeHandler();
        });
        window.addEventListener("online", resumeHandler);
        window.addEventListener("focus", resumeHandler);
    };

    /**
     * Tab Sleep & Resume Lifecycle:
     * When tab becomes visible, comes online, or regains focus, reconnect
     * dropped or closed bridge socket immediately.
     */
    TauriBridgeClient.prototype.handleResume = function () {
        if (typeof document !== "undefined" && document.hidden) return;
        if (!this.socket || this.socket.readyState === WebSocket.CLOSING || this.socket.readyState === WebSocket.CLOSED) {
            this.connectionLock = "IDLE";
            this.connect(this._onMessage);
        }
    };

    TauriBridgeClient.prototype._normalizeAliasKey = function (raw) {
        var key = String(raw == null ? "" : raw).trim();
        if (!key) return "";
        if (/^[0-9a-fA-F]{64}$/.test(key)) return key.toLowerCase();
        return key; // preserve DID casing (did:key:..., did:iyou:...)
    };

    /**
     * Resolve peer aliases via the iyou_home Contact Enclave bridge.
     * Single-flight batched (chunks <= 256 keys per RESOLVE_PEER_ALIASES frame)
     * with strictly in-memory Map caching (never persisted to Web Storage).
     * Returns a Promise resolving to { "<normalizedKey>": { nickname, trust_level, badge, is_blocked } }.
     */
    TauriBridgeClient.prototype.resolvePeerAliases = function (pubkeys) {
        var self = this;
        var tokens = Array.isArray(pubkeys) ? pubkeys : [pubkeys];
        var requested = [];
        var seenReq = new Set();
        var hits = {};
        var pendingPromises = [];

        tokens.forEach(function (raw) {
            var key = self._normalizeAliasKey(raw);
            if (!key || seenReq.has(key)) return;
            seenReq.add(key);
            requested.push(key);

            if (self._aliasCache.has(key)) {
                var cached = self._aliasCache.get(key);
                if (cached) hits[key] = cached;
                return;
            }

            if (self._aliasInFlight.has(key)) {
                pendingPromises.push(self._aliasInFlight.get(key));
                return;
            }

            var p = new Promise(function (resolve) {
                var list = self._aliasInFlightResolvers.get(key) || [];
                list.push(resolve);
                self._aliasInFlightResolvers.set(key, list);
            });
            self._aliasInFlight.set(key, p);
            self._aliasQueue.add(key);
            pendingPromises.push(p);
        });

        if (pendingPromises.length === 0) {
            return Promise.resolve(hits);
        }

        if (this._aliasQueue.size > 0 && this._aliasTimer === null) {
            this._aliasTimer = setTimeout(function () {
                self._flushAliasQueue();
            }, ALIAS_DEBOUNCE_MS);
        }

        return Promise.all(pendingPromises).then(function () {
            var merged = {};
            requested.forEach(function (key) {
                var entry = self._aliasCache.get(key);
                if (entry) merged[key] = entry;
            });
            return merged;
        });
    };

    TauriBridgeClient.prototype.isProcessingAliasFlush = function () {
        return this._aliasPendingBatches.length > 0;
    };

    TauriBridgeClient.prototype._settleAliasKey = function (key, value) {
        if (value !== undefined) {
            this._aliasCache.set(key, value);
        }
        var resolvers = this._aliasInFlightResolvers.get(key) || [];
        this._aliasInFlightResolvers.delete(key);
        this._aliasInFlight.delete(key);
        resolvers.forEach(function (fn) {
            try { fn(value || null); } catch (e) { /* ignore */ }
        });
    };

    TauriBridgeClient.prototype._flushAliasQueue = function () {
        this._aliasTimer = null;
        var self = this;
        var allKeys = Array.from(this._aliasQueue);
        this._aliasQueue.clear();

        if (allKeys.length === 0) return;

        // Chunk strictly to <= MAX_RESOLVE_KEYS (256) per wire frame
        var chunks = [];
        for (var i = 0; i < allKeys.length; i += MAX_RESOLVE_KEYS) {
            chunks.push(allKeys.slice(i, i + MAX_RESOLVE_KEYS));
        }

        chunks.forEach(function (keys) {
            self._aliasPendingBatches.push({ keys: keys });
        });

        var dispatchAll = function () {
            chunks.forEach(function (keys) {
                try {
                    self.socket.send(JSON.stringify({ type: "RESOLVE_PEER_ALIASES", pubkeys: keys }));
                } catch (err) {
                    console.error("Failed to send RESOLVE_PEER_ALIASES:", err);
                    self._failAliasBatch(self._dequeueAliasBatch(keys));
                }
            });
        };

        if (this.socket && this.socket.readyState === WebSocket.OPEN) {
            dispatchAll();
            return;
        }

        this._whenSocketOpen(SOCKET_OPEN_TIMEOUT)
            .then(function () {
                dispatchAll();
            })
            .catch(function () {
                chunks.forEach(function (keys) {
                    self._failAliasBatch(self._dequeueAliasBatch(keys));
                });
            });
    };

    TauriBridgeClient.prototype._dequeueAliasBatch = function (keys) {
        for (var i = 0; i < this._aliasPendingBatches.length; i++) {
            if (this._aliasPendingBatches[i].keys === keys ||
                this._aliasPendingBatches[i].keys.length === keys.length &&
                this._aliasPendingBatches[i].keys.every(function (k, idx) { return k === keys[idx]; })) {
                return this._aliasPendingBatches.splice(i, 1)[0];
            }
        }
        return null;
    };

    TauriBridgeClient.prototype._failAliasBatch = function (batch) {
        if (!batch || !batch.keys) return;
        var self = this;
        batch.keys.forEach(function (key) {
            // Do not negative-cache on transport failure so later reconnects can retry
            self._settleAliasKey(key, undefined);
        });
    };

    TauriBridgeClient.prototype._onPeerAliasesResolved = function (message) {
        var self = this;
        var matches = message.matches || {};
        var unknown = message.unknown || [];
        var settled = new Set();

        Object.keys(matches).forEach(function (key) {
            var normalized = self._normalizeAliasKey(key);
            settled.add(normalized);
            self._settleAliasKey(normalized, matches[key]);
        });
        unknown.forEach(function (key) {
            var normalized = self._normalizeAliasKey(key);
            settled.add(normalized);
            self._settleAliasKey(normalized, null);
        });

        var batch = this._aliasPendingBatches.shift();
        if (batch && batch.keys) {
            batch.keys.forEach(function (key) {
                if (!settled.has(key)) {
                    self._settleAliasKey(key, null);
                }
            });
        }
    };

    TauriBridgeClient.prototype.clearAliasCache = function () {
        var self = this;
        if (this._aliasTimer) {
            clearTimeout(this._aliasTimer);
            this._aliasTimer = null;
        }
        var inFlightKeys = Array.from(this._aliasInFlightResolvers.keys());
        inFlightKeys.forEach(function (k) { self._settleAliasKey(k, undefined); });
        this._aliasCache.clear();
        this._aliasQueue.clear();
        this._aliasPendingBatches = [];
    };

    TauriBridgeClient.prototype.getBridgeUrl = function () {
        if (typeof window !== "undefined" && window.talkContext && window.talkContext.bridgeWsUrl) {
            return window.talkContext.bridgeWsUrl;
        }
        var scriptTag = document.querySelector('script[src*="bridge_client.js"]');
        var url = (scriptTag && scriptTag.getAttribute("data-bridge-url")) || "";
        if (url) return url;
        if (typeof window !== "undefined" && window.TAURI_SIGNING_BRIDGE) return window.TAURI_SIGNING_BRIDGE;
        if (typeof window !== "undefined" && window.BRIDGE_WS_URL) return window.BRIDGE_WS_URL;
        return BRIDGE_URL;
    };

    TauriBridgeClient.prototype._resolveOpenWaiters = function (socket) {
        if (!this._openWaiters || !this._openWaiters.length) return;
        var waiters = this._openWaiters.splice(0, this._openWaiters.length);
        waiters.forEach(function (w) {
            if (w.timer) clearTimeout(w.timer);
            try { w.resolve(socket); } catch (e) { /* ignore */ }
        });
    };

    TauriBridgeClient.prototype._rejectOpenWaiters = function (err) {
        if (!this._openWaiters || !this._openWaiters.length) return;
        var error = (err instanceof Error) ? err : new Error(String(err || "Bridge WebSocket failed to open"));
        var waiters = this._openWaiters.splice(0, this._openWaiters.length);
        waiters.forEach(function (w) {
            if (w.timer) clearTimeout(w.timer);
            try { w.reject(error); } catch (e) { /* ignore */ }
        });
    };

    /**
     * Event-driven socket readiness helper backed by `_openWaiters`.
     * Resolves immediately when the socket is already OPEN; otherwise initiates
     * `connect()` and settles when `socket.onopen`, `socket.onerror`, or the
     * timeout fires (no interval polling).
     */
    TauriBridgeClient.prototype._whenSocketOpen = function (timeoutMs) {
        var self = this;
        var limit = (typeof timeoutMs === "number" && timeoutMs > 0) ? timeoutMs : SOCKET_OPEN_TIMEOUT;

        if (this.socket && this.socket.readyState === WebSocket.OPEN) {
            return Promise.resolve(this.socket);
        }

        return new Promise(function (resolve, reject) {
            var waiter = {
                resolve: resolve,
                reject: reject,
                timer: null
            };
            waiter.timer = setTimeout(function () {
                var idx = self._openWaiters.indexOf(waiter);
                if (idx !== -1) self._openWaiters.splice(idx, 1);
                reject(new Error("Bridge WebSocket open timed out after " + limit + "ms"));
            }, limit);

            self._openWaiters.push(waiter);
            self.connect();

            if (self.socket && self.socket.readyState === WebSocket.OPEN) {
                self._resolveOpenWaiters(self.socket);
            }
        });
    };

    TauriBridgeClient.prototype.connect = function (onMessage) {
        this._onMessage = onMessage || null;
        this.hydrateCachedPersona();
        if (this.connectionLock === "CONNECTING" || this.connectionLock === "OPEN") return;
        if (this.socket && this.socket.readyState <= 1) return;

        var self = this;
        var bridgeUrl = this.getBridgeUrl();
        if (!bridgeUrl) {
            this._rejectOpenWaiters(new Error("Bridge WebSocket URL is not configured"));
            return;
        }

        this.connectionLock = "CONNECTING";
        try {
            var socket = new WebSocket(bridgeUrl);
            var connected = false;
            var connectTimeout = setTimeout(function () {
                if (!connected) {
                    self.connectionLock = "IDLE";
                    try { socket.close(); } catch (x) { /* ignore */ }
                    self._rejectOpenWaiters(new Error("Bridge WebSocket connection timed out"));
                    if (self.isProcessing) self.showFallbackModal();
                }
            }, CONNECTION_TIMEOUT);

            socket.onopen = function () {
                connected = true;
                clearTimeout(connectTimeout);
                self.connectionLock = "OPEN";
                self.socket = socket;
                window.activeFeedSocket = socket;
                self._resolveOpenWaiters(socket);
                var bridgeStatusEl = document.getElementById("persona-bridge-status");
                if (bridgeStatusEl) {
                    bridgeStatusEl.textContent = "Bridge Connected";
                    bridgeStatusEl.className = "text-emerald-500 font-normal";
                }
                if (typeof window.updateMobileBridgeHealth === "function") {
                    window.updateMobileBridgeHealth(true);
                }
                if (self.pendingSignedPayload) return;
                socket.send(JSON.stringify({ type: "get_profile" }));
                self.queryVaultPersonas();
                // After a fresh socket/authenticated page render, re-push any
                // enclave key parked while the session was still logging in.
                self.flushPendingKeySync();
            };
            socket.onmessage = function (event) {
                self._handleMessage(event.data);
            };
            socket.onerror = function () {
                clearTimeout(connectTimeout);
                if (!connected) {
                    self.connectionLock = "IDLE";
                    self._rejectOpenWaiters(new Error("Bridge WebSocket connection error"));
                    if (self._personaQueryActive) self.markPersonaBridgeOffline();
                    if (self.isProcessing) self.showFallbackModal();
                }
            };
            socket.onclose = function () {
                clearTimeout(connectTimeout);
                self.socket = null;
                window.activeFeedSocket = null;
                self.connectionLock = "IDLE";
                if (!connected) {
                    self._rejectOpenWaiters(new Error("Bridge WebSocket closed before opening"));
                }
                var bridgeStatusEl = document.getElementById("persona-bridge-status");
                if (bridgeStatusEl) {
                    bridgeStatusEl.textContent = "Bridge Offline";
                    bridgeStatusEl.className = "text-slate-400 font-normal";
                }
                if (typeof window.updateMobileBridgeHealth === "function") {
                    window.updateMobileBridgeHealth(false);
                }
                if (self._personaQueryActive) self.markPersonaBridgeOffline();
            };
        } catch (err) {
            this.connectionLock = "IDLE";
            this._rejectOpenWaiters(err);
            if (this._personaQueryActive) this.markPersonaBridgeOffline();
            if (this.isProcessing) this.showFallbackModal();
        }
    };

    TauriBridgeClient.prototype.hydrateCachedPersona = function () {
        try {
            var raw = localStorage.getItem(WUN_ACTIVE_PERSONA_KEY);
            if (!raw) return;
            var cached = JSON.parse(raw);
            if (!cached || !cached.did) return;
            var sessionDid = (typeof window.CURRENT_SESSION_DID === "string") ? window.CURRENT_SESSION_DID : "";
            if (sessionDid && cached.did !== sessionDid) return;
            this.updateActivePersonaUI(cached);
        } catch (e) { /* ignore parse error */ }
    };

    TauriBridgeClient.prototype.updateActivePersonaUI = function (profile) {
        if (!profile) return;
        if (profile && profile.did) {
            try {
                localStorage.setItem(WUN_ACTIVE_PERSONA_KEY, JSON.stringify({
                    name: profile.display_name || profile.profile_name || profile.name || profile.label || '',
                    handle: profile.handle || '',
                    level: profile.level !== undefined ? profile.level : profile.derivation_index,
                    did: profile.did
                }));
            } catch (e) { /* ignore storage quotas */ }
        }
        var labelEl = document.getElementById("active-persona-display-name") || document.getElementById("active-persona-label");
        var altLabelEl = document.getElementById("active-persona-label");
        var levelEl = document.getElementById("active-persona-level");
        var dotEl = document.getElementById("active-persona-dot");

        var nameStr = "";
        if (profile.handle) {
            nameStr = "@" + String(profile.handle).replace(/^@/, "");
        } else if (labelEl && labelEl.textContent && labelEl.textContent.trim().startsWith("@")) {
            nameStr = labelEl.textContent.trim();
        } else if (profile.display_name || profile.profile_name || profile.name || profile.label) {
            nameStr = profile.display_name || profile.profile_name || profile.name || profile.label;
        } else if (profile.npub) {
            nameStr = profile.npub.slice(0, 14) + "...";
        } else if (profile.did) {
            nameStr = profile.did.slice(0, 16) + "...";
        } else {
            nameStr = "Sovereign";
        }

        if (labelEl) {
            labelEl.textContent = nameStr;
            labelEl.title = profile.did || profile.nostr_pubkey_hex || nameStr;
        }
        if (altLabelEl && altLabelEl !== labelEl) {
            altLabelEl.textContent = nameStr;
            altLabelEl.title = profile.did || profile.nostr_pubkey_hex || nameStr;
        }

        var level = profile.level !== undefined ? profile.level : profile.derivation_index;
        var levelStr = (level === 1) ? "L1" : (level ? "L" + level : "L2");
        if (levelEl) {
            levelEl.textContent = levelStr;
            levelEl.className = "text-[10px] px-1 py-0.5 rounded font-bold transition-colors duration-150 " +
                (levelStr === "L1"
                    ? "bg-violet-100 dark:bg-violet-950/80 text-violet-700 dark:text-violet-300"
                    : "bg-amber-100 dark:bg-amber-950/80 text-amber-700 dark:text-amber-300");
        }

        if (dotEl) {
            dotEl.className = "w-2 h-2 rounded-full bg-emerald-500 animate-pulse inline-block";
            dotEl.title = "Active: " + nameStr + " (" + levelStr + ")";
        }
    };

    /**
     * Realign the Django session with the enclave's newly-activated persona.
     * Fires whenever the bridge reports a persona whose DID diverges from the
     * server-rendered session DID (`window.CURRENT_SESSION_DID`). On success the
     * session is re-anchored to the persona's isolated link deck; the page is
     * refreshed across all routes (including /dashboard) to eliminate cross-persona
     * DOM state leakage.
     */
    TauriBridgeClient.prototype.handlePersonaChanged = function (profile, manualSwitch) {
        if (!profile) return;
        var did = profile.did || profile.active_did || "";
        var sessionDid = (typeof window.CURRENT_SESSION_DID === "string") ? window.CURRENT_SESSION_DID : "";
        if (!did || !sessionDid || did === sessionDid) return;

        // Guard active Level 1 sessions against background persona hijacking
        var activeLvl = (typeof window.ACTIVE_PERSONA_LEVEL === "number") ? window.ACTIVE_PERSONA_LEVEL : 1;
        if (activeLvl === 1 && !manualSwitch) {
            console.warn("[Bridge] Suppressing background persona re-anchor to preserve active Level 1 session (DID: " + did + ")");
            return;
        }

        if (this._isSwitchingPersona) {
            console.warn("[Bridge] Persona switch already in flight, ignoring duplicate event");
            return;
        }
        var profileId = profile.profile_id || profile.id || did;
        if (this._lastSwitchedProfileId && profileId === this._lastSwitchedProfileId) {
            return;
        }
        this._isSwitchingPersona = true;
        this._lastSwitchedProfileId = profileId;

        var name = profile.display_name || profile.profile_name || profile.name || profile.label || "";
        var level = profile.level !== undefined ? profile.level : (profile.derivation_index || 1);
        if (typeof level === "string") level = parseInt(level, 10) || 1;

        var payload = {
            did: did,
            persona_name: String(name),
            level: level,
            manual_switch: !!manualSwitch
        };
        var csrfToken = (typeof getCsrfToken === "function")
            ? getCsrfToken()
            : ((typeof getCookie === "function") ? getCookie("csrftoken") : "");

        var self = this;
        try {
            fetch("/api/auth/persona-switch/", {
                method: "POST",
                credentials: "same-origin",
                headers: {
                    "Content-Type": "application/json",
                    "X-CSRFToken": csrfToken
                },
                body: JSON.stringify(payload)
            }).then(function (res) {
                return res.json().catch(function () { return null; });
            }).then(function (data) {
                if (data && data.success) {
                    window.CURRENT_SESSION_DID = did;
                    var activeHandle = data.handle || profile.handle || "";
                    try {
                        localStorage.setItem(WUN_ACTIVE_PERSONA_KEY, JSON.stringify({
                            did: did,
                            name: String(name),
                            handle: String(activeHandle),
                            level: level
                        }));
                    } catch (e) { /* ignore storage quotas */ }
                    window.dispatchEvent(new CustomEvent("persona:session-reanchored", { detail: data }));
                    var label = activeHandle ? "@" + String(activeHandle).replace(/^@/, "") : (name || did);
                    if (typeof showToast === "function") {
                        showToast("Session re-anchored to " + label);
                    }
                    var currentHash = window.location.hash;
                    if (currentHash && !window.location.hash) {
                        window.location.hash = currentHash;
                    }
                    window.location.reload();
                } else {
                    console.warn("Persona re-anchor rejected:", data && data.error ? data.error : "unknown response");
                }
            }).catch(function (err) {
                console.error("Persona re-anchor failed:", err);
            }).finally(function () {
                self._isSwitchingPersona = false;
            });
        } catch (e) {
            this._isSwitchingPersona = false;
            console.warn("Persona switch failed with exception:", e.message || e);
        }
    };

    /**
     * Background POST of the enclave-synced Secp256k1 pubkey to the Django
     * session so server-side relay queries always use the true signing identity
     * instead of a DID-derived placeholder.  Best-effort — never blocks UI.
     *
     * When the session rejects with 401 (login in progress / not yet
     * authenticated) the key is parked in window.pendingKeySync so the
     * post-login flush re-pushes it immediately — no manual cache clear.
     */
    TauriBridgeClient.prototype.syncKeysToServer = function (nostrPubkeyHex) {
        if (!nostrPubkeyHex || !isHex64(nostrPubkeyHex)) return;
        // Suppress unauthenticated key-sync: when the session is anonymous the
        // bridge would otherwise flood POST /api/auth/sync-keys/ on every
        // connect/reconnect and the 401 rejection churns a tight retry loop.
        var sessionDid = (typeof window.CURRENT_SESSION_DID === "string") ? window.CURRENT_SESSION_DID : "";
        if (!sessionDid || sessionDid === "None" || sessionDid === "") {
            // User is unauthenticated or anonymous; suppress server key sync
            return;
        }
        try {
            fetch("/api/auth/sync-keys/", {
                method: "POST",
                credentials: "same-origin",
                headers: {
                    "Content-Type": "application/json",
                    "X-CSRFToken": getCsrfToken()
                },
                body: JSON.stringify({ nostr_pubkey_hex: nostrPubkeyHex })
            }).then(function (res) {
                if (res.status === 401) {
                    // Not authenticated yet — park the enclave key so the
                    // post-login flush can upload it immediately.
                    window.pendingKeySync = nostrPubkeyHex;
                    try {
                        if (typeof localStorage !== "undefined") {
                            localStorage.setItem("nostr_pubkey_hex", nostrPubkeyHex);
                        }
                    } catch (e) { /* ignore storage quotas */ }
                } else if (res.ok && window.pendingKeySync) {
                    window.pendingKeySync = null;
                }
            }).catch(function () { /* background sync is best-effort */ });
        } catch (e) { /* ignore */ }
    };

    /**
     * Push any key parked by a previous 401 (window.pendingKeySync) to the
     * server. Wired to the post-login flush: once the session is authenticated
     * the re-push succeeds, clears the flag, and the enclave key is live.
     */
    TauriBridgeClient.prototype.flushPendingKeySync = function () {
        var pending = window.pendingKeySync;
        if (!pending || !isHex64(pending)) return;
        this.syncKeysToServer(pending);
    };

    /**
     * Query the iyou_home enclave for the active persona list with a bounded
     * timeout. Arms a 2500ms timer; if the bridge never answers (or the socket
     * dies), the dropdown degrades to an explicit offline state.
     */
    TauriBridgeClient.prototype.queryVaultPersonas = function () {
        var self = this;
        var now = Date.now();
        if (this._personaQueryActive && (now - (this._personaQueryStartedAt || 0) < 3000)) {
            return;
        }
        this._personaQueryActive = true;
        this._personaQueryStartedAt = now;

        var container = document.getElementById("persona-list-container");
        if (container && (!window.enclavePersonas || window.enclavePersonas.length === 0)) {
            container.innerHTML = '<div class="px-2 py-2 text-slate-400 text-center text-[11px] animate-pulse">Querying local vault personas...</div>';
        }

        var socket = this.socket;
        if (socket && socket.readyState === WebSocket.OPEN) {
            socket.send(JSON.stringify({ type: "list_profiles" }));
            socket.send(JSON.stringify({ type: "LIST_PERSONAS" }));
        } else {
            this.connect();
        }

        if (this._personaQueryTimer) clearTimeout(this._personaQueryTimer);
        this._personaQueryTimer = setTimeout(function () {
            self._personaQueryTimer = null;
            if (self._personaQueryActive) self.markPersonaBridgeOffline();
        }, PERSONA_QUERY_TIMEOUT_MS);
    };

    /**
     * Degrade the persona switcher to an explicit offline state: replace the
     * list with an "Enclave Offline" notice and flip the bridge status pill to
     * amber. Idempotent — safe to call repeatedly.
     */
    TauriBridgeClient.prototype.markPersonaBridgeOffline = function () {
        this._personaQueryActive = false;
        if (this._personaQueryTimer) {
            clearTimeout(this._personaQueryTimer);
            this._personaQueryTimer = null;
        }
        var container = document.getElementById("persona-list-container");
        if (container) {
            container.innerHTML = '<div class="px-3 py-3 text-center" id="persona-bridge-offline-notice">' +
                '<div class="text-[11px] font-mono text-amber-500 font-semibold mb-1">⚠️ Local Enclave Offline (Read-Only Session)</div>' +
                '<p class="text-[10px] text-slate-400 leading-tight">Your browser session is authenticated, but no local signing enclave was detected on this device. Start iyou_home on desktop (or use iyou_mobile) to sign posts and votes.</p>' +
                '</div>';
        }
        var pill = document.getElementById("persona-bridge-status");
        if (pill) {
            pill.textContent = "BRIDGE OFFLINE";
            pill.className = "text-amber-500 font-normal";
        }
        if (typeof window.updateMobileBridgeHealth === "function") {
            window.updateMobileBridgeHealth(false);
        }
    };

    TauriBridgeClient.prototype.renderPersonaDropdownList = function (profiles) {
        var container = document.getElementById("persona-list-container");
        if (!container) return;

        if (!profiles || profiles.length === 0) {
            container.innerHTML = '<div class="px-2 py-2 text-slate-400 text-center text-[11px]">No active personas found in vault.</div>';
            return;
        }

        var activePk = window.activeProfile ? (window.activeProfile.nostr_pubkey_hex || window.activeProfile.pubkey_hex || window.activeProfile.pubkey) : null;
        var activeId = window.activeProfile ? (window.activeProfile.id || window.activeProfile.profile_id) : null;

        var html = "";
        profiles.forEach(function (p) {
            var pId = p.id || p.profile_id || p.nostr_pubkey_hex || "";
            var pPk = p.nostr_pubkey_hex || p.pubkey_hex || p.pubkey || "";
            var isActive = (activeId && pId && String(activeId) === String(pId)) || (activePk && pPk && String(activePk).toLowerCase() === String(pPk).toLowerCase());

            var name = "";
            if (p.handle) {
                name = "@" + String(p.handle).replace(/^@/, "");
            } else if (p.display_name || p.profile_name || p.name || p.label) {
                name = p.display_name || p.profile_name || p.name || p.label;
            } else if (p.npub) {
                name = p.npub.slice(0, 14) + "...";
            } else if (p.did) {
                name = p.did.slice(0, 16) + "...";
            } else if (pPk) {
                name = pPk.slice(0, 10) + "...";
            } else {
                name = "Persona";
            }
            var level = p.level !== undefined ? p.level : p.derivation_index;
            var levelStr = (level === 1) ? "L1" : (level ? "L" + level : "L2");

            var badgeClass = (levelStr === "L1")
                ? "bg-violet-100 dark:bg-violet-950/80 text-violet-700 dark:text-violet-300"
                : "bg-amber-100 dark:bg-amber-950/80 text-amber-700 dark:text-amber-300";

            var activeDot = isActive
                ? '<span class="w-1.5 h-1.5 rounded-full bg-emerald-500 shrink-0"></span>'
                : '<span class="w-1.5 h-1.5 rounded-full bg-transparent shrink-0"></span>';

            var activeBg = isActive
                ? 'bg-violet-50/80 dark:bg-violet-950/40 text-violet-900 dark:text-violet-200 font-semibold border-violet-300 dark:border-violet-700/60'
                : 'hover:bg-slate-50 dark:hover:bg-slate-800/60 text-slate-700 dark:text-slate-300 border-transparent';

            html += '<button type="button" ' +
                'onclick="switchPersona(\'' + escapeAttr(pId) + '\')" ' +
                'class="w-full text-left px-2.5 py-1.5 rounded-lg flex items-center justify-between gap-2 border transition text-xs ' + activeBg + '">' +
                '<div class="flex items-center gap-2 min-w-0">' +
                activeDot +
                '<span class="truncate">' + escapeHtml(name) + '</span>' +
                '</div>' +
                '<span class="text-[10px] px-1 py-0.5 rounded font-bold shrink-0 ' + badgeClass + '">' +
                escapeHtml(levelStr) +
                '</span>' +
                '</button>';
        });

        container.innerHTML = html;
    };

    TauriBridgeClient.prototype._handleMessage = function (data) {
        try {
            var message = JSON.parse(data);

            if (message.type === "profiles_list" || message.type === "LIST_PERSONAS_RESPONSE" || message.type === "personas_list") {
                var rawProfiles = message.profiles || message.personas || message.payload || [];
                // Filter out Level 0 Anchor identity (level === 0, derivation_index === 0, is_anchor, or ANCHOR role)
                var validProfiles = rawProfiles.filter(function (p) {
                    if (!p) return false;
                    if (p.level === 0 || p.derivation_index === 0) return false;
                    if (p.is_anchor === true || p.role === "ANCHOR" || p.name === "ANCHOR") return false;
                    return true;
                });
                window.enclavePersonas = validProfiles;
                // The enclave answered: disarm the persona query timeout and
                // restore the default connected pill state.
                this._personaQueryActive = false;
                if (this._personaQueryTimer) {
                    clearTimeout(this._personaQueryTimer);
                    this._personaQueryTimer = null;
                }
                var bridgeStatusEl = document.getElementById("persona-bridge-status");
                if (bridgeStatusEl) {
                    bridgeStatusEl.textContent = "Bridge Connected";
                    bridgeStatusEl.className = "text-emerald-500 font-normal";
                }
                this.renderPersonaDropdownList(validProfiles);
                return;
            }

            if (message.type === "profile_sync" && message.profile) {
                if (message.profile.nostr_pubkey_hex && isHex64(message.profile.nostr_pubkey_hex) && !message.profile.npub) {
                    message.profile.npub = hexToNpub(message.profile.nostr_pubkey_hex);
                }
                // Dispatch custom event for Layer 1 header and persona enclave hydration
                window.dispatchEvent(new CustomEvent("meshProfileSync", { detail: message.profile }));
            }

            if (message.type === "profile_sync" || message.type === "profile_activated" || message.type === "active_profile_changed" || message.type === "SET_ACTIVE_PERSONA_RESPONSE") {
                var prof = message.profile || message.active_profile || message.persona;
                if (prof) {
                    if (prof.nostr_pubkey_hex && isHex64(prof.nostr_pubkey_hex) && !prof.npub) {
                        prof.npub = hexToNpub(prof.nostr_pubkey_hex);
                    }
                    var previousPubkey = window.activeProfile ? (window.activeProfile.nostr_pubkey_hex || window.activeProfile.pubkey_hex) : null;
                    var previousDid = window.activeProfile ? window.activeProfile.did : null;
                    window.activeProfile = prof;

                    // Persist the enclave's true Secp256k1 Nostr pubkey so every
                    // downstream signature/query uses the real identity instead of a
                    // DID-derived placeholder, and mirror it into the Django session.
                    // RFC-007: Allow any active non-anchor sovereign persona (level >= 1,
                    // never L0) matching CURRENT_SESSION_DID to sync its 64-hex Secp256k1 key.
                    var rawProfLevel = prof.level !== undefined ? prof.level : prof.derivation_index;
                    var profLevel = rawProfLevel !== undefined && rawProfLevel !== null
                        ? (typeof rawProfLevel === "string" ? parseInt(rawProfLevel, 10) : rawProfLevel)
                        : undefined;
                    var isOperationalPersona = (profLevel === undefined || (!isNaN(profLevel) && profLevel >= 1));
                    var sessionDid = (typeof window.CURRENT_SESSION_DID === "string") ? window.CURRENT_SESSION_DID : "";
                    var isSessionMatch = (!sessionDid || !prof.did || prof.did === sessionDid);

                    if (isOperationalPersona && isSessionMatch) {
                        var syncedHex = prof.nostr_pubkey_hex || prof.pubkey_hex || prof.pubkey || "";
                        if (syncedHex) {
                            try { localStorage.setItem("nostr_pubkey_hex", String(syncedHex)); } catch (e) { /* ignore storage quotas */ }
                        }
                        if (isHex64(syncedHex)) {
                            this.syncKeysToServer(syncedHex.toLowerCase());
                        } else {
                            // A previously parked key may now be authenticated.
                            this.flushPendingKeySync();
                        }
                    } else {
                        console.debug("[Bridge] Skipping key sync for non-matching or L0 persona (level: " + profLevel + ", did: " + prof.did + ")");
                    }

                    this.updateActivePersonaUI(prof);
                    // A graduated did:web account still carries a one-shot queue
                    // of contacts/bookmarks that must be re-signed by the enclave.
                    if (window.PENDING_SOVEREIGN_MIGRATION && String(window.USER_DID || "").indexOf("did:key:") === 0) {
                        this._runPendingSovereignMigration();
                    }
                    var isManual = !!(this._manualPersonaSwitch || message.type === "SET_ACTIVE_PERSONA_RESPONSE");
                    this._manualPersonaSwitch = false;
                    this.handlePersonaChanged(prof, isManual);
                    if (window.enclavePersonas && window.enclavePersonas.length > 0) {
                        this.renderPersonaDropdownList(window.enclavePersonas);
                    }
                    if (!(message.type === "profile_sync" && message.profile)) {
                        window.dispatchEvent(new CustomEvent("meshProfileSync", { detail: prof }));
                    }
                    window.dispatchEvent(new CustomEvent("persona:changed", { detail: prof }));

                    var newPubkey = prof.nostr_pubkey_hex || prof.pubkey_hex;
                    var identityChanged =
                        (previousPubkey && newPubkey && previousPubkey !== newPubkey) ||
                        (previousDid && prof.did && previousDid !== prof.did);
                    if (identityChanged) {
                        // Identity switch: local trust view is stale, invalidate and re-scan.
                        this.clearAliasCache();
                    }
                    if (window.trustLens && typeof window.trustLens.reset === "function") {
                        window.trustLens.reset();
                    }
                    if (window.trustLens && typeof window.trustLens.scan === "function") {
                        window.trustLens.scan();
                    }
                }
                return;
            }

            if (message.type === "enclave_lock_state") {
                this._onEnclaveLockState(message);
                return;
            }

            if (message.type === "signing_pending") {
                this._onSigningPending(message);
                return;
            }

            if (message.type === "peer_aliases_resolved") {
                this._onPeerAliasesResolved(message);
                return;
            }

            if (message.type === "OMNI_SIGN_RESPONSE") {
                this._signingPending = null;
                var env = message.envelope || message;
                var did = "";
                if (env && Array.isArray(env.tags)) {
                    var pTag = env.tags.find(function (t) { return t && t[0] === "p"; });
                    if (pTag && pTag[1]) did = pTag[1];
                }
                var activeDid = (typeof window !== "undefined" && window.activeProfile && window.activeProfile.did) || "";
                var omniResult = {
                    type: "OMNI_SIGN_RESPONSE",
                    protocol: message.protocol || "POLY_V2",
                    req_id: message.req_id || null,
                    voter_did: (env && (env.voter_did || env.did)) || did || activeDid,
                    signature: (env && (env.sig || env.signature || env.voter_ed25519_signature)) || "",
                    content: (env && env.content) || "",
                    envelope: env
                };
                var omniItem = this._takeResolver(this._omniSignResolvers, message.req_id);
                if (omniItem) {
                    if (omniItem.timer) clearTimeout(omniItem.timer);
                    if (typeof omniItem.resolve === "function") {
                        omniItem.resolve(omniResult);
                    }
                }
                if (typeof window !== "undefined" && typeof window.dispatchEvent === "function" && typeof CustomEvent === "function") {
                    window.dispatchEvent(new CustomEvent("bridge:omni_sign_response", { detail: omniResult }));
                }
                return;
            }

            if (message.type === "POLY_CREDENTIAL_PRESENTATION" || message.type === "POLY_CREDENTIAL_RESPONSE") {
                var credResult = message.vp || message.presentation || message.credential_proof || message;
                var credItem = this._takeResolver(this._credResolvers, message.req_id);
                if (credItem) {
                    if (credItem.timer) clearTimeout(credItem.timer);
                    if (typeof credItem.resolve === "function") {
                        credItem.resolve(credResult);
                    }
                }
                return;
            }

            if (message.type === "signed_event") {
                this.isProcessing = false;
                this._signingPending = null;
                var signedEvent = message.event || message;
                var reqId = message.req_id || message.request_id || "";
                var signEntry = this._takeResolver(this._signResolvers, reqId);
                var targetEvent = (signEntry && signEntry.event) || this.pendingEvent || signedEvent;
                if (targetEvent && signedEvent) {
                    if (signedEvent.id) targetEvent.id = signedEvent.id;
                    if (signedEvent.sig) targetEvent.sig = signedEvent.sig;
                    if (signedEvent.pubkey) targetEvent.pubkey = signedEvent.pubkey;
                    if (signedEvent.tags && (!targetEvent.tags || !targetEvent.tags.length)) {
                        targetEvent.tags = signedEvent.tags;
                    }
                }
                this.pendingEvent = targetEvent;
                if (this._onMessage) {
                    this._onMessage(targetEvent || signedEvent, signedEvent);
                }
                if (signEntry) {
                    if (signEntry.timer) clearTimeout(signEntry.timer);
                    if (typeof signEntry.resolve === "function") {
                        signEntry.resolve(targetEvent || signedEvent);
                    } else if (typeof signEntry === "function") {
                        signEntry(targetEvent || signedEvent);
                    }
                }
                return;
            }

            if (message.type === "error" || message.status === "error" || (message.type && message.type.toLowerCase().indexOf("error") !== -1)) {
                this.isProcessing = false;
                this._signingPending = null;
                var errCode = message.code || message.reason || "BRIDGE_ERROR";
                var errMsg = message.message || message.reason || message.error || "Bridge signing request failed.";
                if (errCode === "ERR_ENCLAVE_LOCKED") {
                    this._onEnclaveLockState({ type: "enclave_lock_state", locked: true, reason: errCode });
                }
                var errObj = new Error(errMsg);
                errObj.code = errCode;
                var failedOmni = this._takeResolver(this._omniSignResolvers, message.req_id);
                if (failedOmni) {
                    if (failedOmni.timer) clearTimeout(failedOmni.timer);
                    if (typeof failedOmni.reject === "function") failedOmni.reject(errObj);
                }
                var failedCred = this._takeResolver(this._credResolvers, message.req_id);
                if (failedCred) {
                    if (failedCred.timer) clearTimeout(failedCred.timer);
                    if (typeof failedCred.reject === "function") failedCred.reject(errObj);
                }
                var failedSign = this._takeResolver(this._signResolvers, message.req_id);
                if (failedSign) {
                    if (failedSign.timer) clearTimeout(failedSign.timer);
                    if (typeof failedSign.resolve === "function") {
                        failedSign.resolve(failedSign.event || this.pendingEvent || null);
                    } else if (typeof failedSign === "function") {
                        failedSign(this.pendingEvent || null);
                    }
                }
                return;
            }

        } catch (err) {
            console.error("Error handling Tauri message:", err);
            showToast("Error processing bridge response.", true);
            this._resetProcessing();
        }
    };

    TauriBridgeClient.prototype._takeResolver = function (queue, reqId) {
        if (!queue || !queue.length) return null;
        if (reqId) {
            for (var i = 0; i < queue.length; i++) {
                if (queue[i] && queue[i].reqId === reqId) {
                    return queue.splice(i, 1)[0];
                }
            }
        }
        return queue.shift();
    };

    TauriBridgeClient.prototype._onEnclaveLockState = function (message) {
        var isLocked = (typeof message.locked === "boolean")
            ? message.locked
            : (typeof message.is_locked === "boolean")
                ? message.is_locked
                : (String(message.state || "").toLowerCase() === "locked");
        this._enclaveLocked = isLocked;
        this._enclaveLockState = {
            locked: isLocked,
            state: isLocked ? "locked" : "unlocked",
            reason: message.reason || null,
            grace_remaining_secs: typeof message.grace_remaining_secs === "number" ? message.grace_remaining_secs : null,
            raw: message
        };
        if (typeof window !== "undefined") {
            window.enclaveLocked = isLocked;
        }
        var lockStatusEl = document.getElementById("persona-bridge-status");
        if (lockStatusEl) {
            if (isLocked) {
                lockStatusEl.textContent = "Enclave Locked";
                lockStatusEl.className = "text-amber-500 font-normal";
            } else {
                lockStatusEl.textContent = "Bridge Connected";
                lockStatusEl.className = "text-emerald-500 font-normal";
            }
        }
        if (typeof window !== "undefined" && typeof window.dispatchEvent === "function" && typeof CustomEvent === "function") {
            window.dispatchEvent(new CustomEvent("enclave:lock_state", { detail: this._enclaveLockState }));
            window.dispatchEvent(new CustomEvent("bridge:enclave_lock_state", { detail: this._enclaveLockState }));
        }
    };

    TauriBridgeClient.prototype._extendPendingSignTimeout = function (reqId, timeoutMs) {
        var targetMs = (typeof timeoutMs === "number" && timeoutMs > 0)
            ? Math.max(timeoutMs, OMNI_SIGN_TIMEOUT_MS)
            : OMNI_SIGN_TIMEOUT_MS;
        var self = this;
        var extendEntry = function (list, isOmni) {
            if (!list || !list.length) return;
            var entry = null;
            if (reqId) {
                for (var i = 0; i < list.length; i++) {
                    if (list[i] && list[i].reqId === reqId) {
                        entry = list[i];
                        break;
                    }
                }
            }
            if (!entry && list.length === 1) {
                entry = list[0];
            }
            if (!entry || typeof entry !== "object") return;
            if (entry.timer) clearTimeout(entry.timer);
            entry.timeoutMs = targetMs;
            entry.timer = setTimeout(function () {
                var idx = list.indexOf(entry);
                if (idx !== -1) list.splice(idx, 1);
                if (isOmni) {
                    if (typeof entry.reject === "function") {
                        entry.reject(new Error("Enclave bridge OMNI_SIGN_REQUEST timed out."));
                    }
                } else {
                    if (self.isProcessing) self.showFallbackModal();
                    if (typeof entry.resolve === "function") {
                        entry.resolve(entry.event || self.pendingEvent);
                    }
                }
            }, targetMs);
        };
        extendEntry(this._signResolvers, false);
        extendEntry(this._omniSignResolvers, true);
    };

    TauriBridgeClient.prototype._onSigningPending = function (message) {
        var pendingDetail = {
            req_id: message.req_id || message.request_id || null,
            action: message.action || message.request_type || null,
            reason: message.reason || message.confirmation_reason || null,
            message: message.message || "Confirm signing request in iyou_home.",
            timeout_ms: typeof message.timeout_ms === "number" ? message.timeout_ms : OMNI_SIGN_TIMEOUT_MS,
            raw: message
        };
        this._signingPending = pendingDetail;
        this._extendPendingSignTimeout(pendingDetail.req_id, pendingDetail.timeout_ms);
        if (typeof window !== "undefined" && typeof window.dispatchEvent === "function" && typeof CustomEvent === "function") {
            window.dispatchEvent(new CustomEvent("enclave:signing_pending", { detail: pendingDetail }));
            window.dispatchEvent(new CustomEvent("bridge:signing_pending", { detail: pendingDetail }));
        }
    };

    TauriBridgeClient.prototype.signEvent = function (event, options) {
        this.isProcessing = true;
        this.pendingEvent = event;
        var self = this;
        var isGovernanceBallot = !!(
            event &&
            (event.kind === 1112 || event.kind === 30023 || event.type === "OMNI_SIGN_REQUEST")
        );
        var responseTimeoutMs = (options && typeof options.timeoutMs === "number" && options.timeoutMs > 0)
            ? options.timeoutMs
            : (isGovernanceBallot ? OMNI_SIGN_TIMEOUT_MS : SIGN_EVENT_TIMEOUT_MS);
        var reqId = uuidv4();
        var request = { type: "sign_event", event: event, req_id: reqId };

        var entry = {
            resolve: null,
            timer: null,
            event: event,
            reqId: reqId,
            timeoutMs: responseTimeoutMs
        };

        var promise = new Promise(function (resolve) {
            entry.resolve = resolve;
            self._signResolvers = self._signResolvers || [];
            self._signResolvers.push(entry);
            entry.timer = setTimeout(function () {
                var idx = self._signResolvers.indexOf(entry);
                if (idx !== -1) {
                    self._signResolvers.splice(idx, 1);
                    if (self.isProcessing) self.showFallbackModal();
                    resolve(self.pendingEvent || event);
                }
            }, responseTimeoutMs);
        });

        this._whenSocketOpen(SOCKET_OPEN_TIMEOUT)
            .then(function (socket) {
                try {
                    socket.send(JSON.stringify(request));
                } catch (err) {
                    var idx = self._signResolvers.indexOf(entry);
                    if (idx !== -1) {
                        self._signResolvers.splice(idx, 1);
                        if (entry.timer) clearTimeout(entry.timer);
                        if (self.isProcessing) self.showFallbackModal();
                        entry.resolve(self.pendingEvent || event);
                    }
                }
            })
            .catch(function () {
                var idx = self._signResolvers.indexOf(entry);
                if (idx !== -1) {
                    self._signResolvers.splice(idx, 1);
                    if (entry.timer) clearTimeout(entry.timer);
                    if (self.isProcessing) self.showFallbackModal();
                    entry.resolve(self.pendingEvent || event);
                }
            });

        return promise;
    };

    /**
     * Request sovereign Ed25519 signature over a canonical governance ballot
     * (OMNI_SIGN_REQUEST / POLY_V2). Uses a 60s (60000ms) response timeout by
     * default so users reviewing the interactive ballot prompt in iyou_home do
     * not time out mid-read.
     */
    TauriBridgeClient.prototype.omniSignRequest = function (params, options) {
        params = params || {};
        var self = this;
        var protocol = params.protocol || "POLY_V2";
        var pollId = String(params.poll_id || params.pollId || "");
        var optionId = String(params.option_id || params.optionId || "");
        var timestamp = params.timestamp || Math.floor(Date.now() / 1000);
        var profileId = params.profile_id || params.profileId || null;
        var reqId = params.req_id || params.request_id || uuidv4();
        var timeoutMs = (options && typeof options.timeoutMs === "number" && options.timeoutMs > 0)
            ? options.timeoutMs
            : ((typeof params.timeoutMs === "number" && params.timeoutMs > 0)
                ? params.timeoutMs
                : OMNI_SIGN_TIMEOUT_MS);

        var payload = Object.assign(
            {},
            (params.payload && typeof params.payload === "object") ? params.payload : {},
            {
                poll_id: pollId,
                option_id: optionId,
                timestamp: timestamp
            }
        );

        var requestFrame = {
            type: "OMNI_SIGN_REQUEST",
            protocol: protocol,
            poll_id: pollId,
            option_id: optionId,
            timestamp: timestamp,
            profile_id: profileId,
            req_id: reqId,
            payload: payload
        };

        return new Promise(function (resolve, reject) {
            self._omniSignResolvers = self._omniSignResolvers || [];
            var entry = {
                resolve: resolve,
                reject: reject,
                timer: null,
                reqId: reqId,
                timeoutMs: timeoutMs
            };
            entry.timer = setTimeout(function () {
                var idx = self._omniSignResolvers.indexOf(entry);
                if (idx !== -1) {
                    self._omniSignResolvers.splice(idx, 1);
                    reject(new Error("Enclave bridge OMNI_SIGN_REQUEST timed out."));
                }
            }, timeoutMs);
            self._omniSignResolvers.push(entry);

            self._whenSocketOpen(SOCKET_OPEN_TIMEOUT)
                .then(function (socket) {
                    try {
                        socket.send(JSON.stringify(requestFrame));
                    } catch (err) {
                        var idx = self._omniSignResolvers.indexOf(entry);
                        if (idx !== -1) self._omniSignResolvers.splice(idx, 1);
                        if (entry.timer) clearTimeout(entry.timer);
                        reject(err);
                    }
                })
                .catch(function (err) {
                    var idx = self._omniSignResolvers.indexOf(entry);
                    if (idx !== -1) self._omniSignResolvers.splice(idx, 1);
                    if (entry.timer) clearTimeout(entry.timer);
                    reject(err);
                });
        });
    };

    /**
     * Request W3C Verifiable Presentation matching geographic scope and credential type.
     * Dispatches POLY_CREDENTIAL_REQUEST over Port 9001 bridge using `_whenSocketOpen()`.
     */
    TauriBridgeClient.prototype.polyCredentialRequest = function (params, options) {
        params = params || {};
        var self = this;
        var scope = params.scope || (typeof window !== "undefined" ? window.GEOGRAPHIC_SCOPE : "") || "";
        var credType = params.credential_type || params.required_credential_type || "CivicResidency";
        var challenge = params.challenge || ("poly_challenge_" + Date.now());
        var reqId = params.req_id || params.request_id || uuidv4();
        var timeoutMs = (options && typeof options.timeoutMs === "number" && options.timeoutMs > 0)
            ? options.timeoutMs
            : OMNI_SIGN_TIMEOUT_MS;

        var requestFrame = {
            type: "POLY_CREDENTIAL_REQUEST",
            required_credential_type: credType,
            challenge: challenge,
            scope: scope,
            req_id: reqId
        };

        return new Promise(function (resolve, reject) {
            self._credResolvers = self._credResolvers || [];
            var entry = {
                resolve: resolve,
                reject: reject,
                timer: null,
                reqId: reqId,
                timeoutMs: timeoutMs
            };
            entry.timer = setTimeout(function () {
                var idx = self._credResolvers.indexOf(entry);
                if (idx !== -1) {
                    self._credResolvers.splice(idx, 1);
                    reject(new Error("Enclave bridge POLY_CREDENTIAL_REQUEST timed out."));
                }
            }, timeoutMs);
            self._credResolvers.push(entry);

            self._whenSocketOpen(SOCKET_OPEN_TIMEOUT)
                .then(function (socket) {
                    try {
                        socket.send(JSON.stringify(requestFrame));
                    } catch (err) {
                        var idx = self._credResolvers.indexOf(entry);
                        if (idx !== -1) self._credResolvers.splice(idx, 1);
                        if (entry.timer) clearTimeout(entry.timer);
                        reject(err);
                    }
                })
                .catch(function (err) {
                    var idx = self._credResolvers.indexOf(entry);
                    if (idx !== -1) self._credResolvers.splice(idx, 1);
                    if (entry.timer) clearTimeout(entry.timer);
                    reject(err);
                });
        });
    };

    /**
     * Update profile metadata on the local enclave authority (RFC-006).
     * Dispatches SET_PROFILE_METADATA over the Port 9001 bridge WebSocket.
     */
    TauriBridgeClient.prototype.setProfileMetadata = async function ({ profile_id, handle, display_name, avatar_url, banner_url, bio } = {}) {
        if (!this.socket || this.socket.readyState !== WebSocket.OPEN) {
            console.info("[Bridge] Enclave bridge is offline, skipping SET_PROFILE_METADATA");
            return;
        }
        try {
            const payload = {
                type: "SET_PROFILE_METADATA",
                profile_id: profile_id || "",
                handle: handle !== undefined ? String(handle).replace(/^@/, "").trim() : undefined,
                display_name: display_name !== undefined ? String(display_name).trim() : undefined,
                avatar_url: avatar_url || undefined,
                banner_url: banner_url || undefined,
                bio: bio || undefined
            };
            this.socket.send(JSON.stringify(payload));
        } catch (err) {
            console.warn("[Bridge] Error sending SET_PROFILE_METADATA frame:", err);
        }
    };

    // ---------- NIP-04 End-to-End DM Cryptography ----------
    //
    // Primary path: the iyou_home enclave bridge performs real NIP-04
    // encryption/decryption (secp256k1 ECDH + AES-256-CBC). Frames are
    // correlated by peer pubkey, mirroring the sign_event/list_profiles
    // request pattern. When the bridge is offline, Web Crypto helpers fall
    // back to a per-conversation session cipher so offline DMs stay readable.

    TauriBridgeClient.prototype.nip04Encrypt = function (recipientPubkeyHex, plaintext) {
        var self = this;
        var peerHex = String(recipientPubkeyHex || "").toLowerCase();
        plaintext = String(plaintext == null ? "" : plaintext);
        if (!isHex64(peerHex) || !plaintext) {
            return Promise.reject(new Error("NIP-04 encrypt requires a valid 64-char peer pubkey and a message"));
        }
        if (this.socket && this.socket.readyState === WebSocket.OPEN) {
            return this._nip04BridgeRequest("NIP04_ENCRYPT", "NIP04_ENCRYPT_RESPONSE", peerHex, plaintext)
                .then(function (msg) {
                    if (msg.encrypted_payload) return msg.encrypted_payload;
                    throw new Error("NIP-04 response missing encrypted_payload");
                })
                .catch(function () {
                    return nip04WebCryptoEncrypt(peerHex, plaintext);
                });
        }
        return nip04WebCryptoEncrypt(peerHex, plaintext);
    };

    TauriBridgeClient.prototype.nip04Decrypt = function (senderPubkeyHex, encryptedPayload) {
        var self = this;
        var senderHex = String(senderPubkeyHex || "").toLowerCase();
        if (!isHex64(senderHex) || !encryptedPayload) {
            return Promise.reject(new Error("NIP-04 decrypt requires a valid 64-char sender pubkey and a payload"));
        }
        var gracefulFallback = "[Encrypted Message — Open Enclave to Decrypt]";
        if (this.socket && this.socket.readyState === WebSocket.OPEN) {
            return this._nip04BridgeRequest("NIP04_DECRYPT", "NIP04_DECRYPT_RESPONSE", senderHex, encryptedPayload)
                .then(function (msg) {
                    return msg.plaintext || msg.payload || msg.content || gracefulFallback;
                })
                .catch(function () {
                    return nip04WebCryptoDecrypt(senderHex, encryptedPayload).catch(function () {
                        return gracefulFallback;
                    });
                });
        }
        return nip04WebCryptoDecrypt(senderHex, encryptedPayload).catch(function () {
            return gracefulFallback;
        });
    };

    TauriBridgeClient.prototype._nip04BridgeRequest = function (frameType, responseType, peerHex, content) {
        var self = this;
        var frame = { type: frameType, peer_pubkey: peerHex, content: content };
        return new Promise(function (resolve, reject) {
            function awaitResponse(event) {
                var msg = null;
                try { msg = JSON.parse(event.data); } catch (err) { return; }
                if (msg && msg.type === responseType && String(msg.peer_pubkey || "").toLowerCase() === peerHex) {
                    cleanup();
                    resolve(msg);
                }
            }
            function cleanup() {
                clearTimeout(deadline);
                try { self.socket.removeEventListener("message", awaitResponse); } catch (err) {}
            }
            var deadline = setTimeout(function () {
                cleanup();
                reject(new Error("NIP-04 bridge request timed out"));
            }, SOCKET_OPEN_TIMEOUT);
            try { self.socket.addEventListener("message", awaitResponse); } catch (err) {
                cleanup();
                reject(err);
                return;
            }
            try {
                self.socket.send(JSON.stringify(frame));
            } catch (err) {
                cleanup();
                reject(err);
            }
        });
    };

    TauriBridgeClient.prototype.getEffectivePubkey = async function (options) {
        var opts = options || {};
        // Passive load-time probes (contact buttons, relationship scans) must
        // never surface the "unlock" prompt; only an explicit user action does.
        var isPassive = opts.silent === true;
        var hasSession = !!(window.IS_AUTHENTICATED || window.userPubkey || window.userNpub);
        var isValidHex = function (val) {
            return typeof val === "string" && val.length === 64 && /^[a-fA-F0-9]{64}$/.test(val);
        };

        var resolveKey = function () {
            if (window.activeProfile) {
                var ap = window.activeProfile.nostr_pubkey_hex || window.activeProfile.pubkey_hex || window.activeProfile.pubkey;
                if (isValidHex(ap)) return ap.toLowerCase();
            }
            try {
                var ls = localStorage.getItem("nostr_pubkey_hex");
                if (isValidHex(ls)) return ls.toLowerCase();
            } catch (e) { /* ignore */ }
            if (typeof window.userPubkey !== "undefined" && isValidHex(window.userPubkey)) {
                return window.userPubkey.toLowerCase();
            }
            return null;
        };

        var key = resolveKey();
        if (key) return key;

        // Passive probes never wait on the enclave: fall straight through to
        // window globals so page-load scans stay fast and silent.
        if (!isPassive && this.socket && (this.socket.readyState === WebSocket.OPEN || this.socket.readyState === WebSocket.CONNECTING)) {
            try {
                if (this.socket.readyState === WebSocket.OPEN) {
                    this.socket.send(JSON.stringify({ type: "get_profile" }));
                }
            } catch (e) { /* ignore */ }

            var start = Date.now();
            while (Date.now() - start < 1500) {
                await new Promise(function (res) { setTimeout(res, 100); });
                key = resolveKey();
                if (key) return key;
            }
        }

        if (isPassive) {
            // No prompt, no throw: callers fall back to window globals.
            return null;
        }
        var msg = "Unlock iyou_home to sync your Nostr key";
        if (!hasSession) {
            // Anonymous visitors have no enclave to unlock — reject quietly so
            // interactive callers still short-circuit without spawning a toast.
            throw new Error(msg);
        }
        if (typeof window.showToast === "function") {
            window.showToast(msg, true);
        }
        throw new Error(msg);
    };

    TauriBridgeClient.prototype.broadcastToRelays = function (signedEvent, relayList, onDone) {
        var depCtx = (typeof window !== "undefined" && window.DEPENDENT_CONTEXT) ? window.DEPENDENT_CONTEXT : null;
        if (depCtx && depCtx.is_dependent && String(depCtx.bracket || "").toUpperCase() === "U14") {
            if (signedEvent && (signedEvent.kind === 0 || signedEvent.kind === 1)) {
                var filterLocal = function (list) {
                    return (list || []).filter(function (r) {
                        var n = String(r).toLowerCase();
                        return n.indexOf("127.0.0.1") !== -1 || n.indexOf("localhost") !== -1;
                    });
                };
                relayList = filterLocal(relayList || getRelays());
            }
        }

        if (typeof window !== "undefined" && window.relayPool && typeof window.relayPool.broadcast === "function") {
            window.relayPool.broadcast(signedEvent, relayList).then(function (res) {
                if (res.localSuccess) showSovereignToast("Sovereign Copy Saved.");
                if (onDone) {
                    onDone(res.localSuccess, res.globalSuccess);
                }
            }).catch(function () {
                if (onDone) onDone(false, false);
            });
            return;
        }

        var relays = relayList || getRelays();
        var remaining = relays.length;
        var localRelaySuccess = false;
        var anyGlobalSuccess = false;

        function checkDone() {
            if (remaining > 0) return;
            if (localRelaySuccess) showSovereignToast("Sovereign Copy Saved.");
            if (onDone) {
                onDone(localRelaySuccess, anyGlobalSuccess);
            }
        }

        relays.forEach(function (relayUrl) {
            var isLocal = relayUrl.indexOf("127.0.0.1:9003") !== -1 || relayUrl.indexOf("localhost:9003") !== -1;
            var finished = false;
            var done = function () {
                if (finished) return;
                finished = true;
                remaining--;
                checkDone();
            };

            try {
                var ws = new WebSocket(relayUrl);
                ws.onopen = function () { ws.send(JSON.stringify(["EVENT", signedEvent])); };
                ws.onmessage = function (event) {
                    try {
                        var msg = JSON.parse(event.data);
                        if (msg[0] === "OK") {
                            if (isLocal) localRelaySuccess = true;
                            else anyGlobalSuccess = true;
                        }
                    } catch (e) { /* ignore */ }
                    try { ws.close(); } catch (e) { /* ignore */ }
                    done();
                };
                ws.onerror = function () { done(); };
                ws.onclose = function () { done(); };
                setTimeout(function () { try { ws.close(); } catch (e) { /* ignore */ } done(); }, RELAY_BROADCAST_TIMEOUT);
            } catch (err) {
                done();
            }
        });
    };

    /**
     * Re-sign the social graph inherited from a graduated did:web account.
     * Runs once, only on a sovereign did:key session with an enclave bridge,
     * and clears the server-side queue via /api/account/graduation-ack/.
     */
    TauriBridgeClient.prototype._runPendingSovereignMigration = async function () {
        var pending = window.PENDING_SOVEREIGN_MIGRATION;
        var did = String(window.USER_DID || window.CURRENT_SESSION_DID || "");
        if (!pending || this._sovereignMigrationStarted || did.indexOf("did:key:") !== 0) {
            return;
        }
        var contacts = Array.isArray(pending.contacts) ? pending.contacts : [];
        var bookmarks = Array.isArray(pending.bookmarks) ? pending.bookmarks : [];
        if (!contacts.length && !bookmarks.length) {
            window.PENDING_SOVEREIGN_MIGRATION = null;
            return;
        }
        this._sovereignMigrationStarted = true;
        var self = this;
        try {
            var templates = [];
            if (contacts.length) {
                templates.push({
                    kind: 3,
                    content: "",
                    tags: contacts
                        .filter(function (c) { return c && /^[0-9a-fA-F]{64}$/.test(c.pubkey || ""); })
                        .map(function (c) {
                            return ["p", c.pubkey.toLowerCase(), c.relay || "wss://relay.iyou.me", c.petname || ""];
                        })
                });
            }
            if (bookmarks.length) {
                templates.push({
                    kind: 10004,
                    content: "",
                    tags: bookmarks
                        .filter(function (id) { return /^[0-9a-fA-F]{64}$/.test(id || ""); })
                        .map(function (id) { return ["e", id.toLowerCase()]; })
                });
            }
            for (var i = 0; i < templates.length; i++) {
                var template = templates[i];
                template.created_at = Math.floor(Date.now() / 1000);
                var signed = await self.signEvent(template);
                if (signed && signed.id) {
                    await self.broadcastToRelays(signed);
                }
            }
            await fetch("/api/account/graduation-ack/", {
                method: "POST",
                headers: {
                    "Content-Type": "application/json",
                    "X-CSRFToken": getCsrfToken()
                },
                credentials: "same-origin"
            });
            window.PENDING_SOVEREIGN_MIGRATION = null;
            if (typeof showToast === "function") {
                showToast("Sovereign social graph restored", "success");
            }
        } catch (err) {
            console.warn("[Bridge] Sovereign graph migration deferred:", err);
            self._sovereignMigrationStarted = false;
        }
    };

    TauriBridgeClient.prototype.showFallbackModal = function () {
        var event = this.pendingEvent;
        if (!event) return;
        var modal = document.getElementById("fallbackModal");
        var unsignedField = document.getElementById("fallbackUnsigned");
        var signedField = document.getElementById("fallbackSigned");
        if (!modal || !unsignedField) return;
        unsignedField.value = JSON.stringify(event, null, 2);
        if (signedField) signedField.value = "";
        this.pendingSignedPayload = event;
        modal.classList.remove("hidden");
    };

    TauriBridgeClient.prototype.closeFallbackModal = function () {
        var modal = document.getElementById("fallbackModal");
        if (modal) modal.classList.add("hidden");
        this.isProcessing = false;
        this.pendingEvent = null;
        this.pendingSignedPayload = null;
        this._clearPendingSignResolvers();
        if (typeof window.setComposerButtonLoading === "function") {
            window.setComposerButtonLoading(false);
        }
        if (typeof window.cancelSignatureWait === "function") {
            window.cancelSignatureWait();
        }
        this.resetPostState();
    };

    TauriBridgeClient.prototype._clearPendingSignResolvers = function () {
        if (this._signResolvers && this._signResolvers.length) {
            this._signResolvers.forEach(function (entry) {
                if (entry && entry.timer) clearTimeout(entry.timer);
            });
            this._signResolvers = [];
        }
    };

    TauriBridgeClient.prototype.submitSignedEvent = function () {
        var signedField = document.getElementById("fallbackSigned");
        if (!signedField) return;
        var raw = signedField.value.trim();
        if (!raw) {
            showToast("Paste a signed event JSON first.", true);
            return;
        }
        var signedEvent;
        try {
            signedEvent = JSON.parse(raw);
        } catch (e) {
            showToast("Invalid JSON. Please check the signed event.", true);
            return;
        }
        if (!signedEvent.id || !signedEvent.sig) {
            showToast("Signed event must contain 'id' and 'sig' fields.", true);
            return;
        }
        this.closeFallbackModal();
        this.pendingEvent = signedEvent;
        if (this._onMessage) {
            this._onMessage(signedEvent, signedEvent);
        }
    };

    TauriBridgeClient.prototype._resetProcessing = function () {
        this.isProcessing = false;
        this.pendingEvent = null;
        this._clearPendingSignResolvers();
        var btnText = document.getElementById("profileBtnText");
        var btnLoading = document.getElementById("profileBtnLoading");
        var saveBtn = document.getElementById("profileSaveBtn");
        if (btnText) btnText.classList.remove("hidden");
        if (btnLoading) btnLoading.classList.add("hidden");
        if (saveBtn) saveBtn.disabled = false;
    };

    TauriBridgeClient.prototype.resetPostState = function () {
        this.isProcessing = false;
        this.pendingEvent = null;
        this.pendingVote = null;
        this.pendingPoll = false;
        this._clearPendingSignResolvers();
        if (typeof window.pendingReply !== "undefined") window.pendingReply = null;

        var btn = document.getElementById("postButton");
        var textSpan = document.getElementById("postButtonText");
        var loadingSpan = document.getElementById("postButtonLoading");
        if (btn) btn.disabled = false;
        if (textSpan) textSpan.classList.remove("hidden");
        if (loadingSpan) loadingSpan.classList.add("hidden");

        var pubBtn = document.getElementById("publishPollBtn");
        if (pubBtn) { pubBtn.disabled = false; pubBtn.textContent = "Publish Poll"; }
    };

    // ---------- Tab Switching ----------

    function switchTab(tabName) {
        var validTabs = ["profile", "deck", "settings", "account"];
        if (validTabs.indexOf(tabName) === -1) tabName = "profile";

        document.querySelectorAll(".tab-panel").forEach(function (panel) {
            panel.classList.toggle("hidden", panel.id !== ("tab-" + tabName));
        });

        document.querySelectorAll(".tab-btn").forEach(function (btn) {
            var isActive = btn.dataset.tab === tabName;
            btn.classList.toggle("border-violet-600", isActive);
            btn.classList.toggle("text-violet-600", isActive);
            btn.classList.toggle("dark:text-violet-400", isActive);
            btn.classList.toggle("font-bold", isActive);
            btn.classList.toggle("border-transparent", !isActive);
            btn.classList.toggle("text-slate-500", !isActive);
        });

        if (window.history && window.history.replaceState) {
            window.history.replaceState(null, null, "#" + tabName);
        } else {
            window.location.hash = "#" + tabName;
        }
        try {
            localStorage.setItem(WUN_DASHBOARD_TAB_KEY, tabName);
        } catch (e) { /* ignore */ }
    }

    // ---------- Persona Switcher API ----------
    // Note: _persona_enclave.html is the sole owner of window.togglePersonaDropdown
    // and document click-outside dismissal (RFC-007 §6).

    window.switchPersona = function (profileId) {
        if (window.bridgeClient) {
            window.bridgeClient._manualPersonaSwitch = true;
        }
        var socket = window.activeFeedSocket || (window.bridgeClient && window.bridgeClient.socket);
        if (!socket || socket.readyState !== WebSocket.OPEN) {
            console.warn('Bridge socket not connected');
            showToast("Bridge socket not connected.", true);
            return;
        }
        socket.send(JSON.stringify({
            type: "set_active_profile",
            profile_id: profileId
        }));
        var dropdown = document.getElementById('persona-switcher-dropdown');
        if (dropdown) dropdown.classList.add('hidden');
        var btn = document.getElementById('persona-switcher-btn');
        if (btn) btn.setAttribute('aria-expanded', 'false');
    };

    TauriBridgeClient.prototype.hexToNpub = hexToNpub;

    // ---------- Public API ----------

    window.omniHexToNpub = hexToNpub;
    window.bridgeClient = new TauriBridgeClient();
    window.tauriBridge = window.bridgeClient;
    window.bridgeClient.hydrateCachedPersona();
    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', function () {
            if (window.bridgeClient) window.bridgeClient.hydrateCachedPersona();
        });
    }
    window.escapeHtml = escapeHtml;
    window.escapeAttr = escapeAttr;
    window.getCookie = getCookie;
    window.getCsrfToken = getCsrfToken;
    window.getRelays = getRelays;
    window.setRelays = setRelays;
    window.showToast = window.showToast || showToast;
    window.showSovereignToast = showSovereignToast;
    window.switchTab = switchTab;
    window.uuidv4 = uuidv4;

    /**
     * Post-login pubkey sync: dispatch POST /api/auth/sync-keys/ with the
     * enclave-synced key cached in localStorage or on the active profile so the
     * server-side session is authoritative before the first feed/profile render.
     */
    window.syncNostrPubkeyIfAvailable = function () {
        var pubkey = null;
        try { pubkey = localStorage.getItem("nostr_pubkey_hex"); } catch (e) { /* ignore */ }
        if (!pubkey || !isHex64(pubkey)) {
            var ap = window.activeProfile;
            pubkey = ap ? (ap.nostr_pubkey_hex || ap.pubkey_hex || null) : null;
        }
        if (!pubkey || !isHex64(pubkey)) return;
        if (typeof bridgeClient === "undefined" || !bridgeClient || !bridgeClient.syncKeysToServer) return;
        bridgeClient.syncKeysToServer(pubkey.toLowerCase());
    };
})();
