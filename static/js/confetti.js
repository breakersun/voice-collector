let particles = [];
let rafId = null;
let secondWaveTimer = null;

function spawnWave(originX, originY, count, spreadAngle, baseAngle, speedMin, speedMax) {
  const palette = ["#002FA7", "#1D4ED8", "#3B82F6", "#60A5FA", "#F59E0B", "#93C5FD", "#0284C7"];
  const shapes = ["ribbon", "ribbon", "circle", "diamond"];
  for (let i = 0; i < count; i++) {
    const angle = baseAngle + (Math.random() - 0.5) * spreadAngle;
    const speed = speedMin + Math.random() * (speedMax - speedMin);
    particles.push({
      x: originX,
      y: originY,
      vx: Math.cos(angle) * speed,
      vy: Math.sin(angle) * speed,
      w: 6 + Math.random() * 6,
      h: 4 + Math.random() * 5,
      color: palette[Math.floor(Math.random() * palette.length)],
      shape: shapes[Math.floor(Math.random() * shapes.length)],
      rot: Math.random() * Math.PI * 2,
      rotSpeed: (Math.random() - 0.5) * 0.22,
      tilt: Math.random() * Math.PI * 2,
      tiltSpeed: 0.08 + Math.random() * 0.14,
      swayPhase: Math.random() * Math.PI * 2,
      gravity: 0.22 + Math.random() * 0.1,
      drag: 0.982,
      alpha: 1,
      decay: 0.0045 + Math.random() * 0.004,
    });
  }
}

export function launchConfetti(canvasEl) {
  if (!canvasEl) return;
  stopConfetti(canvasEl);

  const dpr = window.devicePixelRatio || 1;
  const w = window.innerWidth;
  const h = window.innerHeight;
  canvasEl.width = Math.round(w * dpr);
  canvasEl.height = Math.round(h * dpr);
  canvasEl.classList.remove("hidden");

  const ctx = canvasEl.getContext("2d");
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);

  spawnWave(w * 0.16, h * 0.72, 42, 0.9, -Math.PI * 0.36, 9, 18);
  spawnWave(w * 0.84, h * 0.72, 42, 0.9, -Math.PI * 0.64, 9, 18);
  spawnWave(w * 0.5, h * 0.26, 28, Math.PI * 1.4, -Math.PI * 0.5, 4, 11);

  secondWaveTimer = setTimeout(() => {
    spawnWave(w * 0.26, h * 0.55, 24, 1.0, -Math.PI * 0.42, 8, 15);
    spawnWave(w * 0.74, h * 0.55, 24, 1.0, -Math.PI * 0.58, 8, 15);
  }, 340);

  const step = () => {
    ctx.clearRect(0, 0, w, h);
    for (let i = particles.length - 1; i >= 0; i--) {
      const p = particles[i];
      p.vx *= p.drag;
      p.vy = p.vy * p.drag + p.gravity;
      p.swayPhase += 0.07;
      p.x += p.vx + Math.sin(p.swayPhase) * 0.45;
      p.y += p.vy;
      p.rot += p.rotSpeed;
      p.tilt += p.tiltSpeed;
      if (p.y > h * 0.62) p.alpha -= p.decay * 1.8;
      else p.alpha -= p.decay * 0.35;

      if (p.alpha <= 0.02 || p.y > h + 40) {
        particles.splice(i, 1);
        continue;
      }

      ctx.save();
      ctx.globalAlpha = Math.max(0, Math.min(1, p.alpha));
      ctx.translate(p.x, p.y);
      ctx.rotate(p.rot);
      ctx.scale(1, Math.max(0.22, Math.abs(Math.cos(p.tilt))));
      ctx.fillStyle = p.color;

      if (p.shape === "circle") {
        ctx.beginPath();
        ctx.arc(0, 0, p.w * 0.42, 0, Math.PI * 2);
        ctx.fill();
      } else if (p.shape === "diamond") {
        ctx.beginPath();
        ctx.moveTo(0, -p.w * 0.55);
        ctx.lineTo(p.w * 0.45, 0);
        ctx.lineTo(0, p.w * 0.55);
        ctx.lineTo(-p.w * 0.45, 0);
        ctx.closePath();
        ctx.fill();
      } else {
        ctx.fillRect(-p.w / 2, -p.h / 2, p.w, p.h);
      }
      ctx.restore();
    }

    if (particles.length > 0) {
      rafId = requestAnimationFrame(step);
    } else {
      rafId = null;
      canvasEl.classList.add("hidden");
    }
  };

  rafId = requestAnimationFrame(step);
}

export function stopConfetti(canvasEl) {
  if (secondWaveTimer) {
    clearTimeout(secondWaveTimer);
    secondWaveTimer = null;
  }
  if (rafId) {
    cancelAnimationFrame(rafId);
    rafId = null;
  }
  particles = [];
  if (canvasEl) {
    canvasEl.classList.add("hidden");
  }
}
