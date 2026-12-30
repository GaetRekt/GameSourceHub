/* GameSourceHub 0.1.204 — navigation comfort helpers (additive). */
(function () {
  "use strict";

  function qs(sel, root) {
    return (root || document).querySelector(sel);
  }

  function qsa(sel, root) {
    return Array.from((root || document).querySelectorAll(sel));
  }

  function enhanceNavActiveScroll() {
    const nav = qs("#primary-navigation");
    if (!nav) return;
    const active = qs("button.active", nav);
    if (active && typeof active.scrollIntoView === "function") {
      try {
        active.scrollIntoView({ block: "nearest", inline: "nearest", behavior: "smooth" });
      } catch (_) {
        active.scrollIntoView(false);
      }
    }
  }

  function wireNavClickComfort() {
    const nav = qs("#primary-navigation");
    if (!nav || nav.dataset.gsh204Nav === "1") return;
    nav.dataset.gsh204Nav = "1";
    nav.addEventListener(
      "click",
      function (ev) {
        const btn = ev.target && ev.target.closest ? ev.target.closest("button") : null;
        if (!btn || !nav.contains(btn)) return;
        // After tab switch, bring main content to a comfortable start.
        requestAnimationFrame(function () {
          const main = qs("#app-main");
          if (main) {
            const top = main.getBoundingClientRect().top + window.scrollY - 8;
            if (window.scrollY > top + 40) {
              window.scrollTo({ top: Math.max(0, top), behavior: "smooth" });
            }
          }
          enhanceNavActiveScroll();
        });
      },
      true
    );
  }

  function softFocusFirstHeading() {
    // Avoid aggressive focus moves; only when hash navigation lands on a tab. 0.1.445: moving
    // focus is not motion, so a reader who asked for calm hears the new page too
    // (preventScroll keeps the page still).
    if (!location.hash) return;
    const id = location.hash.replace(/^#/, "");
    if (!id) return;
    const section = document.getElementById(id);
    if (!section) return;
    const heading = qs("h2, h1", section);
    if (heading && !heading.hasAttribute("tabindex")) {
      heading.setAttribute("tabindex", "-1");
      try {
        heading.focus({ preventScroll: true });
      } catch (_) {}
    }
  }

  function markInteractiveCards() {
    // Improve perceived affordance on source cards without changing structure.
    qsa("#sources .grid .card[data-plugin]").forEach(function (card) {
      if (!card.dataset.gsh204Card) {
        card.dataset.gsh204Card = "1";
      }
    });
  }

  function boot() {
    wireNavClickComfort();
    enhanceNavActiveScroll();
    softFocusFirstHeading();
    markInteractiveCards();
    // Re-run card marking after async source loads.
    const grid = qs("#plugin-grid-game");
    if (grid && typeof MutationObserver !== "undefined") {
      const obs = new MutationObserver(function () {
        markInteractiveCards();
      });
      obs.observe(grid, { childList: true, subtree: true });
    }
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", boot);
  } else {
    boot();
  }
  window.addEventListener("hashchange", function () {
    softFocusFirstHeading();
    enhanceNavActiveScroll();
  });
})();
