"use strict";

const { SYSTEM_SESSION_KEYS } = require("./contact-classification");

const DEFAULT_BLOCKLIST = [];

function normalizeEntries(values) {
  const source = Array.isArray(values) ? values : [];
  return new Set(
    source
      .map((value) => String(value || "").trim().toLocaleLowerCase())
      .filter(Boolean),
  );
}

class InboundFilter {
  constructor({ allowlist = [], blocklist = DEFAULT_BLOCKLIST } = {}) {
    this.allowlist = normalizeEntries(allowlist);
    this.blocklist = normalizeEntries(blocklist);
    this.systemBlocklist = normalizeEntries(SYSTEM_SESSION_KEYS);
  }

  matches(entries, keys) {
    for (const entry of entries) {
      if (entry.endsWith("*") && entry.length > 1) {
        const prefix = entry.slice(0, -1);
        if (keys.some((key) => key.startsWith(prefix))) return true;
      } else if (keys.includes(entry)) {
        return true;
      }
    }
    return false;
  }

  eventKeys(event) {
    return [event?.sessionId, event?.chatName]
      .map((value) => String(value || "").trim().toLocaleLowerCase())
      .filter(Boolean);
  }

  allows(event) {
    const keys = this.eventKeys(event);
    if (event?.blockedSystemSession || this.matches(this.systemBlocklist, keys)) return false;
    if (this.matches(this.blocklist, keys)) return false;
    return this.allowlist.size === 0 || this.matches(this.allowlist, keys);
  }

  setAllowlist(values) {
    this.allowlist = normalizeEntries(values);
  }

  setBlocklist(values) {
    this.blocklist = normalizeEntries(values);
  }
}

module.exports = { DEFAULT_BLOCKLIST, InboundFilter, normalizeEntries };
