(() => {
  const THEME_KEY = "youit_cf_theme";
  const polledSubmissions = new WeakSet();

  /** Переключает и сохраняет выбранную цветовую тему оформления. */
  function applyTheme(theme) {
    document.documentElement.setAttribute("data-theme", theme);
    try {
      localStorage.setItem(THEME_KEY, theme);
    } catch (_) {}
    document.querySelectorAll("[data-theme-toggle]").forEach((btn) => {
      btn.textContent = theme === "dark" ? "☀ Светлая тема" : "🌙 Тёмная тема";
    });
  }

  /** Выполняет рендеринг LaTeX-формул через библиотеку KaTeX в указанном корне. */
  function renderMath(root) {
    if (typeof window.renderMathInElement !== "function") return;
    (root || document).querySelectorAll(".math-render-root").forEach((el) => {
      window.renderMathInElement(el, {
        delimiters: [
          { left: "$$", right: "$$", display: true },
          { left: "\\[", right: "\\]", display: true },
          { left: "$", right: "$", display: false },
          { left: "\\(", right: "\\)", display: false }
        ],
        throwOnError: false
      });
    });
  }

  /** Обновляет строку посылки по данным из кеша прокси. */
  function showSubmissionStatus(node, status) {
    const verdict = node.querySelector("[data-submission-verdict]");
    verdict.textContent = status.verdict_label;
    verdict.className = status.verdict_class;

    const tests = node.querySelector("[data-submission-tests]");
    tests.textContent = "—";
    if (status.tests_passed != null) {
      tests.textContent = String(status.tests_passed);
      if (status.tests_total != null) {
        tests.textContent += "/" + status.tests_total;
      }
    }
    node.querySelector("[data-submission-time]").textContent = status.time || "—";
  }

  /** Подгружает сохранённый протокол на открытой странице посылки. */
  async function showSubmissionReport(node) {
    const report = node.querySelector("[data-submission-report]");
    if (!report) return;
    const res = await fetch(window.location.pathname + window.location.search, {
      cache: "no-store",
      redirect: "error"
    });
    if (!res.ok) throw new Error();
    const page = new DOMParser().parseFromString(await res.text(), "text/html");
    const updated = page.querySelector("[data-submission-report]");
    if (!updated) throw new Error();
    if (report.isConnected) report.replaceWith(updated);
  }

  /** Опрашивает кеш для каждой ожидающей посылки на странице. */
  function setupPendingPolling() {
    for (const node of document.querySelectorAll("[data-pending-status-url]")) {
      if (polledSubmissions.has(node)) continue;
      polledSubmissions.add(node);
      const statusUrl = node.dataset.pendingStatusUrl;

      const poll = async () => {
        if (!node.isConnected) return;
        try {
          const res = await fetch(statusUrl, { cache: "no-store", redirect: "manual" });
          if (res.type === "opaqueredirect" || res.status === 401 || res.status === 403) return;
          if (res.ok) {
            const data = await res.json();
            if (!node.isConnected) return;
            showSubmissionStatus(node, data);
            if (!data.pending) {
              await showSubmissionReport(node);
              return;
            }
          }
        } catch (_) {}
        if (node.isConnected) setTimeout(poll, 2500);
      };
      setTimeout(poll, 2000);
    }
  }

  /** Обновляет время кеша и элементы навигации при их фактическом изменении. */
  function updateCounters(doc) {
    const curSync = document.querySelector(".cf-cache-sync-time");
    const newSync = doc.querySelector(".cf-cache-sync-time");
    if (curSync && newSync && curSync.textContent !== newSync.textContent) {
      curSync.textContent = newSync.textContent;
    }

    const curNav = document.querySelector(".cf-menu-box");
    const newNav = doc.querySelector(".cf-menu-box");
    if (curNav && newNav && curNav.innerHTML !== newNav.innerHTML && !curNav.contains(document.activeElement)) {
      curNav.innerHTML = newNav.innerHTML;
    }
  }

  /** Запрашивает свежий HTML с YouIT и обновляет контент страницы без потери ввода пользователя. */
  async function performCacheAutoRefresh(contentArea, initialContentHTML) {
    if (!document.body.dataset.cacheAutoRefresh) return;

    let newDoc = null;
    try {
      const res = await fetch(window.location.pathname + window.location.search, {
        headers: { "X-YouIT-Refresh": "1" },
        credentials: "same-origin",
        cache: "no-store",
        redirect: "error"
      });
      const ct = res.headers.get("content-type") || "";
      if (!res.ok || !ct.includes("text/html")) throw new Error();
      const text = await res.text();
      newDoc = new DOMParser().parseFromString(text, "text/html");
      if (!newDoc.getElementById("cf-content-area")) throw new Error();
    } catch (_) {
      const banner = document.getElementById("cf-refresh-banner");
      if (banner) banner.style.display = "block";
      return;
    }

    const newContentArea = newDoc.getElementById("cf-content-area");
    const newHTML = newContentArea.innerHTML;

    if (newHTML === initialContentHTML) {
      updateCounters(newDoc);
      return;
    }

    const applyUpdate = () => {
      contentArea.innerHTML = newHTML;
      updateCounters(newDoc);
      renderMath(contentArea);
      setupPendingPolling();
    };

    const active = document.activeElement;
    const isEditing =
      contentArea._formDirty ||
      Boolean(active && contentArea.contains(active) && /^(INPUT|TEXTAREA|SELECT|BUTTON)$/i.test(active.tagName));

    if (isEditing) {
      const prompt = document.getElementById("cf-update-prompt");
      const btn = document.getElementById("cf-apply-update-btn");
      if (prompt && btn) {
        prompt.style.display = "flex";
        btn.onclick = () => {
          applyUpdate();
          prompt.style.display = "none";
        };
      }
    } else {
      applyUpdate();
    }
  }

  document.addEventListener("DOMContentLoaded", () => {
    const contentArea = document.getElementById("cf-content-area");
    const initialContentHTML = contentArea ? contentArea.innerHTML : "";

    // Отслеживание изменений форм через захватывающие события на стабильном контейнере
    if (contentArea) {
      contentArea._formDirty = false;
      ["input", "change", "submit"].forEach((evt) => {
        contentArea.addEventListener(evt, () => {
          contentArea._formDirty = true;
        }, true);
      });
    }

    const current = document.documentElement.getAttribute("data-theme") || "light";
    applyTheme(current);

    document.querySelectorAll("[data-theme-toggle]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const now = document.documentElement.getAttribute("data-theme") || "light";
        applyTheme(now === "dark" ? "light" : "dark");
      });
    });

    // Делегированные обработчики кликов: копирование примеров и переключение видимости пароля
    document.addEventListener("click", async (e) => {
      if (!(e.target instanceof Element)) return;

      const copyBtn = e.target.closest("[data-copy-target]");
      if (copyBtn) {
        const pre = document.getElementById(copyBtn.getAttribute("data-copy-target") || "");
        if (!pre) return;
        const text = pre.textContent || "";
        try {
          await navigator.clipboard.writeText(text);
          const orig = copyBtn.textContent;
          copyBtn.textContent = "Скопировано";
          setTimeout(() => { copyBtn.textContent = orig; }, 1300);
        } catch (_) {
          const sel = window.getSelection();
          const range = document.createRange();
          range.selectNodeContents(pre);
          sel.removeAllRanges();
          sel.addRange(range);
        }
        return;
      }

      const pwdBtn = e.target.closest("[data-toggle-password]");
      if (pwdBtn) {
        const input = document.getElementById(pwdBtn.getAttribute("data-toggle-password") || "");
        if (!input) return;
        const isPwd = input.type === "password";
        input.type = isPwd ? "text" : "password";
        pwdBtn.textContent = isPwd ? "🙈" : "👁";
      }
    });

    renderMath(document);
    setupPendingPolling();

    if (contentArea) {
      performCacheAutoRefresh(contentArea, initialContentHTML);
    }
  });
})();
