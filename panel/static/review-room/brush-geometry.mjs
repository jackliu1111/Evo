export function videoContentRect(box, videoWidth, videoHeight) {
  if (box.width <= 0 || box.height <= 0 || videoWidth <= 0 || videoHeight <= 0) return null;
  const scale = Math.min(box.width / videoWidth, box.height / videoHeight);
  const width = videoWidth * scale;
  const height = videoHeight * scale;
  return {
    left: box.left + (box.width - width) / 2,
    top: box.top + (box.height - height) / 2,
    width,
    height,
  };
}

export function normalizePoint(rect, x, y, clamp = false) {
  if (!rect) return null;
  const nx = (x - rect.left) / rect.width;
  const ny = (y - rect.top) / rect.height;
  if (!clamp && (nx < 0 || nx > 1 || ny < 0 || ny > 1)) return null;
  return {x: Math.min(1, Math.max(0, nx)), y: Math.min(1, Math.max(0, ny))};
}

export function projectPoint(rect, point) {
  return {x: rect.left + point.x * rect.width, y: rect.top + point.y * rect.height};
}
