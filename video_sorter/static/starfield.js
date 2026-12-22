/* ═══════════════════════════════════════════════════════════════════════
   Shared starfield — drifting, twinkling parallax stars on #starfield.
   Loaded by both the app and the login page, so the two match.
   Honours prefers-reduced-motion by drawing a single static frame.
   ═══════════════════════════════════════════════════════════════════════ */

(() => {
  "use strict";

  const canvas = document.getElementById("starfield");
  if (!canvas) return;
  const ctx = canvas.getContext("2d");
  if (!ctx) return;

  const still = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  let stars = [], width = 0, height = 0;

  function seed() {
    const dpr = Math.min(window.devicePixelRatio || 1, 2);
    width = canvas.clientWidth;
    height = canvas.clientHeight;
    canvas.width = width * dpr;
    canvas.height = height * dpr;
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);

    const count = Math.min(340, Math.round((width * height) / 5200));
    stars = Array.from({ length: count }, () => ({
      x: Math.random() * width,
      y: Math.random() * height,
      radius: Math.random() * 1.15 + 0.25,
      // Far stars are dimmer and drift slower — cheap parallax.
      depth: Math.random(),
      phase: Math.random() * Math.PI * 2,
    }));
  }

  function draw(time) {
    ctx.clearRect(0, 0, width, height);
    for (const star of stars) {
      if (!still) {
        star.y += (0.012 + star.depth * 0.05);
        if (star.y > height + 2) { star.y = -2; star.x = Math.random() * width; }
      }
      const twinkle = still ? 0.7 : 0.55 + Math.sin(time / 900 + star.phase) * 0.35;
      const alpha = (0.25 + star.depth * 0.6) * twinkle;
      ctx.beginPath();
      ctx.arc(star.x, star.y, star.radius * (0.55 + star.depth * 0.7), 0, Math.PI * 2);
      ctx.fillStyle = star.depth > 0.86
        ? `rgba(196, 181, 253, ${alpha})`   // a few violet giants
        : `rgba(226, 232, 255, ${alpha})`;
      ctx.fill();
    }
    if (!still) requestAnimationFrame(draw);
  }

  seed();
  requestAnimationFrame(draw);

  let resizeTimer = null;
  window.addEventListener("resize", () => {
    clearTimeout(resizeTimer);
    resizeTimer = setTimeout(() => { seed(); if (still) draw(0); }, 180);
  });
})();
