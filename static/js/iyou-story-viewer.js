/**
 * iyou-story-viewer.js — Zero-dependency Shadow DOM <iyou-story-viewer> Web Component.
 *
 * Designed to be embedded natively by iyou_snap, iyou_wun, and iyou_chat with zero CSS leakage.
 * Supports:
 * - el.open(rings, startAuthorIndex = 0, options = {})
 * - el.openAuthor(authorDid, options = {})
 * - el.openDirectSnap(snapPayload, options = {})
 * - el.close()
 */
(function (root, factory) {
  var helpers = factory(root);
  if (typeof module === "object" && module.exports) {
    module.exports = helpers;
  }
  if (root) {
    root.IyouStoryViewerHelpers = helpers;
  }
})(typeof globalThis !== "undefined" ? globalThis : this, function (root) {
  "use strict";

  var POLICY_META = {
    ephemeral_24h: { label: "24h Ephemeral", badgeClass: "policy-ephemeral" },
    view_once: { label: "Strict View-Once", badgeClass: "policy-view-once" },
    keep_in_chat: { label: "Keep in Chat", badgeClass: "policy-keep" },
  };

  function truncateDid(did) {
    var text = String(did || "").trim();
    if (text.length <= 22) return text || "anonymous";
    return text.slice(0, 14) + "…" + text.slice(-6);
  }

  function formatRelativeTime(isoString, nowMs) {
    if (!isoString) return "";
    var parsed = Date.parse(isoString);
    if (Number.isNaN(parsed)) return "";
    var diffSec = Math.max(0, Math.floor(((nowMs || Date.now()) - parsed) / 1000));
    if (diffSec < 60) return "just now";
    if (diffSec < 3600) return Math.floor(diffSec / 60) + "m ago";
    if (diffSec < 86400) return Math.floor(diffSec / 3600) + "h ago";
    return Math.floor(diffSec / 86400) + "d ago";
  }

  function base64UrlDecodeBytes(b64url) {
    var cleaned = String(b64url || "").trim().replace(/-/g, "+").replace(/_/g, "/");
    while (cleaned.length % 4 !== 0) {
      cleaned += "=";
    }
    if (typeof Buffer !== "undefined") {
      return new Uint8Array(Buffer.from(cleaned, "base64"));
    }
    var binary = atob(cleaned);
    var out = new Uint8Array(binary.length);
    for (var i = 0; i < binary.length; i += 1) {
      out[i] = binary.charCodeAt(i);
    }
    return out;
  }

  async function decryptDirectSnapBuffer(ciphertextBuffer, dekB64Url, ivB64Url) {
    var webCrypto = (root && root.crypto) || (typeof crypto !== "undefined" ? crypto : null);
    if (!webCrypto || !webCrypto.subtle) {
      throw new Error("WebCrypto SubtleCrypto is unavailable for AES-GCM decryption.");
    }
    var rawKey = base64UrlDecodeBytes(dekB64Url);
    var iv = base64UrlDecodeBytes(ivB64Url);
    var key = await webCrypto.subtle.importKey(
      "raw",
      rawKey,
      { name: "AES-GCM" },
      false,
      ["decrypt"]
    );
    return webCrypto.subtle.decrypt({ name: "AES-GCM", iv: iv }, key, ciphertextBuffer);
  }

  function resolveDirectPolicyMeta(policy) {
    var key =
      typeof policy === "object" && policy !== null
        ? String(policy.retention || "ephemeral_24h").trim().toLowerCase()
        : String(policy || "ephemeral_24h").trim().toLowerCase();
    return POLICY_META[key] || POLICY_META.ephemeral_24h;
  }

  function normalizeDirectSnap(payload) {
    var p = payload || {};
    var rawPolicy = p.direct_policy !== undefined ? p.direct_policy : p.directPolicy;
    var policy =
      typeof rawPolicy === "object" && rawPolicy !== null
        ? String(rawPolicy.retention || "ephemeral_24h").trim().toLowerCase()
        : String(rawPolicy || "ephemeral_24h").trim().toLowerCase();
    if (!POLICY_META[policy]) policy = "ephemeral_24h";

    var nestedNoSs =
      typeof rawPolicy === "object" && rawPolicy !== null && rawPolicy.no_screenshot_hint !== undefined
        ? Boolean(rawPolicy.no_screenshot_hint)
        : false;
    var noScreenshotHint = Boolean(nestedNoSs || p.no_screenshot_hint || p.noScreenshotHint);
    var allowReplay =
      policy === "view_once"
        ? false
        : Boolean(p.allow_replay !== false && p.allowReplay !== false);
    var sha = String(p.sha256 || p.blossom_sha256 || p.blossomSha256 || "").trim().toLowerCase();
    var snapId = String(p.id || p.snap_id || sha || "direct-snap");
    return {
      id: snapId,
      author_did: String(p.author_did || p.authorDid || "Direct Snap"),
      nostr_pubkey_hex: String(p.author_pubkey || p.nostr_pubkey_hex || p.authorPubkey || ""),
      blossom_url: String(p.blob_url || p.blossom_url || p.snap_url || p.snapUrl || "").trim(),
      blossom_sha256: sha,
      mime_type: String(p.mime || p.mime_type || "image/webp").trim().toLowerCase(),
      dek: String(p.dek || "").trim(),
      iv: String(p.iv || "").trim(),
      caption: String(p.caption || "").trim(),
      duration_seconds: Number(p.duration_seconds || p.durationSeconds || 7) || 7,
      created_at: p.created_at || new Date().toISOString(),
      expires_at: p.expires_at !== undefined ? p.expires_at : null,
      direct_policy: policy,
      allow_replay: allowReplay,
      no_screenshot_hint: noScreenshotHint,
    };
  }

  function createViewOnceTracker() {
    var consumed = new Set();
    return {
      isConsumed: function (snapKey) {
        return consumed.has(String(snapKey || ""));
      },
      markConsumed: function (snapKey) {
        var key = String(snapKey || "");
        if (!key || consumed.has(key)) return false;
        consumed.add(key);
        return true;
      },
    };
  }

  function getRingItems(ring) {
    if (!ring || typeof ring !== "object") return [];
    if (Array.isArray(ring.items) && ring.items.length > 0) return ring.items;
    if (Array.isArray(ring.stories) && ring.stories.length > 0) return ring.stories;
    return [];
  }

  function buildReplyFallbackUrl(chatBaseUrl, detail) {
    var base = String(chatBaseUrl || "https://chat.iyou.me").replace(/\/+$/, "");
    var d = detail || {};
    return (
      base +
      "/?peer=" +
      encodeURIComponent(d.authorDid || "") +
      "&story_reply=" +
      encodeURIComponent(d.snapId || "") +
      "&text=" +
      encodeURIComponent(d.replyText || "")
    );
  }

  var SHADOW_STYLES = [
    ":host { position: fixed; inset: 0; z-index: 10050; display: none; font-family: ui-sans-serif, system-ui, -apple-system, sans-serif; color: #f8fafc; }",
    ":host([open]) { display: flex; }",
    "* { box-sizing: border-box; }",
    ".scrim { position: fixed; inset: 0; background: rgba(11, 15, 25, 0.95); backdrop-filter: blur(12px); display: flex; align-items: center; justify-content: center; padding: 12px; }",
    ".frame { position: relative; width: 100%; max-width: 420px; height: min(92vh, 760px); aspect-ratio: 9 / 16; background: #020617; border-radius: 24px; overflow: hidden; border: 1px solid rgba(148, 163, 184, 0.22); box-shadow: 0 28px 80px rgba(0, 0, 0, 0.72); display: flex; flex-direction: column; justify-content: space-between; touch-action: pan-x; user-select: none; }",
    "@media (max-width: 480px) { .scrim { padding: 0; } .frame { max-width: 100vw; height: 100dvh; border-radius: 0; border: 0; } }",
    ".stage { position: absolute; inset: 0; display: flex; align-items: center; justify-content: center; background: #020617; transition: filter 140ms ease, opacity 140ms ease; }",
    ".stage.shield-blurred { filter: blur(28px); opacity: 0.2; }",
    ".stage img, .stage video { width: 100%; height: 100%; object-fit: cover; display: block; }",
    ".guard-media { user-select: none; -webkit-user-select: none; -webkit-touch-callout: none; -webkit-user-drag: none; }",
    ".stage .locked-view { text-align: center; padding: 32px; color: #cbd5e1; }",
    ".locked-view .lock-badge { display: inline-flex; padding: 6px 12px; border-radius: 999px; background: rgba(244, 63, 94, 0.16); border: 1px solid rgba(244, 63, 94, 0.45); color: #fda4af; font-size: 11px; font-weight: 700; letter-spacing: 0.04em; text-transform: uppercase; margin-bottom: 10px; }",
    ".top-chrome { position: relative; z-index: 4; padding: 12px 12px 24px; background: linear-gradient(180deg, rgba(2, 6, 23, 0.85) 0%, rgba(2, 6, 23, 0.35) 68%, transparent 100%); }",
    ".progress-row { display: flex; gap: 4px; margin-bottom: 10px; }",
    ".progress-track { flex: 1; height: 3px; border-radius: 999px; background: rgba(255, 255, 255, 0.25); overflow: hidden; }",
    ".progress-fill { height: 100%; width: 0%; background: #facc15; border-radius: 999px; transition: width 60ms linear; }",
    ".header-row { display: flex; align-items: center; justify-content: space-between; gap: 8px; }",
    ".author-meta { display: flex; align-items: center; gap: 8px; min-width: 0; }",
    ".avatar-ring { width: 34px; height: 34px; border-radius: 999px; background: linear-gradient(135deg, #facc15, #eab308); color: #0b0f19; font-weight: 800; font-size: 12px; display: flex; align-items: center; justify-content: center; flex-shrink: 0; }",
    ".author-text { min-width: 0; }",
    ".author-line { display: flex; align-items: center; gap: 6px; font-size: 13px; font-weight: 700; color: #fff; }",
    ".author-did { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; max-width: 170px; }",
    ".rel-time { font-size: 11px; font-weight: 500; color: #cbd5e1; opacity: 0.85; flex-shrink: 0; }",
    ".status-pill { display: inline-flex; align-items: center; gap: 4px; margin-top: 2px; padding: 2px 8px; border-radius: 999px; background: rgba(234, 179, 8, 0.18); border: 1px solid rgba(250, 204, 21, 0.4); color: #fde047; font-size: 10px; max-width: 220px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }",
    ".header-actions { display: flex; align-items: center; gap: 6px; flex-shrink: 0; }",
    ".icon-btn { width: 32px; height: 32px; border-radius: 999px; border: 1px solid rgba(255, 255, 255, 0.2); background: rgba(11, 15, 25, 0.65); color: #f8fafc; cursor: pointer; display: inline-flex; align-items: center; justify-content: center; font-size: 13px; }",
    ".icon-btn:hover { border-color: #facc15; color: #facc15; }",
    ".policy-bar { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 8px; }",
    ".pill-badge { display: inline-flex; align-items: center; padding: 3px 9px; border-radius: 999px; font-size: 10px; font-weight: 700; letter-spacing: 0.03em; text-transform: uppercase; }",
    ".policy-ephemeral { background: rgba(234, 179, 8, 0.2); border: 1px solid rgba(250, 204, 21, 0.5); color: #fde047; }",
    ".policy-view-once { background: rgba(244, 63, 94, 0.22); border: 1px solid rgba(251, 113, 133, 0.55); color: #fda4af; }",
    ".policy-keep { background: rgba(16, 185, 129, 0.2); border: 1px solid rgba(52, 211, 153, 0.5); color: #6ee7b7; }",
    ".advisory-pill { background: rgba(15, 23, 42, 0.85); border: 1px solid rgba(251, 191, 36, 0.5); color: #fcd34d; }",
    ".gesture-layer { position: absolute; inset: 74px 0 86px 0; z-index: 3; cursor: pointer; }",
    ".bottom-chrome { position: relative; z-index: 4; padding: 24px 12px 14px; background: linear-gradient(0deg, rgba(2, 6, 23, 0.92) 0%, rgba(2, 6, 23, 0.45) 70%, transparent 100%); display: flex; flex-direction: column; gap: 8px; }",
    ".caption-box { font-size: 13px; line-height: 1.4; color: #f8fafc; text-shadow: 0 1px 4px rgba(0, 0, 0, 0.85); word-break: break-word; }",
    ".reply-form { display: flex; align-items: center; gap: 6px; }",
    ".reply-input { flex: 1; height: 38px; border-radius: 999px; border: 1px solid rgba(255, 255, 255, 0.24); background: rgba(15, 23, 42, 0.72); color: #fff; padding: 0 14px; font-size: 12px; outline: none; }",
    ".reply-input:focus { border-color: #facc15; }",
    ".reply-send { height: 38px; padding: 0 14px; border-radius: 999px; border: 0; background: #facc15; color: #0b0f19; font-weight: 800; font-size: 12px; cursor: pointer; flex-shrink: 0; }",
    ".reply-send:hover { background: #fde047; }",
    ".paused-chip { position: absolute; top: 50%; left: 50%; transform: translate(-50%, -50%); z-index: 5; padding: 6px 14px; border-radius: 999px; background: rgba(11, 15, 25, 0.78); border: 1px solid rgba(250, 204, 21, 0.5); color: #facc15; font-size: 11px; font-weight: 700; display: none; }",
    ".paused-chip.visible { display: inline-flex; }",
    ".hidden { display: none !important; }",
  ].join("\n");

  if (typeof HTMLElement !== "undefined" && typeof customElements !== "undefined") {
    class IyouStoryViewer extends HTMLElement {
      constructor() {
        super();
        this.attachShadow({ mode: "open" });

        this._rings = [];
        this._authorIdx = 0;
        this._itemIdx = 0;
        this._mode = "stories"; // "stories" | "direct"
        this._directSnap = null;
        this._muted = true;
        this._paused = false;
        this._rafId = null;
        this._segmentStartMs = 0;
        this._elapsedMs = 0;
        this._durationMs = 5000;
        this._sentReceipts = new Set();
        this._viewOnceTracker = createViewOnceTracker();
        this._activeObjectUrls = [];
        this._guardActive = false;

        this._pointerDownTime = 0;
        this._pointerDownY = 0;
        this._pointerDownX = 0;
        this._holdTimer = null;
        this._wasHeld = false;

        this._onKeyDown = this._handleKeyDown.bind(this);
        this._onVisibilityChange = this._handleVisibilityGuard.bind(this);
        this._onWindowBlur = this._handleBlurGuard.bind(this);
        this._onWindowFocus = this._handleFocusGuard.bind(this);
        this._onBlockContext = function (evt) {
          evt.preventDefault();
        };
        this._renderShell();
      }

      get apiBase() {
        return String(this.getAttribute("data-api-base") || "").replace(/\/+$/, "");
      }

      get chatUrl() {
        return String(this.getAttribute("data-chat-url") || "https://chat.iyou.me").replace(/\/+$/, "");
      }

      _renderShell() {
        this.shadowRoot.innerHTML =
          "<style>" + SHADOW_STYLES + "</style>" +
          '<div class="scrim" part="scrim">' +
            '<div class="frame" part="frame">' +
              '<div class="stage" id="stage"></div>' +
              '<div class="paused-chip" id="paused-chip">PAUSED</div>' +
              '<div class="top-chrome">' +
                '<div class="progress-row" id="progress-row"></div>' +
                '<div class="header-row">' +
                  '<div class="author-meta">' +
                    '<div class="avatar-ring" id="avatar-ring">S</div>' +
                    '<div class="author-text">' +
                      '<div class="author-line">' +
                        '<span class="author-did" id="author-did"></span>' +
                        '<span class="rel-time" id="rel-time"></span>' +
                      "</div>" +
                      '<div class="status-pill hidden" id="status-pill"></div>' +
                    "</div>" +
                  "</div>" +
                  '<div class="header-actions">' +
                    '<button type="button" class="icon-btn" id="mute-btn" aria-label="Toggle mute" title="Toggle sound">🔇</button>' +
                    '<button type="button" class="icon-btn" id="close-btn" aria-label="Close story viewer" title="Close">✕</button>' +
                  "</div>" +
                "</div>" +
                '<div class="policy-bar hidden" id="policy-bar"></div>' +
              "</div>" +
              '<div class="gesture-layer" id="gesture-layer" aria-label="Tap left for previous, right for next, hold to pause, swipe down to close"></div>' +
              '<div class="bottom-chrome">' +
                '<div class="caption-box hidden" id="caption-box"></div>' +
                '<form class="reply-form" id="reply-form">' +
                  '<input type="text" class="reply-input" id="reply-input" maxlength="280" placeholder="Reply in iyou_chat…" autocomplete="off" />' +
                  '<button type="submit" class="reply-send">Reply</button>' +
                "</form>" +
              "</div>" +
            "</div>" +
          "</div>";

        this._stageEl = this.shadowRoot.getElementById("stage");
        this._progressRowEl = this.shadowRoot.getElementById("progress-row");
        this._avatarEl = this.shadowRoot.getElementById("avatar-ring");
        this._authorDidEl = this.shadowRoot.getElementById("author-did");
        this._relTimeEl = this.shadowRoot.getElementById("rel-time");
        this._statusPillEl = this.shadowRoot.getElementById("status-pill");
        this._policyBarEl = this.shadowRoot.getElementById("policy-bar");
        this._captionEl = this.shadowRoot.getElementById("caption-box");
        this._pausedChipEl = this.shadowRoot.getElementById("paused-chip");
        this._muteBtn = this.shadowRoot.getElementById("mute-btn");
        this._closeBtn = this.shadowRoot.getElementById("close-btn");
        this._gestureEl = this.shadowRoot.getElementById("gesture-layer");
        this._replyForm = this.shadowRoot.getElementById("reply-form");
        this._replyInput = this.shadowRoot.getElementById("reply-input");

        this._bindEvents();
      }

      _bindEvents() {
        var self = this;

        this._closeBtn.addEventListener("click", function () {
          self.close();
        });

        this.shadowRoot.querySelector(".scrim").addEventListener("click", function (evt) {
          if (evt.target === evt.currentTarget) {
            self.close();
          }
        });

        this._muteBtn.addEventListener("click", function () {
          self._muted = !self._muted;
          self._updateMuteButton();
          var vid = self._stageEl.querySelector("video");
          if (vid) vid.muted = self._muted;
        });

        this._replyInput.addEventListener("focus", function () {
          self._setPaused(true);
        });
        this._replyInput.addEventListener("blur", function () {
          if (self.hasAttribute("open")) self._setPaused(false);
        });

        this._replyForm.addEventListener("submit", function (evt) {
          evt.preventDefault();
          var text = self._replyInput.value.trim();
          var current = self._currentItem();
          if (!current) return;
          var author = self._currentRing();
          var detail = {
            snapId: current.id || "",
            authorDid: (author && author.author_did) || current.author_did || "",
            authorPubkey: (author && author.nostr_pubkey_hex) || current.nostr_pubkey_hex || "",
            blossomUrl: current.blossom_url || "",
            caption: current.caption || "",
            replyText: text,
          };
          var replyEvent = new CustomEvent("iyou:story:reply", {
            bubbles: true,
            composed: true,
            cancelable: true,
            detail: detail,
          });
          self.dispatchEvent(replyEvent);
          self._replyInput.value = "";
          if (!replyEvent.defaultPrevented) {
            window.location.href = buildReplyFallbackUrl(self.chatUrl, detail);
          }
        });

        // Gestures: tap left 30% / right 70%, press-and-hold pause, swipe down >80px close
        this._gestureEl.addEventListener("pointerdown", function (evt) {
          self._pointerDownTime = Date.now();
          self._pointerDownX = evt.clientX;
          self._pointerDownY = evt.clientY;
          self._wasHeld = false;
          clearTimeout(self._holdTimer);
          self._holdTimer = setTimeout(function () {
            self._wasHeld = true;
            self._setPaused(true);
          }, 220);
        });

        this._gestureEl.addEventListener("pointerup", function (evt) {
          clearTimeout(self._holdTimer);
          var dy = evt.clientY - self._pointerDownY;
          if (dy > 80) {
            self.close();
            return;
          }
          if (self._wasHeld) {
            self._setPaused(false);
            return;
          }
          var rect = self._gestureEl.getBoundingClientRect();
          var relX = (evt.clientX - rect.left) / (rect.width || 1);
          if (relX < 0.3) {
            self.prev();
          } else {
            self.next();
          }
        });

        this._gestureEl.addEventListener("pointercancel", function () {
          clearTimeout(self._holdTimer);
          if (self._wasHeld) self._setPaused(false);
        });
      }

      _updateMuteButton() {
        this._muteBtn.textContent = this._muted ? "🔇" : "🔊";
      }

      _handleKeyDown(evt) {
        if (!this.hasAttribute("open")) return;
        var activeEl = this.shadowRoot.activeElement;
        if (activeEl === this._replyInput) {
          if (evt.key === "Escape") {
            this._replyInput.blur();
            this.close();
          }
          return;
        }
        if (evt.key === "Escape") {
          evt.preventDefault();
          this.close();
        } else if (evt.key === "ArrowRight") {
          evt.preventDefault();
          this.next();
        } else if (evt.key === "ArrowLeft") {
          evt.preventDefault();
          this.prev();
        } else if (evt.key === " " || evt.code === "Space") {
          evt.preventDefault();
          this._setPaused(!this._paused);
        }
      }

      open(rings, startAuthorIndex, options) {
        var validRings = Array.isArray(rings)
          ? rings.filter(function (r) {
              return getRingItems(r).length > 0;
            })
          : [];
        if (validRings.length === 0) return;

        var opts = options || {};
        if (opts.apiBase !== undefined) this.setAttribute("data-api-base", opts.apiBase);
        if (opts.chatUrl !== undefined) this.setAttribute("data-chat-url", opts.chatUrl);

        this._mode = "stories";
        this._directSnap = null;
        this._rings = validRings;
        this._authorIdx = Math.max(0, Math.min(validRings.length - 1, Number(startAuthorIndex || 0)));
        this._itemIdx = 0;
        this._paused = false;
        this._policyBarEl.classList.add("hidden");
        this._replyForm.classList.remove("hidden");

        this.setAttribute("open", "");
        document.addEventListener("keydown", this._onKeyDown);
        this._renderCurrentSegment();
      }

      async openAuthor(authorDid, options) {
        var opts = options || {};
        if (opts.apiBase !== undefined) this.setAttribute("data-api-base", opts.apiBase);
        if (opts.chatUrl !== undefined) this.setAttribute("data-chat-url", opts.chatUrl);

        var url = this.apiBase + "/api/v1/rings/?authors=" + encodeURIComponent(authorDid || "");
        var response = await fetch(url, { credentials: "include" });
        if (!response.ok) {
          throw new Error("Failed to load story ring (HTTP " + response.status + ")");
        }
        var data = await response.json();
        if (data && Array.isArray(data.rings) && data.rings.length > 0) {
          this.open(data.rings, 0, opts);
        }
      }

      _revokeObjectUrls() {
        while (this._activeObjectUrls.length > 0) {
          var objUrl = this._activeObjectUrls.pop();
          try {
            URL.revokeObjectURL(objUrl);
          } catch (_e) {}
        }
      }

      _setScreenshotGuard(enabled) {
        var frame = this.shadowRoot.querySelector(".frame");
        if (enabled && !this._guardActive) {
          this._guardActive = true;
          if (frame) {
            frame.classList.add("guard-media");
            frame.addEventListener("contextmenu", this._onBlockContext);
            frame.addEventListener("dragstart", this._onBlockContext);
          }
          document.addEventListener("visibilitychange", this._onVisibilityChange);
          window.addEventListener("blur", this._onWindowBlur);
          window.addEventListener("focus", this._onWindowFocus);
        } else if (!enabled && this._guardActive) {
          this._guardActive = false;
          if (frame) {
            frame.classList.remove("guard-media");
            frame.removeEventListener("contextmenu", this._onBlockContext);
            frame.removeEventListener("dragstart", this._onBlockContext);
          }
          if (this._stageEl) this._stageEl.classList.remove("shield-blurred");
          document.removeEventListener("visibilitychange", this._onVisibilityChange);
          window.removeEventListener("blur", this._onWindowBlur);
          window.removeEventListener("focus", this._onWindowFocus);
        }
      }

      _handleVisibilityGuard() {
        if (!this._guardActive || !this.hasAttribute("open")) return;
        if (document.visibilityState === "hidden") {
          this._stageEl.classList.add("shield-blurred");
          this._setPaused(true);
        } else {
          this._handleFocusGuard();
        }
      }

      _handleBlurGuard() {
        if (!this._guardActive || !this.hasAttribute("open")) return;
        this._stageEl.classList.add("shield-blurred");
        this._setPaused(true);
      }

      _handleFocusGuard() {
        if (!this._guardActive || !this.hasAttribute("open")) return;
        if (
          this._directSnap &&
          !this._directSnap.allow_replay &&
          this._viewOnceTracker.isConsumed(this._directSnap.id)
        ) {
          return;
        }
        this._stageEl.classList.remove("shield-blurred");
        this._setPaused(false);
      }

      async openDirectSnap(snapPayload, options) {
        var opts = options || {};
        if (opts.chatUrl !== undefined) this.setAttribute("data-chat-url", opts.chatUrl);

        this._revokeObjectUrls();
        var snap = normalizeDirectSnap(snapPayload);
        this._mode = "direct";
        this._directSnap = snap;
        this._rings = [
          {
            author_did: snap.author_did,
            author_pubkey: snap.nostr_pubkey_hex,
            nostr_pubkey_hex: snap.nostr_pubkey_hex,
            status_pill: null,
            items: [snap],
          },
        ];
        this._authorIdx = 0;
        this._itemIdx = 0;
        this._paused = false;

        this.setAttribute("open", "");
        document.addEventListener("keydown", this._onKeyDown);
        this._setScreenshotGuard(snap.no_screenshot_hint);

        var meta = resolveDirectPolicyMeta(snap.direct_policy);
        var badgesHtml =
          '<span class="pill-badge ' + meta.badgeClass + '">' + meta.label + "</span>";
        if (snap.no_screenshot_hint) {
          badgesHtml +=
            '<span class="pill-badge advisory-pill">No screenshots / no replay requested</span>';
        }
        this._policyBarEl.innerHTML = badgesHtml;
        this._policyBarEl.classList.remove("hidden");
        this._replyForm.classList.remove("hidden");

        if (!snap.allow_replay && this._viewOnceTracker.isConsumed(snap.id)) {
          this._renderLockedDirectSnap(snap);
          return;
        }

        if (snap.dek && snap.iv && snap.blossom_url) {
          this._stageEl.innerHTML =
            '<div class="locked-view"><div>Decrypting ephemeral snap…</div></div>';
          try {
            var resp = await fetch(snap.blossom_url, { credentials: "omit" });
            if (!resp.ok) {
              throw new Error("Could not download encrypted snap (HTTP " + resp.status + ")");
            }
            var ciphertext = await resp.arrayBuffer();
            var plaintext = await decryptDirectSnapBuffer(ciphertext, snap.dek, snap.iv);
            var decryptedBlob = new Blob([plaintext], { type: snap.mime_type });
            var objectUrl = URL.createObjectURL(decryptedBlob);
            this._activeObjectUrls.push(objectUrl);
            snap.blossom_url = objectUrl;
          } catch (err) {
            this._stageEl.innerHTML =
              '<div class="locked-view"><div class="lock-badge">Decryption Failed</div><div>' +
              String((err && err.message) || "Invalid key or unavailable blob.") +
              "</div></div>";
            return;
          }
        }

        if (!this.hasAttribute("open")) {
          this._revokeObjectUrls();
          return;
        }
        this._renderCurrentSegment();
      }

      _renderLockedDirectSnap(snap) {
        this._stopPlayback();
        this._authorDidEl.textContent = truncateDid(snap.author_did);
        this._relTimeEl.textContent = "locked";
        this._statusPillEl.classList.add("hidden");
        this._progressRowEl.innerHTML =
          '<div class="progress-track"><div class="progress-fill" style="width:100%"></div></div>';
        this._stageEl.innerHTML =
          '<div class="locked-view">' +
            '<div class="lock-badge">Strict View-Once</div>' +
            "<div>This ephemeral snap has already been viewed and cannot be replayed.</div>" +
          "</div>";
        this._captionEl.classList.add("hidden");
      }

      _consumeDirectSnapIfNeeded(reason) {
        if (this._mode !== "direct" || !this._directSnap) return;
        var snap = this._directSnap;
        if (!snap.allow_replay && this._viewOnceTracker.markConsumed(snap.id)) {
          this.dispatchEvent(
            new CustomEvent("iyou:snap:consumed", {
              bubbles: true,
              composed: true,
              detail: {
                snapId: snap.id,
                blossomSha256: snap.blossom_sha256,
                directPolicy: snap.direct_policy,
                reason: reason || "completed",
              },
            })
          );
        }
      }

      close() {
        if (!this.hasAttribute("open")) return;
        this._consumeDirectSnapIfNeeded("closed");
        this._stopPlayback();
        this._setScreenshotGuard(false);
        this._revokeObjectUrls();
        this._stageEl.innerHTML = "";
        this.removeAttribute("open");
        document.removeEventListener("keydown", this._onKeyDown);
        this.dispatchEvent(
          new CustomEvent("iyou:story:close", {
            bubbles: true,
            composed: true,
          })
        );
      }

      _currentRing() {
        return this._rings[this._authorIdx] || null;
      }

      _currentItem() {
        var ring = this._currentRing();
        if (!ring) return null;
        var items = getRingItems(ring);
        return items[this._itemIdx] || null;
      }

      next() {
        var ring = this._currentRing();
        if (!ring) {
          this.close();
          return;
        }
        var items = getRingItems(ring);
        if (this._itemIdx + 1 < items.length) {
          this._itemIdx += 1;
          this._renderCurrentSegment();
          return;
        }
        if (this._authorIdx + 1 < this._rings.length) {
          this._authorIdx += 1;
          this._itemIdx = 0;
          this._renderCurrentSegment();
          return;
        }
        this._consumeDirectSnapIfNeeded("completed");
        this.close();
      }

      prev() {
        if (this._itemIdx > 0) {
          this._itemIdx -= 1;
          this._renderCurrentSegment();
          return;
        }
        if (this._authorIdx > 0) {
          this._authorIdx -= 1;
          var prevItems = getRingItems(this._currentRing());
          this._itemIdx = Math.max(0, prevItems.length - 1);
          this._renderCurrentSegment();
          return;
        }
        this._renderCurrentSegment();
      }

      _stopPlayback() {
        if (this._rafId !== null) {
          cancelAnimationFrame(this._rafId);
          this._rafId = null;
        }
        var vid = this._stageEl ? this._stageEl.querySelector("video") : null;
        if (vid) {
          try {
            vid.pause();
          } catch (_e) {}
        }
      }

      _setPaused(paused) {
        if (this._paused === paused) return;
        this._paused = paused;
        this._pausedChipEl.classList.toggle("visible", paused);
        var vid = this._stageEl.querySelector("video");
        if (vid) {
          if (paused) {
            vid.pause();
          } else {
            vid.play().catch(function () {});
          }
          return;
        }
        if (paused) {
          if (this._rafId !== null) {
            cancelAnimationFrame(this._rafId);
            this._rafId = null;
          }
        } else {
          this._segmentStartMs = performance.now() - this._elapsedMs;
          this._startImageTimer();
        }
      }

      _sendViewReceipt(item) {
        if (this._mode !== "stories" || !item || !item.id) return;
        if (this._sentReceipts.has(item.id)) return;
        this._sentReceipts.add(item.id);
        var url = this.apiBase + "/api/v1/snaps/" + encodeURIComponent(item.id) + "/view/";
        fetch(url, {
          method: "POST",
          credentials: "include",
        }).catch(function () {
          /* non-blocking receipt */
        });
      }

      _renderProgressBars(total, currentIndex) {
        var html = "";
        for (var i = 0; i < total; i += 1) {
          var width = i < currentIndex ? "100%" : "0%";
          html +=
            '<div class="progress-track"><div class="progress-fill" data-seg="' +
            i +
            '" style="width:' +
            width +
            '"></div></div>';
        }
        this._progressRowEl.innerHTML = html;
      }

      _setActiveProgress(pct) {
        var fill = this._progressRowEl.querySelector('[data-seg="' + this._itemIdx + '"]');
        if (fill) {
          fill.style.width = Math.max(0, Math.min(100, pct)) + "%";
        }
      }

      _startImageTimer() {
        var self = this;
        var tick = function (now) {
          if (self._paused || !self.hasAttribute("open")) return;
          self._elapsedMs = now - self._segmentStartMs;
          var pct = (self._elapsedMs / self._durationMs) * 100;
          self._setActiveProgress(pct);
          if (self._elapsedMs >= self._durationMs) {
            self.next();
            return;
          }
          self._rafId = requestAnimationFrame(tick);
        };
        this._rafId = requestAnimationFrame(tick);
      }

      _renderCurrentSegment() {
        var self = this;
        this._stopPlayback();
        this._paused = false;
        this._pausedChipEl.classList.remove("visible");

        var ring = this._currentRing();
        var item = this._currentItem();
        if (!ring || !item) {
          this.close();
          return;
        }

        var items = getRingItems(ring);
        this._renderProgressBars(items.length, this._itemIdx);

        var did = ring.author_did || item.author_did || "";
        this._authorDidEl.textContent = truncateDid(did);
        this._avatarEl.textContent = (did.replace(/^did:(key|web):/, "").slice(0, 2) || "S").toUpperCase();
        this._relTimeEl.textContent = formatRelativeTime(item.created_at);

        var pill = ring.status_pill;
        if (pill && pill.content) {
          var prefix = (pill.status_type || pill.d_tag) === "music" ? "🎵 " : "💬 ";
          this._statusPillEl.textContent = prefix + pill.content;
          this._statusPillEl.classList.remove("hidden");
        } else {
          this._statusPillEl.classList.add("hidden");
        }

        if (item.caption) {
          this._captionEl.textContent = item.caption;
          this._captionEl.classList.remove("hidden");
        } else {
          this._captionEl.classList.add("hidden");
        }

        this._sendViewReceipt(item);

        var isVideo = String(item.mime_type || "").indexOf("video/") === 0;
        this._stageEl.innerHTML = "";

        if (isVideo) {
          var video = document.createElement("video");
          video.src = item.blossom_url;
          video.playsInline = true;
          video.autoplay = true;
          video.muted = this._muted;
          if (this._guardActive) {
            video.classList.add("guard-media");
            video.setAttribute("controlsList", "nodownload");
            video.addEventListener("contextmenu", this._onBlockContext);
            video.addEventListener("dragstart", this._onBlockContext);
          }
          video.addEventListener("timeupdate", function () {
            if (video.duration && video.duration > 0) {
              self._setActiveProgress((video.currentTime / video.duration) * 100);
            }
          });
          video.addEventListener("ended", function () {
            self.next();
          });
          this._stageEl.appendChild(video);
          video.play().catch(function () {});
        } else {
          var img = document.createElement("img");
          img.src = item.blossom_url;
          img.alt = item.caption || "Story segment";
          if (this._guardActive) {
            img.classList.add("guard-media");
            img.draggable = false;
            img.addEventListener("contextmenu", this._onBlockContext);
            img.addEventListener("dragstart", this._onBlockContext);
          }
          this._stageEl.appendChild(img);

          this._durationMs = Math.max(2000, (Number(item.duration_seconds) || 5) * 1000);
          this._elapsedMs = 0;
          this._segmentStartMs = performance.now();
          this._startImageTimer();
        }
      }
    }

    if (!customElements.get("iyou-story-viewer")) {
      customElements.define("iyou-story-viewer", IyouStoryViewer);
    }
  }

  return {
    truncateDid: truncateDid,
    formatRelativeTime: formatRelativeTime,
    base64UrlDecodeBytes: base64UrlDecodeBytes,
    decryptDirectSnapBuffer: decryptDirectSnapBuffer,
    resolveDirectPolicyMeta: resolveDirectPolicyMeta,
    normalizeDirectSnap: normalizeDirectSnap,
    createViewOnceTracker: createViewOnceTracker,
    getRingItems: getRingItems,
    buildReplyFallbackUrl: buildReplyFallbackUrl,
  };
});
