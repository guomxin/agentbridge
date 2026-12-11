(() => {
  const STORAGE_KEY = "agentbridge-workspace-color-scheme";
  const VALID = new Set(["light", "dark"]);
  const media = window.matchMedia ? window.matchMedia("(prefers-color-scheme: dark)") : null;
  const meta = document.querySelector('meta[name="color-scheme"]');

  function readStored() {
    try {
      const value = window.localStorage.getItem(STORAGE_KEY);
      return VALID.has(value) ? value : null;
    } catch {
      return null;
    }
  }

  function writeStored(value) {
    try {
      if (value) window.localStorage.setItem(STORAGE_KEY, value);
      else window.localStorage.removeItem(STORAGE_KEY);
    } catch {
      // Theme still applies for the current session even when storage is blocked.
    }
  }

  function systemScheme() {
    return media && media.matches ? "dark" : "light";
  }

  function resolvedScheme(stored = readStored()) {
    return stored || systemScheme();
  }

  function applyScheme(stored = readStored()) {
    const content = stored || "light dark";
    if (meta) meta.setAttribute("content", content);
    const root = document.documentElement;
    if (stored) root.setAttribute("data-theme", stored);
    else root.removeAttribute("data-theme");
    const active = resolvedScheme(stored);
    document.querySelectorAll("[data-theme-toggle]").forEach(button => {
      const nextLabel = active === "dark" ? "切换白天办公浅色模式" : "切换暗色科技模式";
      button.setAttribute("title", nextLabel);
      button.setAttribute("aria-label", nextLabel);
      button.setAttribute("aria-pressed", String(active === "dark"));
    });
  }

  function toggleScheme() {
    const root = document.documentElement;
    root.classList.add("theme-switching");
    const current = resolvedScheme();
    const target = current === "dark" ? "light" : "dark";
    const stored = target === systemScheme() ? null : target;
    writeStored(stored);
    applyScheme(stored);
    void root.offsetHeight;
    root.classList.remove("theme-switching");
  }

  applyScheme();

  window.addEventListener("DOMContentLoaded", () => {
    applyScheme();
    document.querySelectorAll("[data-theme-toggle]").forEach(button => {
      button.addEventListener("click", toggleScheme);
    });
  });

  window.addEventListener("storage", event => {
    if (event.key === STORAGE_KEY || event.key === null) applyScheme();
  });

  if (media) {
    const onChange = () => applyScheme();
    if (media.addEventListener) media.addEventListener("change", onChange);
    else if (media.addListener) media.addListener(onChange);
  }
})();
