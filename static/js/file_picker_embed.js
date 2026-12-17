/**
 * file_picker_embed.js — Host-Satellite Drop-In Modal SDK for `iyou_file`.
 *
 * Allows sister satellites (`blog`, `hive`, `draw`, `safe`, `chat`, `wun`) to embed
 * `/embed/picker/` in a clean theme-synced modal overlay and receive zero-knowledge
 * attachment selections (`iyou:file:selected`, including sanitized `filename`) via
 * origin-validated `window.postMessage`.
 *
 * Usage:
 *   const picker = window.IyouFilePicker.open({
 *     baseUrl: "https://file.iyou.me",
 *     theme: "dark", // optional; auto-detected from <html class="dark">
 *     onSelect: (payload) => { ... },
 *     onClose: () => { ... },
 *   });
 */
(function (global) {
  "use strict";

  let activeCleanup = null;

  function detectHostTheme(explicitTheme) {
    if (explicitTheme === "dark" || explicitTheme === "light") {
      return explicitTheme;
    }
    if (
      typeof document !== "undefined" &&
      document.documentElement &&
      document.documentElement.classList.contains("dark")
    ) {
      return "dark";
    }
    return "light";
  }

  function normalizeBaseUrl(rawUrl, theme) {
    const fallback = "https://file.iyou.me";
    const parsed = new URL(rawUrl || fallback);
    const basePath = parsed.pathname.replace(/\/+$/, "");
    return {
      origin: parsed.origin,
      pickerUrl:
        parsed.origin +
        basePath +
        "/embed/picker/?theme=" +
        encodeURIComponent(theme),
    };
  }

  function open(options) {
    if (typeof activeCleanup === "function") {
      activeCleanup(false);
    }

    const opts = options || {};
    const initialTheme = detectHostTheme(opts.theme);
    const target = normalizeBaseUrl(opts.baseUrl, initialTheme);
    const onSelect = typeof opts.onSelect === "function" ? opts.onSelect : function () {};
    const onClose = typeof opts.onClose === "function" ? opts.onClose : function () {};

    const isDarkInit = initialTheme === "dark";

    const overlay = document.createElement("div");
    overlay.setAttribute("role", "dialog");
    overlay.setAttribute("aria-modal", "true");
    overlay.setAttribute("aria-label", "iyou_file Attachment Picker");
    overlay.className =
      "fixed inset-0 z-50 flex items-center justify-center bg-slate-950/75 p-4 backdrop-blur-sm";
    overlay.style.cssText =
      "position:fixed;inset:0;z-index:99999;display:flex;align-items:center;justify-content:center;" +
      "background:rgba(2,6,23,0.75);padding:1rem;backdrop-filter:blur(4px);";

    const modal = document.createElement("div");
    modal.className =
      "flex w-full max-w-2xl flex-col overflow-hidden rounded-2xl border border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900 shadow-2xl";
    modal.style.cssText =
      "display:flex;flex-direction:column;width:100%;max-width:740px;height:min(84vh,660px);" +
      "overflow:hidden;border-radius:16px;border:1px solid " +
      (isDarkInit ? "#1e293b" : "#cbd5e1") +
      ";background:" +
      (isDarkInit ? "#0f172a" : "#ffffff") +
      ";box-shadow:0 24px 48px rgba(0,0,0,0.45);";

    const header = document.createElement("div");
    header.className =
      "flex items-center justify-between border-b border-slate-200 dark:border-slate-700 bg-slate-50 dark:bg-slate-900 px-4 py-3 text-slate-900 dark:text-white";
    header.style.cssText =
      "display:flex;align-items:center;justify-content:space-between;padding:0.75rem 1rem;" +
      "border-bottom:1px solid " +
      (isDarkInit ? "#1e293b" : "#e2e8f0") +
      ";background:" +
      (isDarkInit ? "#0b0d12" : "#f8fafc") +
      ";color:" +
      (isDarkInit ? "#f8fafc" : "#0f172a") +
      ";font-family:system-ui,sans-serif;";

    const titleWrap = document.createElement("div");
    titleWrap.style.cssText =
      "display:flex;align-items:center;gap:0.55rem;font-weight:700;font-size:0.92rem;";
    titleWrap.innerHTML =
      '<svg aria-hidden="true" viewBox="0 0 32 32" width="24" height="24" fill="none" ' +
      'style="flex-shrink:0;">' +
      '<rect x="3" y="3" width="26" height="26" rx="5" stroke="#0891B2" stroke-width="2"></rect>' +
      '<rect x="9" y="3" width="14" height="8" rx="1.5" fill="#0891B2" opacity="0.25"></rect>' +
      '<circle cx="16" cy="17" r="4.5" stroke="#0891B2" stroke-width="2"></circle>' +
      '<path d="M16 20.5v5" stroke="#0891B2" stroke-width="2" stroke-linecap="round"></path>' +
      "</svg>" +
      '<span><span style="color:#0891B2;">iyou</span>_file · Select or Encrypt File</span>';

    const closeBtn = document.createElement("button");
    closeBtn.type = "button";
    closeBtn.textContent = "Close";
    closeBtn.className =
      "rounded-md border border-slate-300 dark:border-slate-600 px-2.5 py-1 text-xs font-semibold text-slate-700 dark:text-slate-200 hover:border-cyan-500";
    closeBtn.style.cssText =
      "border:1px solid " +
      (isDarkInit ? "#334155" : "#cbd5e1") +
      ";background:transparent;color:" +
      (isDarkInit ? "#cbd5e1" : "#334155") +
      ";border-radius:6px;padding:0.3rem 0.65rem;font-size:0.78rem;font-weight:600;cursor:pointer;";

    header.appendChild(titleWrap);
    header.appendChild(closeBtn);

    const iframe = document.createElement("iframe");
    iframe.src = target.pickerUrl;
    iframe.title = "iyou_file Zero-Knowledge Attachment Picker";
    iframe.className = "h-full w-full flex-1 border-0 bg-white dark:bg-slate-950";
    iframe.style.cssText =
      "width:100%;height:100%;flex:1;border:0;background:" +
      (isDarkInit ? "#090d16" : "#f8fafc") +
      ";";
    iframe.setAttribute("allow", "clipboard-write");

    const iframeWrap = document.createElement("div");
    iframeWrap.style.cssText = "position:relative;display:flex;flex:1;min-height:0;";

    const loadingState = document.createElement("div");
    loadingState.className =
      "absolute inset-0 z-10 flex flex-col items-center justify-center gap-3";
    loadingState.style.cssText =
      "position:absolute;inset:0;z-index:10;display:flex;flex-direction:column;" +
      "align-items:center;justify-content:center;gap:0.75rem;font-family:system-ui,sans-serif;" +
      "font-size:0.88rem;font-weight:600;color:" +
      (isDarkInit ? "#94a3b8" : "#475569") +
      ";background:" +
      (isDarkInit ? "#090d16" : "#f8fafc") +
      ";";
    loadingState.innerHTML =
      '<svg aria-hidden="true" viewBox="0 0 32 32" width="46" height="46" fill="none">' +
      '<rect x="3" y="3" width="26" height="26" rx="5" stroke="#0891B2" stroke-width="2"></rect>' +
      '<rect x="9" y="3" width="14" height="8" rx="1.5" fill="#0891B2" opacity="0.25"></rect>' +
      '<circle cx="16" cy="17" r="4.5" stroke="#0891B2" stroke-width="2"></circle>' +
      '<path d="M16 20.5v5" stroke="#0891B2" stroke-width="2" stroke-linecap="round"></path>' +
      "</svg>" +
      "<span>Opening iyou_file...</span>";

    const fallbackBar = document.createElement("div");
    fallbackBar.style.cssText =
      "display:none;align-items:center;justify-content:center;gap:0.45rem;padding:0.5rem 0.75rem;" +
      "font-family:system-ui,sans-serif;font-size:0.78rem;border-top:1px solid " +
      (isDarkInit ? "#1e293b" : "#e2e8f0") +
      ";background:" +
      (isDarkInit ? "#0b0d12" : "#f8fafc") +
      ";color:" +
      (isDarkInit ? "#94a3b8" : "#475569") +
      ";";
    fallbackBar.innerHTML =
      "<span>Taking longer than expected?</span>" +
      '<a href="' +
      target.pickerUrl +
      '" target="_blank" rel="noopener noreferrer" ' +
      'style="color:#0891b2;font-weight:700;text-decoration:underline;">' +
      "Open iyou_file in a new tab ↗</a>";

    iframeWrap.appendChild(iframe);
    iframeWrap.appendChild(loadingState);
    modal.appendChild(header);
    modal.appendChild(iframeWrap);
    modal.appendChild(fallbackBar);
    overlay.appendChild(modal);

    function syncTheme(nextTheme) {
      const resolved = nextTheme === "dark" ? "dark" : "light";
      const dark = resolved === "dark";
      modal.style.background = dark ? "#0f172a" : "#ffffff";
      modal.style.borderColor = dark ? "#1e293b" : "#cbd5e1";
      header.style.background = dark ? "#0b0d12" : "#f8fafc";
      header.style.color = dark ? "#f8fafc" : "#0f172a";
      header.style.borderBottomColor = dark ? "#1e293b" : "#e2e8f0";
      closeBtn.style.borderColor = dark ? "#334155" : "#cbd5e1";
      closeBtn.style.color = dark ? "#cbd5e1" : "#334155";
      iframe.style.background = dark ? "#090d16" : "#f8fafc";

      if (iframe.contentWindow) {
        try {
          iframe.contentWindow.postMessage(
            { type: "iyou:theme", theme: resolved },
            target.origin
          );
        } catch (_) {}
      }
    }

    let themeObserver = null;
    if (typeof MutationObserver !== "undefined" && document.documentElement && !opts.theme) {
      themeObserver = new MutationObserver(function () {
        syncTheme(detectHostTheme());
      });
      themeObserver.observe(document.documentElement, {
        attributes: true,
        attributeFilter: ["class"],
      });
    }

    const loadWatchdog = setTimeout(function () {
      fallbackBar.style.display = "flex";
      const label = loadingState.querySelector("span");
      if (label) label.textContent = "Still opening iyou_file…";
    }, 6000);

    iframe.addEventListener("load", function () {
      clearTimeout(loadWatchdog);
      loadingState.style.display = "none";
      fallbackBar.style.display = "none";
      syncTheme(detectHostTheme(opts.theme));
    });

    function cleanup(notifyClose) {
      clearTimeout(loadWatchdog);
      window.removeEventListener("message", handleMessage);
      window.removeEventListener("keydown", handleKeydown);
      if (themeObserver) {
        themeObserver.disconnect();
        themeObserver = null;
      }
      if (overlay.parentNode) {
        overlay.parentNode.removeChild(overlay);
      }
      if (activeCleanup === cleanup) {
        activeCleanup = null;
      }
      if (notifyClose) {
        onClose();
      }
    }

    function handleMessage(event) {
      if (event.origin !== target.origin) return;
      const data = event.data;
      if (!data || typeof data !== "object") return;

      if (data.type === "iyou:file:selected") {
        cleanup(false);
        onSelect(data);
      } else if (data.type === "iyou:file:closed") {
        cleanup(true);
      }
    }

    function handleKeydown(event) {
      if (event.key === "Escape") {
        cleanup(true);
      }
    }

    closeBtn.addEventListener("click", function () {
      cleanup(true);
    });
    overlay.addEventListener("click", function (event) {
      if (event.target === overlay) {
        cleanup(true);
      }
    });

    window.addEventListener("message", handleMessage);
    window.addEventListener("keydown", handleKeydown);
    document.body.appendChild(overlay);
    activeCleanup = cleanup;

    return {
      close: function () {
        cleanup(true);
      },
      setTheme: syncTheme,
    };
  }

  const sdk = {
    open: open,
    detectHostTheme: detectHostTheme,
  };
  global.IyouFilePicker = sdk;
})(typeof window !== "undefined" ? window : globalThis);
