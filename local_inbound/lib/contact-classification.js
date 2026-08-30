"use strict";

// 这些会话属于微信内置功能或公共服务，不是用户可配置的普通聊天对象。
const SYSTEM_SESSION_KEYS = [
  "gh_*",
  "brandsessionholder",
  "filehelper",
  "floatbottle",
  "fmessage",
  "medianote",
  "newsapp",
  "notification_messages",
  "qmessage",
  "qqmail",
  "weixin",
  "weixinreminder",
  "wxpay",
];

const SYSTEM_SESSION_KEY_SET = new Set(SYSTEM_SESSION_KEYS);
const FRIEND_EXCLUDE_KEYS = new Set([
  "floatbottle",
  "fmessage",
  "medianote",
  "qmessage",
  "qqmail",
]);

function text(value) {
  return String(value ?? "").trim();
}

function integer(value, fallback = 0) {
  if (typeof value === "bigint") return Number(value);
  const parsed = Number(value);
  return Number.isFinite(parsed) ? Math.trunc(parsed) : fallback;
}

function contactIdentifier(row) {
  return text(row?.username || row?.user_name || row?.identifier);
}

function isSystemIdentifier(value) {
  const normalized = text(value).toLocaleLowerCase();
  return (
    normalized.startsWith("gh_") ||
    normalized.includes("@kefu.openim") ||
    SYSTEM_SESSION_KEY_SET.has(normalized)
  );
}

function isSystemContact(row) {
  const identifier = contactIdentifier(row);
  return isSystemIdentifier(identifier) || integer(row?.verify_flag, 0) !== 0;
}

function classifySelectableContact(row) {
  const identifier = contactIdentifier(row);
  if (!identifier || integer(row?.delete_flag, 0) !== 0 || isSystemContact(row)) return "";

  if (identifier.toLocaleLowerCase().endsWith("@chatroom")) {
    return integer(row?.local_type, 0) === 2 && integer(row?.is_in_chat_room, 0) > 0
      ? "group"
      : "";
  }

  const normalized = identifier.toLocaleLowerCase();
  const localType = integer(row?.local_type, 0);
  const flag = integer(row?.flag, 0);
  if ((flag & 8) === 8 || FRIEND_EXCLUDE_KEYS.has(normalized)) return "";
  if (localType === 1) return "private";
  if (localType === 5 && normalized.includes("@openim")) return "private";
  if (normalized.startsWith("weixin") && normalized !== "weixin") return "private";
  return "";
}

module.exports = {
  SYSTEM_SESSION_KEYS,
  classifySelectableContact,
  contactIdentifier,
  isSystemContact,
  isSystemIdentifier,
};
