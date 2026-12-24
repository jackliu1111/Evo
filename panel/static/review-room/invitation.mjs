/**
 * 解析队友发来的复盘房邀请信息（修复了粘贴带「房间口令：」后缀与 /review/ 路径导致 404 的问题）。
 * 支持格式：
 * - https://host/?room=XXXXXXXXXXXXXXXX\n房间口令：YYYYYYYY
 * - https://host/review/?room=XXXXXXXXXXXXXXXX房间口令：YYYYYYYY
 * - https://host/review/?room=XXXXXXXXXXXXXXXX
 * - 裸房间号（16 位）+ 可选「房间口令：YYYYYYYY」
 */
export function parseInvitation(text) {
  const raw = String(text || "").trim();
  if (!raw) return null;

  const passMatch = raw.match(/房间口令[：:]\s*([a-zA-Z0-9]{8})(?!\w)/);
  const pass = passMatch ? passMatch[1] : "";

  const urlMatch = raw.match(/https?:\/\/[^\s]+/i);
  if (urlMatch) {
    // 兼容聊天软件把换行合并成一行：截断 URL 中紧跟的「房间口令：...」
    const cleanedUrlText = urlMatch[0].replace(/房间口令[：:].*$/u, "");
    let url;
    try {
      url = new URL(cleanedUrlText);
    } catch {
      return null;
    }
    if (url.username || url.password) return null;
    if (url.protocol === "http:" && !["127.0.0.1", "localhost", "[::1]"].includes(url.hostname)) {
      return null;
    }
    const rawRoom = (url.searchParams.get("room") || "").replace(/房间口令[：:].*$/u, "").trim();
    if (!/^[\w-]{16}$/.test(rawRoom)) return null;
    const normalizedPath = url.pathname === "/review" || url.pathname === "/review/" ? "/review/" : "/";
    return {
      serverUrl: url.origin,
      room: rawRoom,
      pass,
      link: url.origin + normalizedPath + "?room=" + rawRoom,
    };
  }

  const bareRoom = raw.match(/\b([\w-]{16})\b/);
  if (bareRoom) {
    return {
      serverUrl: "",
      room: bareRoom[1],
      pass,
      link: bareRoom[1],
    };
  }
  return null;
}

export function normalizeServerUrl(raw) {
  let text = String(raw || "").trim();
  if (!text) return "";
  if (!/^https?:\/\//i.test(text)) text = "https://" + text;
  let url;
  try {
    url = new URL(text);
  } catch {
    return "";
  }
  if (!["https:", "http:"].includes(url.protocol)) return "";
  if (url.protocol === "http:" && !["127.0.0.1", "localhost", "[::1]"].includes(url.hostname)) return "";
  return url.origin;
}
