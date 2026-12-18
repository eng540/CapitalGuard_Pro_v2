export type TelegramAuditLink =
  | { kind: "public-profile"; uri: string }
  | { kind: "public-post"; uri: string }
  | { kind: "private" }
  | { kind: "invalid" };

const reserved = new Set([
  "addemoji", "addlist", "addstickers", "addtheme", "auth", "boost", "c",
  "confirmphone", "giftcode", "invoice", "iv", "joinchat", "login", "m",
  "nft", "proxy", "s", "setlanguage", "share", "socks", "stars", "web",
]);
const handleShape = /^[a-z][a-z0-9_]{3,31}$/i;
const postShape = /^[1-9][0-9]{0,19}$/;
const MAX_LINK_LENGTH = 250;

// This checks only syntax. It never resolves identities or visits a destination.
export function inspectTelegramAuditLink(raw: string): TelegramAuditLink {
  const text = raw.trim();
  if (text.length > MAX_LINK_LENGTH) return { kind: "invalid" };
  // Match the literal authority before interpreting path components. Do not
  // normalize credentials, ports, redirects, escaped paths or dot segments.
  const match = /^(?:https:\/\/)?t\.me\/([a-z0-9_+/-]+)\/?$/i.exec(text);
  if (!match) return { kind: "invalid" };
  const parts = match[1].replace(/\/$/, "").split("/");
  if (parts.some(part => !part)) return { kind: "invalid" };

  const first = parts[0].toLowerCase();
  if ((parts.length === 1 && /^\+[a-z0-9_-]{1,100}$/i.test(parts[0])) ||
      (first === "joinchat" && parts.length === 2 && /^[a-z0-9_-]{1,100}$/i.test(parts[1])) ||
      (first === "c" && parts.length === 3 && postShape.test(parts[1]) && postShape.test(parts[2]))) {
    return { kind: "private" };
  }

  const path = first === "s" ? parts.slice(1) : parts;
  const handle = path[0]?.toLowerCase();
  if (!handle || reserved.has(handle) || !handleShape.test(handle)) return { kind: "invalid" };
  const profileUri = `https://t.me/${handle}`;
  if (path.length === 1) return { kind: "public-profile", uri: profileUri };
  if (path.length === 2 && postShape.test(path[1])) return { kind: "public-post", uri: `${profileUri}/${path[1]}` };
  return { kind: "invalid" };
}

// Only a numeric post path names the stored IDs directly. Never resolve a handle or retain an invite token.
export function telegramPostIDs(raw: string) {
  const match = /^(?:https:\/\/)?t\.me\/c\/([1-9][0-9]{0,15})\/([1-9][0-9]{0,18})\/?$/i.exec(raw.trim());
  return match ? { channel_id: `-100${match[1]}`, message_id: match[2] } : null;
}
