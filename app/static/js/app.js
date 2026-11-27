(() => {
  const THEME_KEY = "youit_cf_theme";

  function applyTheme(theme) {
    document.documentElement.setAttribute("data-theme", theme);
    try {
      localStorage.setItem(THEME_KEY, theme);
    } catch (_) {}
    document.querySelectorAll("[data-theme-toggle]").forEach((btn) => {
      btn.textContent = theme === "dark" ? "☀ Светлая тема" : "🌙 Тёмная тема";
    });
  }

  document.addEventListener("DOMContentLoaded", () => {
    const current = document.documentElement.getAttribute("data-theme") || "light";
    applyTheme(current);

    document.querySelectorAll("[data-theme-toggle]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const now = document.documentElement.getAttribute("data-theme") || "light";
        applyTheme(now === "dark" ? "light" : "dark");
      });
    });

    // Кнопки копирования примеров (Входные/Выходные данные)
    document.querySelectorAll("[data-copy-target]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const targetId = btn.getAttribute("data-copy-target");
        const pre = targetId ? document.getElementById(targetId) : null;
        if (!pre) return;
        const text = pre.textContent || "";
        try {
          await navigator.clipboard.writeText(text);
          const orig = btn.textContent;
          btn.textContent = "Скопировано";
          setTimeout(() => {
            btn.textContent = orig;
          }, 1300);
        } catch (_) {
          const sel = window.getSelection();
          const range = document.createRange();
          range.selectNodeContents(pre);
          sel.removeAllRanges();
          sel.addRange(range);
        }
      });
    });

    // Показать/скрыть пароль на форме входа
    document.querySelectorAll("[data-toggle-password]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const inputId = btn.getAttribute("data-toggle-password");
        const input = inputId ? document.getElementById(inputId) : null;
        if (!input) return;
        const isPwd = input.type === "password";
        input.type = isPwd ? "text" : "password";
        btn.textContent = isPwd ? "🙈" : "👁";
      });
    });

    // Рендер формул локальным KaTeX
    if (typeof window.renderMathInElement === "function") {
      document.querySelectorAll(".math-render-root").forEach((el) => {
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

    // Ненавязчивое автообновление статуса только если есть посылка в очереди (pending)
    const pollNode = document.querySelector("[data-pending-status-url]");
    if (pollNode) {
      const statusUrl = pollNode.getAttribute("data-pending-status-url");
      let tries = 0;
      const poll = async () => {
        if (tries >= 30) return;
        tries += 1;
        try {
          const res = await fetch(statusUrl, { credentials: "same-origin" });
          if (res.ok) {
            const data = await res.json();
            if (!data.pending) {
              window.location.reload();
              return;
            }
          }
        } catch (_) {}
        setTimeout(poll, 2500);
      };
      setTimeout(poll, 2000);
    }
  });
})();
