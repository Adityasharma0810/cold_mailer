// Perspective projection is done here so the desktop's software renderer can
// draw the same scene without requiring GPU acceleration or an external runtime.
const tau = Math.PI * 2;
const { sin, cos } = Math;
const random = (a, b) => a + (b - a) * Math.random();

// A trail follows a random walk along the surface of a sphere, or along a
// narrow equatorial band. Store positions once, then rotate them in 3D.
function trail(radius, band, steps, scale) {
  let a = random(0, tau);
  let h = band ? random(-0.055, 0.055) : Math.asin(random(-1, 1));
  const start = h,
    points = new Float32Array(steps * 3);
  let direction = random(0, tau);
  for (let i = 0; i < steps; i++) {
    if (Math.random() < 0.49) direction += random(-2.3, 2.3);
    const step = scale * random(0.4, 1.4);
    a += band
      ? 0.024 + step * cos(direction)
      : (step * cos(direction)) / Math.max(0.25, cos(h));
    h += step * sin(direction);
    if (band) h += (start - h) * 0.24;
    const r = radius * random(0.99, 1.01);
    points[i * 3] = r * cos(h) * cos(a);
    points[i * 3 + 1] = r * sin(h);
    points[i * 3 + 2] = r * cos(h) * sin(a);
  }
  return points;
}

function layer(radius, count, band, pitch, roll, speed, small) {
  const trails = Array.from(
    { length: small ? Math.ceil(count * 0.5) : count },
    () =>
      trail(
        radius * random(band ? 0.98 : 0.93, 1.02),
        band,
        Math.round(random(38, 88)),
        band ? 0.024 : radius < 0.5 ? 0.072 : 0.032,
      ),
  );
  return { trails, pitch, roll, speed, band, phase: random(0, tau) };
}

export function startOrb(canvas, small, isSpeaking) {
  const ctx = canvas.getContext("2d");
  const layers = [
    layer(0.29, 40, false, 0.1, 0.2, 1.1, small),
    layer(0.43, 23, false, 1.2, -0.9, -0.64, small),
    layer(0.8, 68, false, 0.3, 0.6, 0.32, small),
    layer(0.93, 16, true, 0.29, -0.72, 0.71, small),
    layer(1.02, 18, true, -0.16, 0.34, -0.86, small),
    layer(1.14, 13, true, 1.02, -0.63, 0.48, small),
  ];
  // Smoothly varying angular velocities prevent snapping at direction changes.
  let velocity = [0.24, 0.49, -0.18],
    target = velocity,
    next = 0;
  let pitch = 0.31,
    yaw = 0,
    roll = 0.04,
    t = 0,
    last = 0,
    id,
    energy = 0;
  const glow = document.createElement("canvas");
  const blur = glow.getContext("2d");
  let desiredSize = 0;
  const resize = new ResizeObserver(() => {
    desiredSize = Math.round(
      canvas.clientWidth * Math.min(2, devicePixelRatio),
    );
  });
  resize.observe(canvas);
  function render(now) {
    id = requestAnimationFrame(render);
    if (document.hidden || now - last < (small ? 45 : 31)) return;
    if (
      document.documentElement.dataset.motion === "off" &&
      last &&
      desiredSize === canvas.width
    )
      return;
    if (desiredSize && desiredSize !== canvas.width) {
      canvas.width = canvas.height = desiredSize;
      glow.width = glow.height = Math.max(10, Math.round(desiredSize / 9));
    }
    const dt = Math.min(0.08, (now - last) / 1000);
    last = now;
    t += dt;
    if (t >= next) {
      target = [random(-0.72, 0.72), random(-0.9, 0.9), random(-0.57, 0.57)];
      if (Math.hypot(...target) < 0.45)
        target[1] += target[1] < 0 ? -0.57 : 0.57;
      next = t + random(1.4, 3.9);
    }
    const follow = 1 - Math.exp(-dt * 1.6);
    for (let i = 0; i < 3; i++)
      velocity[i] += (target[i] - velocity[i]) * follow;
    energy += ((isSpeaking() ? 1 : 0) - energy) * (1 - Math.exp(-dt * 6));
    const speed = dt * (1 + energy * 0.48);
    pitch += velocity[0] * speed;
    yaw += velocity[1] * speed;
    roll += velocity[2] * speed;
    const size = canvas.width,
      mid = size / 2;
    const scale =
      size * (0.37 + 0.007 * sin(t * 1.9) + energy * 0.013 * sin(t * 11));
    ctx.clearRect(0, 0, size, size);
    ctx.globalCompositeOperation = "lighter";
    ctx.lineWidth = Math.max(0.62, size * (small ? 0.0045 : 0.00205));
    ctx.lineJoin = "round";
    ctx.strokeStyle = "#ffac58";
    ctx.fillStyle = "#ffdc97";
    const cy = cos(yaw),
      sy = sin(yaw),
      cx = cos(pitch),
      sx = sin(pitch);
    const cz = cos(roll),
      sz = sin(roll);
    for (const l of layers) {
      l.phase += speed * l.speed;
      const u = cos(l.phase),
        v = sin(l.phase);
      const angle = l.pitch + 0.21 * sin(t * 0.66 + l.roll * 4);
      const p = cos(angle),
        q = sin(angle);
      const r = cos(l.roll),
        s = sin(l.roll);
      for (const path of l.trails) {
        ctx.beginPath();
        let depth = 0,
          px = 0,
          py = 0;
        for (let i = 0; i < path.length; i += 3) {
          const x = path[i] * u - path[i + 2] * v,
            z = path[i] * v + path[i + 2] * u;
          const y = path[i + 1] * p - z * q,
            z1 = path[i + 1] * q + z * p;
          const x1 = x * r - y * s,
            y1 = x * s + y * r;
          const x2 = x1 * cy + z1 * sy,
            z2 = z1 * cy - x1 * sy;
          const y2 = y1 * cx - z2 * sx;
          depth = y1 * sx + z2 * cx;
          const k = (scale * 4.5) / (4.5 - depth);
          px = mid + k * (x2 * cz - y2 * sz);
          py = mid + k * (x2 * sz + y2 * cz);
          ctx.lineTo(px, py);
        }
        ctx.globalAlpha = Math.min(
          0.95,
          (l.band ? 0.45 : 0.37) * (1 + 0.58 * depth) * (1 + energy * 0.36),
        );
        ctx.stroke();
        const dot = size * (small ? 0.009 : 0.0055);
        ctx.fillRect(px - dot / 2, py - dot / 2, dot, dot);
      }
    }
    // Downsample and add the light back over the sharp filaments.
    blur.clearRect(0, 0, glow.width, glow.height);
    blur.imageSmoothingQuality = "high";
    blur.drawImage(canvas, 0, 0, glow.width, glow.height);
    ctx.globalAlpha = 0.62 + energy * 0.25;
    ctx.drawImage(glow, 0, 0, size, size);
    ctx.globalAlpha = 1;
  }
  id = requestAnimationFrame(render);
  return () => {
    cancelAnimationFrame(id);
    resize.disconnect();
  };
}
