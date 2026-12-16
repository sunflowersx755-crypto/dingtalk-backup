"use strict";
// Runs before the stylesheet so the first paint uses the saved palette.
const archiveTheme = (() => {
  const modes = ["system", "light", "dark"];
  const key = "ddb-reader-theme";
  const media = matchMedia("(prefers-color-scheme: dark)");
  let mode = "system";
  try {
    const saved = localStorage.getItem(key);
    if (modes.includes(saved)) mode = saved;
  } catch { /* Storage is optional for a local reader. */ }
  function apply() {
    document.documentElement.dataset.theme = mode === "system" ? (media.matches ? "dark" : "light") : mode;
  }
  apply();
  media.addEventListener("change", apply);
  return {
    get mode() { return mode; },
    cycle() {
      mode = modes[(modes.indexOf(mode) + 1) % modes.length];
      apply();
      try { localStorage.setItem(key, mode); } catch { /* Session-only theme. */ }
    }
  };
})();
