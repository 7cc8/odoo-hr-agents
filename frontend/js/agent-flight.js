// The cockpit owns dialog content. This module only controls its presentation.
function openAgentFlight(dialog, trigger) {
  if (dialog.open) return;

  const opener = trigger instanceof HTMLElement ? trigger : document.activeElement;
  const card = opener?.closest(".agent-directory-card");
  const movingParts = Array.from(dialog.querySelectorAll("[data-hueco]"), (part) => {
    const original = card?.querySelector("[data-pieza='" + part.dataset.hueco + "']");
    return [part, original?.getBoundingClientRect()];
  });
  const surface = dialog.querySelector(".agent-flight-surface");
  const closeButton = dialog.querySelector("[data-flight-close]");
  const listeners = new AbortController();
  const noMotion = () => matchMedia("(prefers-reduced-motion: reduce)").matches ||
    document.body.classList.contains("reduce-motion-forced");
  let running = [];
  let closing = false;

  function cancelAnimations() {
    for (const animation of running) animation.cancel();
    running = [];
  }

  function play(returning) {
    if (noMotion() || typeof dialog.animate !== "function") return [];
    const timing = returning
      ? { duration: 230, easing: "ease-in-out" }
      : { duration: 390, easing: "cubic-bezier(.22,.8,.25,1)" };
    const direction = { ...timing, direction: returning ? "reverse" : "normal" };
    const animations = [];
    if (surface) animations.push(surface.animate([{ opacity: 0 }, { opacity: 1 }], direction));
    for (const [part, initial] of movingParts) {
      const final = part.getBoundingClientRect();
      if (!initial?.width || !initial.height || !final.width || !final.height) continue;
      const offset = "translate(" + (initial.left - final.left) + "px, " +
        (initial.top - final.top) + "px) scale(" + initial.width / final.width + ", " +
        initial.height / final.height + ")";
      animations.push(part.animate([{ transform: offset, transformOrigin: "0 0" }, { transform: "none", transformOrigin: "0 0" }], direction));
    }
    return animations;
  }

  function dismiss(event) {
    event.preventDefault();
    if (closing) return;
    closing = true;
    cancelAnimations();
    running = play(true);
    if (!running.length) {
      dialog.close();
      return;
    }
    Promise.allSettled(running.map((animation) => animation.finished)).then(() => {
      if (!listeners.signal.aborted) dialog.close();
    });
  }

  dialog.addEventListener("close", () => {
    listeners.abort();
    cancelAnimations();
    opener?.setAttribute("aria-expanded", "false");
    if (opener?.isConnected) opener.focus({ preventScroll: true });
  }, { once: true });
  const options = { signal: listeners.signal };
  dialog.addEventListener("cancel", dismiss, options);
  closeButton?.addEventListener("click", dismiss, options);
  dialog.showModal();
  opener?.setAttribute("aria-expanded", "true");
  running = play(false);
}

