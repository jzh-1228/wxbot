"use strict";

const crypto = require("crypto");
const { spawn } = require("child_process");
const fs = require("fs");
const path = require("path");
const Database = require("better-sqlite3-multiple-ciphers");
const silkWasm = require("silk-wasm");

const { isSystemContact } = require("./contact-classification");
const { extractSenderUsernameFromContent, parseMessage } = require("./weflow510-content");

function quoteIdentifier(value) {
  return `"${String(value).replaceAll('"', '""')}"`;
}

function integer(value, fallback = 0) {
  if (typeof value === "bigint") {
    const result = Number(value);
    return Number.isFinite(result) ? result : fallback;
  }
  const result = Number(value);
  return Number.isFinite(result) ? result : fallback;
}

function integerToken(value) {
  if (value === null || value === undefined) return "";
  if (typeof value === "bigint") return value > 0n ? value.toString() : "";
  const text = String(value).trim();
  if (!text || text === "0") return "";
  return /^-?\d+$/.test(text) ? text.replace(/^-/, "").replace(/^0+(?=\d)/, "") : text;
}

function normalizeWxid(value) {
  return String(value || "").trim().toLowerCase();
}

function sameWechatIdentity(left, right) {
  const a = normalizeWxid(left);
  const b = normalizeWxid(right);
  if (!a || !b) return false;
  return a === b || a.startsWith(`${b}_`) || b.startsWith(`${a}_`);
}

function isOutgoingMessage(row, senderWxid, myWxid) {
  const rawIsSend = row?.computed_is_send ?? row?.is_send;
  return integer(rawIsSend, 0) === 1 || sameWechatIdentity(senderWxid, myWxid);
}

function atomicWriteJson(filePath, value) {
  fs.mkdirSync(path.dirname(filePath), { recursive: true });
  const temporaryPath = `${filePath}.${process.pid}.tmp`;
  fs.writeFileSync(temporaryPath, `${JSON.stringify(value)}\n`, { encoding: "utf8", mode: 0o600 });
  // 先 fsync 临时文件再 rename，避免断电/崩溃时丢最新水位导致重放。
  try {
    const fd = fs.openSync(temporaryPath, "r+");
    try {
      fs.fsyncSync(fd);
    } finally {
      fs.closeSync(fd);
    }
  } catch {
    // fsync 失败不阻断保存；rename 仍是原子操作。
  }
  fs.renameSync(temporaryPath, filePath);
}

function detectImageExtension(buffer) {
  if (!Buffer.isBuffer(buffer) || buffer.length < 12) return "bin";
  if (buffer.subarray(0, 3).equals(Buffer.from([0xff, 0xd8, 0xff]))) return "jpg";
  if (buffer.subarray(0, 8).equals(Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]))) return "png";
  if (buffer.subarray(0, 6).toString("ascii").startsWith("GIF8")) return "gif";
  if (buffer.subarray(0, 4).toString("ascii") === "RIFF" && buffer.subarray(8, 12).toString("ascii") === "WEBP") return "webp";
  if (buffer.subarray(0, 2).toString("ascii") === "BM") return "bmp";
  return "bin";
}

function isWxgfImage(buffer) {
  return Buffer.isBuffer(buffer) && buffer.length >= 4 && buffer.subarray(0, 4).toString("ascii").toLowerCase() === "wxgf";
}

function runFfmpeg(ffmpegPath, inputPath, outputPath, timeoutMs = 15000) {
  return new Promise((resolve, reject) => {
    const child = spawn(
      ffmpegPath,
      [
        "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
        "-threads", "1", "-f", "hevc", "-i", inputPath,
        "-frames:v", "1", "-update", "1", outputPath,
      ],
      { windowsHide: true, stdio: ["ignore", "ignore", "pipe"] },
    );
    let stderr = "";
    let settled = false;
    const finish = (error) => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      if (error) reject(error);
      else resolve();
    };
    const timer = setTimeout(() => {
      child.kill();
      finish(new Error("WXGF image conversion timed out"));
    }, Math.max(1000, Number(timeoutMs) || 15000));
    child.stderr.on("data", (chunk) => {
      if (stderr.length < 4000) stderr += chunk.toString("utf8");
    });
    child.once("error", finish);
    child.once("close", (code) => {
      if (code === 0) finish();
      else finish(new Error(`WXGF image conversion failed (${code}): ${stderr.trim()}`));
    });
  });
}

function trustedWechatMediaUrl(value) {
  try {
    const url = new URL(String(value || ""));
    // 仅允许 https：明文 http 在本地网络可被篡改，配合最终 URL 校验
    // 堵住重定向到内网/任意域的路径。
    if (url.protocol !== "https:") return null;
    const host = url.hostname.toLowerCase();
    if (
      host === "qq.com" || host.endsWith(".qq.com") ||
      host === "qpic.cn" || host.endsWith(".qpic.cn") ||
      host === "weixin.qq.com" || host.endsWith(".weixin.qq.com") ||
      host === "wechat.com" || host.endsWith(".wechat.com")
    ) return url;
  } catch {
    return null;
  }
  return null;
}

// 微信 4.1.x 部分场景下每库使用独立密钥; data/db_keys.json 提供按
// db_storage 相对路径的密钥映射 (由离线破解工具生成), 无映射时回退统一密钥
let perDbKeys = null;
try {
  perDbKeys = JSON.parse(
    fs.readFileSync(path.join(__dirname, "..", "..", "data", "db_keys.json"), "utf8")
  );
} catch (_) {}

function openEncryptedDatabase(databasePath, key) {
  const db = new Database(databasePath, {
    readonly: true,
    fileMustExist: true,
    timeout: 1000,
  });
  db.pragma("cipher='sqlcipher'");
  db.pragma("legacy=4");
  // 注意: 必须用 PRAGMA x'' 原生语法传 raw key。db.key(Buffer) 会被
  // better-sqlite3-multiple-ciphers 当作 passphrase 走 PBKDF2 派生,
  // 对微信 raw-key 加密的库永远报 file is not a database。
  let keyToUse = key;
  if (perDbKeys) {
    const norm = String(databasePath).replace(/\\/g, "/");
    const marker = "/db_storage/";
    const at = norm.indexOf(marker);
    if (at >= 0) {
      const rel = norm.slice(at + marker.length);
      if (perDbKeys[rel]) keyToUse = Buffer.from(perDbKeys[rel], "hex");
    }
  }
  db.exec(`PRAGMA key = "x'${keyToUse.toString("hex")}'"`);
  db.pragma("query_only=ON");
  db.defaultSafeIntegers(true);
  return db;
}

function readVarint(buffer, offset, limit = buffer.length) {
  let value = 0;
  let shift = 0;
  let position = offset;
  while (position < limit && shift <= 53) {
    const byte = buffer[position];
    value += (byte & 0x7f) * 2 ** shift;
    position += 1;
    if ((byte & 0x80) === 0) return { value, next: position };
    shift += 7;
  }
  return null;
}

function decodeExtBuffer(value) {
  if (!value) return null;
  if (Buffer.isBuffer(value) || value instanceof Uint8Array) return Buffer.from(value);
  if (typeof value !== "string") return null;
  const raw = value.trim();
  if (!raw) return null;
  if (raw.length % 2 === 0 && /^[0-9a-f]+$/i.test(raw)) return Buffer.from(raw, "hex");
  try {
    return Buffer.from(raw, "base64");
  } catch {
    return Buffer.from(raw, "utf8");
  }
}

function parseGroupNicknames(extBuffer) {
  const buffer = decodeExtBuffer(extBuffer);
  const nicknames = new Map();
  if (!buffer?.length) return nicknames;
  for (let index = 0; index < buffer.length - 2; index += 1) {
    if (buffer[index] !== 0x0a) continue;
    const idLength = readVarint(buffer, index + 1);
    if (!idLength || idLength.value <= 0 || idLength.value > 96) continue;
    const idStart = idLength.next;
    const idEnd = idStart + idLength.value;
    if (idEnd > buffer.length) continue;
    const memberId = buffer.toString("utf8", idStart, idEnd).trim();
    if (!/^[A-Za-z][A-Za-z0-9_.@-]{3,79}$/.test(memberId) || memberId.includes("@chatroom")) continue;
    if (buffer[idEnd] !== 0x12) continue;
    const nickLength = readVarint(buffer, idEnd + 1);
    if (!nickLength || nickLength.value <= 0 || nickLength.value > 128) continue;
    const nickEnd = nickLength.next + nickLength.value;
    if (nickEnd > buffer.length) continue;
    const nickname = buffer
      .toString("utf8", nickLength.next, nickEnd)
      .replace(/[\x00-\x1F\x7F]/g, "")
      .trim();
    if (!nickname || nickname.includes("@chatroom") || /^wxid_[a-z0-9_]+$/i.test(nickname)) continue;
    nicknames.set(memberId.toLowerCase(), nickname);
    index = nickEnd - 1;
  }
  return nicknames;
}

function createWavBuffer(pcmData, sampleRate = 24000, channels = 1) {
  const header = Buffer.alloc(44);
  header.write("RIFF", 0);
  header.writeUInt32LE(36 + pcmData.length, 4);
  header.write("WAVE", 8);
  header.write("fmt ", 12);
  header.writeUInt32LE(16, 16);
  header.writeUInt16LE(1, 20);
  header.writeUInt16LE(channels, 22);
  header.writeUInt32LE(sampleRate, 24);
  header.writeUInt32LE(sampleRate * channels * 2, 28);
  header.writeUInt16LE(channels * 2, 32);
  header.writeUInt16LE(16, 34);
  header.write("data", 36);
  header.writeUInt32LE(pcmData.length, 40);
  return Buffer.concat([header, pcmData]);
}

class WechatStore {
  constructor(config) {
    this.accountDir = path.resolve(config.accountDir);
    this.dbStorageDir = path.join(this.accountDir, "db_storage");
    this.messageDir = path.join(this.dbStorageDir, "message");
    this.key = Buffer.from(config.dbKeyHex, "hex");
    this.myWxid = String(config.wxid || "").trim();
    this.imageXorKey = Number(config.imageXorKey);
    this.imageAesKey = String(config.imageAesKey || "");
    this.mediaDir = path.resolve(config.mediaDir);
    // 入站媒体中间产物统一放到 .inbound 子目录，由 Python 侧按 24 小时
    // 保留期统一清理，避免长期运行磁盘无限增长。
    this.inboundMediaDir = path.join(this.mediaDir, ".inbound");
    this.statePath = path.resolve(config.statePath);
    this.nativeImageAddonPath = path.resolve(config.nativeImageAddonPath || "");
    this.ffmpegPath = path.resolve(
      config.ffmpegPath || path.join(__dirname, "..", "vendor", "ffmpeg.exe"),
    );
    this.mediaWaitTimeoutMs = Math.max(1000, Number(config.mediaWaitTimeoutMs ?? 120000));
    this.maxRowsPerScan = Math.max(1, Math.min(5000, Number(config.maxRowsPerScan || 500)));
    this.databases = new Map();
    this.mediaDatabases = new Map();
    this.tableMap = new Map();
    this.sessionMap = new Map();
    this.contactMap = new Map();
    this.contactAvatarIndex = new Map();
    this.contactNameIndex = new Map();
    this.groupNicknameCache = new Map();
    this.persistedWatermarks = {};
    this.claimedWatermarks = {};
    this.claimQueues = new Map();
    this.ignoredTableKeys = new Set();
    this.allowSession = () => true;
    this.stateSaveTimer = null;
    this.imageAddon = null;
    this.hardlinkDb = null;
    this.hardlinkDirectories = null;
    this.contactDb = null;
    this.contactRowsStatement = null;
    this.groupNicknameStatement = null;
    this.sessionDb = null;
    this.sessionRowsStatement = null;
    // 消息扫描很频繁，结构元数据只在变脏或低频到期时刷新。
    // 5 分钟长周期 + targeted 扫描的 structureDirty 即时刷新，避免每 5 秒
    // 全量重读 session/contact 与 64 个消息库结构。
    this.structureRefreshIntervalMs = Math.max(
      1000,
      Number(config.structureRefreshIntervalMs ?? 300000),
    );
    this.structureDirty = true;
    this.lastStructureRefreshAt = 0;
    this.messageFileSignatures = new Map();
  }

  initialize(allowSession = null) {
    if (!/^[0-9a-f]{64}$/i.test(this.key.toString("hex"))) throw new Error("Invalid database key");
    if (typeof allowSession === "function") this.allowSession = allowSession;
    fs.mkdirSync(this.mediaDir, { recursive: true });
    fs.mkdirSync(this.inboundMediaDir, { recursive: true });
    this.loadState();
    this.refreshMetadata();
    this.refreshMessageDatabases();
    this.detectChangedMessageDatabases();
    // 首次启动从每张消息表当前末尾开始，避免补发停机期间写入的历史消息。
    this.initializeWatermarks({ startup: true });
    this.structureDirty = false;
  }

  markStructureDirty() {
    this.structureDirty = true;
  }

  detectChangedMessageDatabases() {
    const nextSignatures = new Map();
    const changed = new Set();
    for (const entry of fs.readdirSync(this.messageDir, { withFileTypes: true })) {
      if (!entry.isFile()) continue;
      const match = /^(message_\d+\.db)(?:-(?:wal|shm))?$/i.exec(entry.name);
      if (!match) continue;
      const filePath = path.join(this.messageDir, entry.name);
      const stat = fs.statSync(filePath);
      const signature = `${stat.size}:${stat.mtimeMs}`;
      nextSignatures.set(entry.name.toLowerCase(), signature);
      const previousSignature = this.messageFileSignatures.get(entry.name.toLowerCase());
      if (previousSignature !== signature) {
        changed.add(match[1].toLowerCase());
        if (!previousSignature && /^message_\d+\.db$/i.test(entry.name)) {
          this.structureDirty = true;
        }
      }
    }
    for (const oldName of this.messageFileSignatures.keys()) {
      if (nextSignatures.has(oldName)) continue;
      const match = /^(message_\d+\.db)(?:-(?:wal|shm))?$/i.exec(oldName);
      if (match) changed.add(match[1].toLowerCase());
      if (/^message_\d+\.db$/i.test(oldName)) this.structureDirty = true;
    }
    this.messageFileSignatures = nextSignatures;
    return [...changed];
  }

  refreshStructureIfNeeded(force = false) {
    const now = Date.now();
    const due =
      force ||
      this.structureDirty ||
      now - this.lastStructureRefreshAt >= this.structureRefreshIntervalMs;
    if (!due) return false;
    this.refreshMetadata();
    this.refreshMessageDatabases();
    // 运行中只为新发现的消息表建立水位，已有会话保持原进度。
    this.initializeWatermarks({ startup: false });
    this.structureDirty = false;
    return true;
  }

  loadState() {
    try {
      const state = JSON.parse(fs.readFileSync(this.statePath, "utf8"));
      if (state?.version === 1 && state.wxid === this.myWxid && state.watermarks) {
        this.persistedWatermarks = { ...state.watermarks };
        this.claimedWatermarks = { ...state.watermarks };
        this.ignoredTableKeys = new Set(
          Array.isArray(state.ignoredTables) ? state.ignoredTables.map(String).filter(Boolean) : [],
        );
      }
    } catch (error) {
      if (error?.code !== "ENOENT") throw error;
    }
  }

  saveState() {
    if (this.stateSaveTimer) {
      clearTimeout(this.stateSaveTimer);
      this.stateSaveTimer = null;
    }
    atomicWriteJson(this.statePath, {
      version: 1,
      wxid: this.myWxid,
      updatedAt: new Date().toISOString(),
      watermarks: this.persistedWatermarks,
      ignoredTables: [...this.ignoredTableKeys].sort(),
    });
  }

  scheduleStateSave() {
    if (this.stateSaveTimer) return;
    // 10ms 防抖：ACK 后尽快落盘，收窄崩溃重放窗口。
    this.stateSaveTimer = setTimeout(() => this.saveState(), 10);
    this.stateSaveTimer.unref();
  }

  refreshMetadata() {
    this.refreshSessions();
    this.refreshContacts();
    this.groupNicknameCache.clear();
  }

  refreshSessions() {
    if (!this.sessionDb) {
      const databasePath = path.join(this.dbStorageDir, "session", "session.db");
      this.sessionDb = openEncryptedDatabase(databasePath, this.key);
      const table = this.sessionDb
        .prepare("SELECT name FROM sqlite_master WHERE type='table' AND lower(name)='sessiontable'")
        .get()?.name;
      if (!table) throw new Error("SessionTable not found");
      this.sessionRowsStatement = this.sessionDb.prepare(
        `SELECT * FROM ${quoteIdentifier(table)}`,
      );
    }
    const sessions = this.sessionRowsStatement.all();
    this.sessionMap = new Map(
      sessions
        .map((row) => [String(row.username || "").trim(), row])
        .filter(([sessionId]) => Boolean(sessionId)),
    );
  }

  refreshContacts() {
    if (!this.contactDb) {
      const databasePath = path.join(this.dbStorageDir, "contact", "contact.db");
      this.contactDb = openEncryptedDatabase(databasePath, this.key);
      this.contactRowsStatement = this.contactDb.prepare(
        "SELECT username,alias,remark,nick_name,big_head_url,small_head_url FROM contact " +
          "WHERE username IS NOT NULL AND username != ''",
      );
      this.groupNicknameStatement = this.contactDb.prepare(
        "SELECT ext_buffer FROM chat_room WHERE username=? LIMIT 1",
      );
    }
    const rows = this.contactRowsStatement.all();
    this.contactMap = new Map(
      rows.map((row) => [String(row.username).trim().toLowerCase(), row]),
    );
    this.contactAvatarIndex = new Map();
    this.contactNameIndex = new Map();
    for (const row of rows) {
      const wxid = String(row.username || "").trim();
      if (!wxid || wxid.endsWith("@chatroom")) continue;
      for (const avatar of [row.big_head_url, row.small_head_url]) {
        this.addContactIndex(this.contactAvatarIndex, avatar, wxid);
      }
      for (const name of [row.remark, row.nick_name, row.alias]) {
        this.addContactIndex(this.contactNameIndex, name, wxid);
      }
    }
  }

  contactInfo(wxid) {
    const row = this.contactMap.get(normalizeWxid(wxid)) || {};
    return {
      displayName:
        String(row.remark || "").trim() ||
        String(row.nick_name || "").trim() ||
        String(row.alias || "").trim() ||
        String(wxid || "").trim(),
      avatarUrl: String(row.big_head_url || row.small_head_url || "").trim(),
    };
  }

  selfProfile() {
    const profile = this.contactInfo(this.myWxid);
    return {
      userId: this.myWxid,
      nickname: profile.displayName,
      avatarUrl: profile.avatarUrl,
    };
  }

  addContactIndex(index, rawKey, wxid) {
    const key = String(rawKey || "").trim().toLocaleLowerCase();
    if (!key) return;
    const identities = index.get(key) || new Set();
    identities.add(wxid);
    index.set(key, identities);
  }

  uniqueIndexedIdentity(index, rawKey) {
    const key = String(rawKey || "").trim().toLocaleLowerCase();
    const identities = index.get(key);
    return identities?.size === 1 ? [...identities][0] : "";
  }

  resolveForwardItemIdentity(item) {
    if (!item || typeof item !== "object") return "";
    const explicit = String(item.sourceUsername || "").trim();
    const explicitRow = this.contactMap.get(normalizeWxid(explicit));
    if (explicitRow && !explicit.endsWith("@chatroom")) return explicit;
    return (
      this.uniqueIndexedIdentity(this.contactAvatarIndex, item.sourceheadurl) ||
      this.uniqueIndexedIdentity(this.contactNameIndex, item.sourcename)
    );
  }

  enrichForwardIdentities(items, depth = 0) {
    if (!Array.isArray(items) || depth > 4) return;
    for (const item of items) {
      const sourceWxid = this.resolveForwardItemIdentity(item);
      if (sourceWxid) item.sourceWxid = sourceWxid;
      if (Array.isArray(item.chatRecordList)) {
        this.enrichForwardIdentities(item.chatRecordList, depth + 1);
      }
    }
  }

  sessionDisplayName(sessionId) {
    return this.contactInfo(sessionId).displayName || sessionId;
  }

  sessionFilterInfo(sessionId) {
    const contact = this.contactMap?.get(normalizeWxid(sessionId)) || {};
    return {
      sessionId,
      chatName: this.sessionDisplayName(sessionId),
      blockedSystemSession: isSystemContact({ ...contact, username: sessionId }),
    };
  }

  groupNicknames(sessionId) {
    const cached = this.groupNicknameCache.get(sessionId);
    if (cached) return cached;
    if (!this.groupNicknameStatement) this.refreshContacts();
    const row = this.groupNicknameStatement.get(sessionId);
    const result = parseGroupNicknames(row?.ext_buffer);
    this.groupNicknameCache.set(sessionId, result);
    return result;
  }

  refreshMessageDatabases() {
    const fileNames = fs
      .readdirSync(this.messageDir)
      .filter((name) => /^message_\d+\.db$/i.test(name));
    const currentPaths = new Set(fileNames.map((name) => path.join(this.messageDir, name)));
    for (const [databasePath, info] of this.databases) {
      if (!currentPaths.has(databasePath)) {
        info.db.close();
        this.databases.delete(databasePath);
      }
    }

    const fullHash = new Map();
    const shortHash = new Map();
    for (const sessionId of this.sessionMap.keys()) {
      const digest = crypto.createHash("md5").update(sessionId).digest("hex");
      fullHash.set(digest, sessionId);
      const short = digest.slice(0, 16);
      if (!shortHash.has(short)) shortHash.set(short, sessionId);
      else if (shortHash.get(short) !== sessionId) shortHash.set(short, null);
    }

    this.tableMap.clear();
    for (const databasePath of currentPaths) {
      let info = this.databases.get(databasePath);
      if (!info) {
        const db = openEncryptedDatabase(databasePath, this.key);
        const names = db
          .prepare("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")
          .all()
          .map((row) => String(row.name));
        info = {
          db,
          name2Id: names.find((name) => /^Name2Id/i.test(name)) || "",
          messageTables: names.filter((name) => /^Msg_/i.test(name)),
          newRowsStatements: new Map(),
          senderByRowIdStatement: null,
        };
        this.databases.set(databasePath, info);
      }
      for (const tableName of info.messageTables) {
        const suffix = tableName.slice(4).toLowerCase();
        const sessionId = fullHash.get(suffix) || shortHash.get(suffix.slice(0, 16));
        if (!sessionId) continue;
        const key = this.tableKey(databasePath, tableName);
        this.tableMap.set(key, { databasePath, tableName, sessionId, info });
      }
    }
    this.lastStructureRefreshAt = Date.now();
  }

  tableKey(databasePath, tableName) {
    return `${path.basename(databasePath).toLowerCase()}|${tableName.toLowerCase()}`;
  }

  initializeWatermarks({ startup = false } = {}) {
    let changed = false;
    for (const [key, table] of this.tableMap) {
      const session = this.sessionFilterInfo(table.sessionId);
      if (!this.allowSession(session)) {
        if (!this.ignoredTableKeys.has(key)) {
          this.ignoredTableKeys.add(key);
          changed = true;
        }
        continue;
      }
      if (this.ignoredTableKeys.has(key)) {
        // 解除屏蔽时从当前末尾开始，避免把屏蔽期间的历史消息推给 MaiBot。
        const row = table.info.db
          .prepare(`SELECT MAX(local_id) AS max_id FROM ${quoteIdentifier(table.tableName)}`)
          .get();
        const watermark = integer(row?.max_id, 0);
        this.claimedWatermarks[key] = watermark;
        this.persistedWatermarks[key] = watermark;
        this.claimQueues.delete(key);
        this.ignoredTableKeys.delete(key);
        changed = true;
        continue;
      }
      if (!startup && Object.hasOwn(this.claimedWatermarks, key)) continue;
      // 启动时只记录当前末尾，绝不把启动前的历史消息回放给 MaiBot。
      // 后续新写入的 local_id 更大，会在正常扫描中立即进入队列。
      const row = table.info.db
        .prepare(`SELECT MAX(local_id) AS max_id FROM ${quoteIdentifier(table.tableName)}`)
        .get();
      const watermark = integer(row?.max_id, 0);
      this.claimedWatermarks[key] = watermark;
      this.persistedWatermarks[key] = watermark;
      changed = true;
    }
    if (changed) this.saveState();
  }

  resolveSender(table, row, parsed) {
    const direct =
      String(row.sender_username || "").trim() ||
      String(parsed.patInfo?.fromWxid || "").trim() ||
      extractSenderUsernameFromContent(parsed.rawContent);
    if (direct) return direct;
    const senderId = integer(row.real_sender_id, 0);
    if (!senderId || !table.info.name2Id) return "";
    if (!table.info.senderByRowIdStatement) {
      table.info.senderByRowIdStatement = table.info.db.prepare(
        `SELECT user_name FROM ${quoteIdentifier(table.info.name2Id)} WHERE rowid=? LIMIT 1`,
      );
    }
    const sender = table.info.senderByRowIdStatement.get(senderId);
    return String(sender?.user_name || "").trim();
  }

  enrichQuoteIdentity(table, parsed) {
    const quote = parsed.quote?.quote;
    if (!quote || quote.senderWxid) return;
    const rawid = integerToken(parsed.quote.replyToMessageId);
    if (!rawid) return;
    let referenced;
    try {
      referenced = table.info.db
        .prepare(
          `SELECT * FROM ${quoteIdentifier(table.tableName)} ` +
            "WHERE CAST(server_id AS TEXT)=? LIMIT 1",
        )
        .get(rawid);
    } catch {
      return;
    }
    if (!referenced) return;
    const referencedParsed = parseMessage(referenced);
    const resolvedSender = this.resolveSender(table, referenced, referencedParsed);
    const senderWxid = isOutgoingMessage(
      referenced,
      resolvedSender,
      this.myWxid,
    )
      ? this.myWxid
      : resolvedSender;
    if (!senderWxid) return;
    quote.senderWxid = senderWxid;
    if (!quote.accountName) quote.accountName = this.contactInfo(senderWxid).displayName;
  }

  scanNewRows(options = {}) {
    const databaseNames = Array.isArray(options.databaseNames)
      ? new Set(options.databaseNames.map((name) => String(name).toLowerCase()))
      : null;
    const targeted = Boolean(databaseNames?.size);
    const scanStartedAt = performance.now();
    const structureStartedAt = performance.now();
    // 定向扫描只在结构确实变脏时刷新元数据；周期性全量扫描继续承担兜底刷新。
    const structureRefreshed = targeted
      ? (this.structureDirty ? this.refreshStructureIfNeeded(true) : false)
      : this.refreshStructureIfNeeded();
    const structureMs = performance.now() - structureStartedAt;
    const groups = [];
    for (const [key, table] of this.tableMap) {
      if (targeted && !databaseNames.has(path.basename(table.databasePath).toLowerCase())) continue;
      const watermark = integer(this.claimedWatermarks[key], 0);
      const session = this.sessionFilterInfo(table.sessionId);
      if (!this.allowSession(session)) {
        // 屏蔽期间完全跳过消息表，不查询正文、不解析 XML，也不恢复媒体。
        if (!this.ignoredTableKeys.has(key)) {
          this.ignoredTableKeys.add(key);
          this.scheduleStateSave();
        }
        continue;
      }
      let statement = table.info.newRowsStatements.get(table.tableName);
      if (!statement) {
        statement = table.info.db.prepare(
          `SELECT * FROM ${quoteIdentifier(table.tableName)} ` +
            "WHERE local_id>? ORDER BY local_id ASC LIMIT ?",
        );
        table.info.newRowsStatements.set(table.tableName, statement);
      }
      const queryStartedAt = performance.now();
      const rows = statement.all(watermark, this.maxRowsPerScan);
      const queryMs = performance.now() - queryStartedAt;
      if (!rows.length) continue;
      const events = [];
      for (const row of rows) {
        const parseStartedAt = performance.now();
        const parsed = parseMessage(row);
        const contentParseMs = performance.now() - parseStartedAt;
        const identityStartedAt = performance.now();
        const senderWxid = this.resolveSender(table, row, parsed);
        const localId = integer(row.local_id, 0);
        this.claimedWatermarks[key] = Math.max(integer(this.claimedWatermarks[key], 0), localId);
        const outgoing = isOutgoingMessage(row, senderWxid, this.myWxid);
        this.registerClaim(key, localId, outgoing);
        if (outgoing) {
          continue;
        }
        const event = this.buildEvent(table, row, parsed, senderWxid, key, localId);
        event._timing = {
          trigger: String(options.trigger || "unknown"),
          requestedAtMs: Number(options.requestedAtMs || Date.now()),
          scanStartedAtMs: Number(options.scanStartedAtMs || Date.now()),
          structureRefreshed,
          structureMs,
          queryMs,
          contentParseMs,
          identityMs: performance.now() - identityStartedAt,
          parseMs: performance.now() - parseStartedAt,
          databaseName: path.basename(table.databasePath),
          targeted,
        };
        events.push(event);
      }
      if (events.length) groups.push({ sessionId: table.sessionId, events });
    }
    const scanMs = performance.now() - scanStartedAt;
    for (const group of groups) {
      for (const event of group.events) {
        event._timing.scanMs = scanMs;
        event._timing.readyAtMs = Date.now();
      }
    }
    return groups;
  }

  sessionTables(chatId) {
    /* 按原生会话 ID 或显示名匹配消息表（出站侧只持有显示名）。
    返回 [tableKey, table] 数组，优先原生 ID 精确匹配。 */
    const direct = [];
    const byName = [];
    for (const [key, table] of this.tableMap) {
      if (table.sessionId === String(chatId || "")) {
        direct.push([key, table]);
      } else if (this.sessionDisplayName(table.sessionId) === String(chatId || "")) {
        byName.push([key, table]);
      }
    }
    return direct.length ? direct : byName;
  }

  findOutgoingReceipt(chatId, sinceMs) {
    /* 出站回执确认：查找会话中 IsSend=1 且发送时间不早于 sinceMs 的消息行。 */
    const sinceSeconds = Math.floor(Number(sinceMs || 0) / 1000);
    for (const [, table] of this.sessionTables(chatId)) {
      try {
        const row = table.info.db
          .prepare(
            `SELECT create_time FROM ${quoteIdentifier(table.tableName)} ` +
              "WHERE IsSend=1 AND create_time>=? ORDER BY local_id ASC LIMIT 1",
          )
          .get(sinceSeconds);
        if (row) return integer(row.create_time, 0);
      } catch {
        // 单表查询失败跳过，不阻断其他表。
      }
    }
    return null;
  }

  scanBackfill(sessionId, sinceMs, limit = 50) {
    /* 停机补拉：按时间窗口读取水位之前的消息并构造事件。

    与 scanNewRows 的差异：不注册水位 claim（backfill 事件 ACK 后
    不推进水位），不带 _ack（store.confirm 对空 ack 是 no-op）。
    */
    const sinceSeconds = Math.floor(Number(sinceMs || 0) / 1000);
    const maxCount = Math.max(1, Math.min(200, Number(limit) || 50));
    const results = [];
    for (const [tableKey, table] of this.sessionTables(sessionId)) {
      const watermark = integer(this.claimedWatermarks[tableKey], 0);
      let rows;
      try {
        rows = table.info.db
          .prepare(
            `SELECT * FROM ${quoteIdentifier(table.tableName)} ` +
              "WHERE create_time>=? AND local_id<=? ORDER BY local_id ASC LIMIT ?",
          )
          .all(sinceSeconds, watermark, maxCount - results.length);
      } catch {
        continue;
      }
      for (const row of rows) {
        const parsed = parseMessage(row);
        const senderWxid = this.resolveSender(table, row, parsed);
        if (isOutgoingMessage(row, senderWxid, this.myWxid)) continue;
        const localId = integer(row.local_id, 0);
        const event = this.buildEvent(table, row, parsed, senderWxid, tableKey, localId);
        event._backfill = true;
        results.push(event);
        if (results.length >= maxCount) return results;
      }
    }
    return results;
  }

  buildEvent(table, row, parsed, senderWxid, tableKey, localId) {
    const sessionId = table.sessionId;
    const chatType = sessionId.endsWith("@chatroom") ? "group" : "private";
    const isSystem =
      parsed.messageType === "system" ||
      (senderWxid === "weixin" && parsed.messageType !== "recall");
    const effectiveSenderWxid = isSystem ? "weixin" : senderWxid;
    const senderProfile = this.contactInfo(effectiveSenderWxid || sessionId);
    const groupProfile = chatType === "group" ? this.contactInfo(sessionId) : null;
    const groupNickname =
      chatType === "group" && !isSystem
        ? this.groupNicknames(sessionId).get(normalizeWxid(effectiveSenderWxid)) || ""
        : "";
    const senderName = isSystem
      ? "微信系统消息"
      : groupNickname || senderProfile.displayName || effectiveSenderWxid || "未知发送者";
    const serverId = integerToken(row.server_id);
    const rawid = serverId || `local-${path.basename(table.databasePath)}-${table.tableName}-${localId}`;
    const createTime = integer(row.create_time, Math.floor(Date.now() / 1000));
    this.enrichQuoteIdentity(table, parsed);
    const chatRecordList = parsed.app?.chatRecordList;
    this.enrichForwardIdentities(chatRecordList);
    const appMetadata = parsed.app ? { ...parsed.app } : undefined;
    if (appMetadata) delete appMetadata.chatRecordList;
    const mentionUsers = chatType === "group"
      ? (Array.isArray(parsed.mentionUserIds) ? parsed.mentionUserIds : [])
          .map((mentionId) => {
            const userId = String(mentionId || "").trim();
            if (!userId) return null;
            const groupCardName = this.groupNicknames(sessionId).get(normalizeWxid(userId)) || "";
            const profileName = this.contactInfo(userId).displayName;
            const nickname = profileName && profileName !== userId ? profileName : "";
            return {
              userId,
              nickname,
              cardName: groupCardName,
            };
          })
          .filter(Boolean)
      : [];
    const raw = {
      event: "message.new",
      selfId: this.myWxid,
      sessionId,
      sessionType: chatType === "group" ? "group" : "other",
      rawid,
      sourceName: senderName,
      groupName: chatType === "group" ? groupProfile.displayName : undefined,
      content: parsed.rawContent,
      senderWxid: effectiveSenderWxid,
      senderIdentitySource: "local_database_name2id",
      localType: parsed.localType,
      localMessageId: localId,
      serverMessageId: serverId || undefined,
      wxMessageType: parsed.messageType,
      appType: Number(parsed.app?.app_type || 0),
      quote: parsed.quote?.quote ? { ...parsed.quote.quote } : undefined,
      replyToMessageId: parsed.quote?.replyToMessageId,
      app: appMetadata,
      location: parsed.locationInfo ? { ...parsed.locationInfo } : undefined,
      video: parsed.videoInfo ? { ...parsed.videoInfo } : undefined,
      contactCard: parsed.contactCardInfo ? { ...parsed.contactCardInfo } : undefined,
      notice: parsed.noticeInfo ? { ...parsed.noticeInfo } : undefined,
      chatRecordTitle: parsed.app?.chatRecordTitle,
      chatRecordList: Array.isArray(chatRecordList) ? chatRecordList : undefined,
      fileSize: Number(parsed.app?.fileSize || 0) || undefined,
      fileMd5: String(parsed.app?.fileMd5 || "").trim() || undefined,
      mentionUserIds: Array.isArray(parsed.mentionUserIds) ? parsed.mentionUserIds : undefined,
      mentionUsers: mentionUsers.length ? mentionUsers : undefined,
    };
    if (raw.quote && sameWechatIdentity(raw.quote.senderWxid, this.myWxid)) {
      raw.quote.targetIsSend = 1;
    }
    if (parsed.patInfo) {
      raw.patFromWxid = parsed.patInfo.fromWxid || undefined;
      raw.patTargetWxid = parsed.patInfo.targetWxid || undefined;
    }
    if (parsed.messageType === "recall") {
      raw.wechatSystemEvent = "recall";
    } else if (isSystem) {
      raw.wechatSystemEvent = "system";
    } else if (parsed.localType === 266287972401) {
      raw.wechatSystemEvent = "pat";
    }
    return {
      _ack: { tableKey, localId },
      event: "message.new",
      rawid,
      sessionId,
      chatType,
      chatName: chatType === "group" ? groupProfile.displayName : this.sessionDisplayName(sessionId),
      sender: senderName,
      senderWxid: effectiveSenderWxid || (chatType === "private" ? sessionId : ""),
      userNickname: senderProfile.displayName || senderName,
      groupCardName: groupNickname,
      avatarUrl: senderProfile.avatarUrl,
      groupAvatarUrl: groupProfile?.avatarUrl || "",
      timestamp: createTime,
      content: parsed.display,
      messageType: parsed.messageType,
      fileName: parsed.fileName,
      mentionUserIds: Array.isArray(parsed.mentionUserIds) ? parsed.mentionUserIds : [],
      mentionUsers,
      raw,
      parsed,
      source: {
        databasePath: table.databasePath,
        tableName: table.tableName,
        localId,
        serverId,
      },
    };
  }

  confirm(ack) {
    const key = String(ack?.tableKey || "");
    const localId = integer(ack?.localId, 0);
    if (!key || !localId) return;
    const queue = this.claimQueues.get(key) || [];
    const claim = queue.find((item) => item.localId === localId);
    if (!claim) return;
    claim.acknowledged = true;
    this.advanceConfirmed(key);
  }

  registerClaim(key, localId, acknowledged = false) {
    if (!key || !localId) return;
    const queue = this.claimQueues.get(key) || [];
    if (!queue.some((item) => item.localId === localId)) {
      queue.push({ localId, acknowledged: Boolean(acknowledged) });
      this.claimQueues.set(key, queue);
    }
    this.advanceConfirmed(key);
  }

  advanceConfirmed(key) {
    const queue = this.claimQueues.get(key) || [];
    let advanced = false;
    while (queue.length && queue[0].acknowledged) {
      const claim = queue.shift();
      this.persistedWatermarks[key] = Math.max(
        integer(this.persistedWatermarks[key], 0),
        claim.localId,
      );
      advanced = true;
    }
    if (!queue.length) this.claimQueues.delete(key);
    if (advanced) this.scheduleStateSave();
  }

  reject() {
    this.saveState();
  }

  loadImageAddon() {
    if (this.imageAddon !== null) return this.imageAddon || null;
    try {
      const addon = require(this.nativeImageAddonPath);
      this.imageAddon = typeof addon?.decryptDatNative === "function" ? addon : false;
    } catch {
      this.imageAddon = false;
    }
    return this.imageAddon || null;
  }

  openHardlinkDatabase() {
    if (this.hardlinkDb) return this.hardlinkDb;
    const databasePath = path.join(this.dbStorageDir, "hardlink", "hardlink.db");
    if (!fs.existsSync(databasePath)) return null;
    try {
      this.hardlinkDb = openEncryptedDatabase(databasePath, this.key);
      this.hardlinkDirectories = new Map(
        this.hardlinkDb
          .prepare("SELECT rowid,username FROM dir2id")
          .all()
          .map((row) => [String(row.rowid), String(row.username || "")]),
      );
    } catch {
      this.hardlinkDb = null;
      this.hardlinkDirectories = null;
    }
    return this.hardlinkDb;
  }

  resolveImageHardlink(md5) {
    const normalized = String(md5 || "").trim().toLowerCase();
    if (!/^[0-9a-f]{32}$/.test(normalized)) return "";
    const db = this.openHardlinkDatabase();
    if (!db) return "";
    let rows = [];
    try {
      rows = db
        .prepare(
          "SELECT file_name,dir1,dir2,type,modify_time FROM image_hardlink_info_v4 " +
          "WHERE lower(md5)=? ORDER BY type ASC,modify_time DESC LIMIT 8",
        )
        .all(normalized);
    } catch {
      return "";
    }
    for (const row of rows) {
      const first = this.hardlinkDirectories?.get(String(row.dir1)) || "";
      const second = this.hardlinkDirectories?.get(String(row.dir2)) || "";
      const fileName = path.basename(String(row.file_name || ""));
      if (!first || !second || !fileName) continue;
      const candidate = path.join(this.accountDir, "msg", "attach", first, second, "Img", fileName);
      if (fs.existsSync(candidate)) return candidate;
    }
    return "";
  }

  async convertWxgf(data, outputStem) {
    if (!fs.existsSync(this.ffmpegPath)) return "";
    const token = crypto.randomBytes(6).toString("hex");
    const inputPath = path.join(this.inboundMediaDir, `.${outputStem}.${process.pid}.${token}.wxgf`);
    const outputPath = path.join(this.inboundMediaDir, `${outputStem}.png`);
    try {
      fs.writeFileSync(inputPath, data, { mode: 0o600 });
      await runFfmpeg(this.ffmpegPath, inputPath, outputPath);
      const handle = fs.openSync(outputPath, "r");
      try {
        const header = Buffer.alloc(16);
        const bytesRead = fs.readSync(handle, header, 0, header.length, 0);
        if (detectImageExtension(header.subarray(0, bytesRead)) !== "png") return "";
      } finally {
        fs.closeSync(handle);
      }
      return outputPath;
    } catch {
      try { fs.unlinkSync(outputPath); } catch {}
      return "";
    } finally {
      try { fs.unlinkSync(inputPath); } catch {}
    }
  }

  async decryptDatPath(datPath, outputStem) {
    const addon = this.loadImageAddon();
    if (!datPath || !addon || !Number.isFinite(this.imageXorKey)) return "";
    let result;
    try {
      result = addon.decryptDatNative(datPath, this.imageXorKey, this.imageAesKey || undefined);
    } catch (err) {
      // 密钥缺失/AES段校验失败等异常必须降级为占位, 否则图片消息会
      // 击穿 sidecar 主循环导致入站整体崩溃(群聊表情包场景高发)。
      console.log(`[image] DAT 解密失败, 降级为占位: ${String(err?.message || err).slice(0, 80)}`);
      return "";
    }
    if (!result?.data || !Buffer.isBuffer(result.data)) return "";
    const extension = detectImageExtension(result.data);
    if (extension === "bin") {
      if (isWxgfImage(result.data)) return this.convertWxgf(result.data, outputStem);
      return "";
    }
    const outputPath = path.join(this.inboundMediaDir, `${outputStem}.${extension}`);
    fs.writeFileSync(outputPath, result.data, { mode: 0o600 });
    return outputPath;
  }

  findImageDat(event) {
    const token = event.parsed?.imageDatName || event.parsed?.imageInfo?.md5 || "";
    if (!token) return "";
    const month = new Date(event.timestamp * 1000).toISOString().slice(0, 7);
    const sessionHash = crypto.createHash("md5").update(event.sessionId).digest("hex");
    const directory = path.join(this.accountDir, "msg", "attach", sessionHash, month, "Img");
    const names = [`${token}.dat`, `${token}_h.dat`, `${token}_t.dat`];
    for (const name of names) {
      const candidate = path.join(directory, name);
      if (fs.existsSync(candidate)) return candidate;
    }
    return "";
  }

  async decryptImage(event) {
    const datPath = this.findImageDat(event);
    return this.decryptDatPath(datPath, `local_${event.rawid}_image`);
  }

  findForwardedOriginalImage(item) {
    const serverId = integerToken(item?.fromnewmsgid || item?.datasourceid);
    if (!serverId) return "";
    for (const table of this.tableMap.values()) {
      try {
        const row = table.info.db
          .prepare(
            `SELECT * FROM ${quoteIdentifier(table.tableName)} ` +
            "WHERE CAST(server_id AS TEXT)=? LIMIT 1",
          )
          .get(serverId);
        if (!row) continue;
        const parsed = parseMessage(row);
        if (parsed.localType !== 3) continue;
        return this.findImageDat({
          sessionId: table.sessionId,
          timestamp: integer(row.create_time, item.srcMsgCreateTime || 0),
          parsed,
        });
      } catch {
        continue;
      }
    }
    return "";
  }

  resolveForwardedImageDat(item) {
    const candidates = [item?.fullmd5, item?.md5, item?.thumbfullmd5];
    for (const candidate of candidates) {
      const resolved = this.resolveImageHardlink(candidate);
      if (resolved) return resolved;
    }
    return this.findForwardedOriginalImage(item);
  }

  async downloadWechatMedia(value, outputStem, maxBytes = 10 * 1024 * 1024) {
    const requested = trustedWechatMediaUrl(value);
    if (!requested) return "";
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 4000);
    try {
      const response = await fetch(requested, {
        redirect: "follow",
        signal: controller.signal,
        headers: { "User-Agent": "Mozilla/5.0 WeMai/0.4" },
      });
      if (!response.ok || !trustedWechatMediaUrl(response.url)) return "";
      const declared = Number(response.headers.get("content-length") || 0);
      if (declared > maxBytes) return "";
      const reader = response.body?.getReader();
      if (!reader) return "";
      const chunks = [];
      let total = 0;
      while (true) {
        const { done, value: chunk } = await reader.read();
        if (done) break;
        total += chunk.byteLength;
        if (total > maxBytes) {
          await reader.cancel();
          return "";
        }
        chunks.push(Buffer.from(chunk));
      }
      const data = Buffer.concat(chunks);
      const extension = detectImageExtension(data);
      if (extension === "bin") return "";
      const outputPath = path.join(this.inboundMediaDir, `${outputStem}.${extension}`);
      fs.writeFileSync(outputPath, data, { mode: 0o600 });
      return outputPath;
    } catch {
      return "";
    } finally {
      clearTimeout(timeout);
    }
  }

  collectForwardMedia(items, result = [], depth = 0) {
    if (!Array.isArray(items) || depth > 4) return result;
    for (const item of items) {
      if ([2, 3, 37, 47].includes(Number(item?.datatype))) result.push(item);
      this.collectForwardMedia(item?.chatRecordList, result, depth + 1);
      if (result.length >= 24) break;
    }
    return result;
  }

  async enrichForwardMedia(event) {
    const items = this.collectForwardMedia(event.raw?.chatRecordList).slice(0, 12);
    let cursor = 0;
    const worker = async () => {
      while (cursor < items.length) {
        const index = cursor++;
        const item = items[index];
        const type = Number(item.datatype);
        const stem = `local_${event.rawid}_forward_${index + 1}`;
        let localPath = "";
        if (type === 2 || type === 3) {
          const datPath = this.resolveForwardedImageDat(item);
          if (datPath) localPath = await this.decryptDatPath(datPath, stem);
          if (!localPath) {
            localPath = await this.downloadWechatMedia(
              item.dataurl || item.datacdnurl || item.datathumburl,
              stem,
            );
          }
        } else {
          const emoji = item.emoji || {};
          localPath = await this.downloadWechatMedia(
            emoji.cdnUrl || emoji.externalUrl,
            stem,
          );
        }
        if (localPath) {
          item.localPath = localPath;
          item.localMediaType = type === 37 || type === 47 ? "emoji" : "image";
        }
      }
    };
    await Promise.all(Array.from({ length: Math.min(4, items.length) }, worker));
  }

  findDownloadedFile(event) {
    const fileName = path.basename(String(event.fileName || ""));
    if (!fileName) return "";
    const month = new Date(event.timestamp * 1000).toISOString().slice(0, 7);
    const directory = path.join(this.accountDir, "msg", "file", month);
    if (!fs.existsSync(directory)) return "";
    const exact = path.join(directory, fileName);
    if (fs.existsSync(exact)) return exact;
    const files = fs
      .readdirSync(directory, { withFileTypes: true })
      .filter((entry) => entry.isFile() && (entry.name === fileName || entry.name.endsWith(`_${fileName}`)))
      .map((entry) => path.join(directory, entry.name));
    files.sort((left, right) => fs.statSync(right).mtimeMs - fs.statSync(left).mtimeMs);
    return files[0] || "";
  }

  openMediaDatabases() {
    return fs
      .readdirSync(this.messageDir)
      .filter((name) => /^media_\d+\.db$/i.test(name))
      .map((name) => path.join(this.messageDir, name));
  }

  getMediaDatabase(databasePath) {
    const existing = this.mediaDatabases.get(databasePath);
    if (existing && existing.open) return existing;
    if (existing) {
      try {
        existing.close();
      } catch {
        // 忽略关闭失败
      }
    }
    const db = openEncryptedDatabase(databasePath, this.key);
    this.mediaDatabases.set(databasePath, db);
    return db;
  }

  closeMediaDatabases() {
    for (const db of this.mediaDatabases.values()) {
      try {
        db.close();
      } catch {
        // 忽略关闭失败
      }
    }
    this.mediaDatabases.clear();
  }

  findVoiceBlob(event) {
    for (const databasePath of this.openMediaDatabases()) {
      let db;
      try {
        db = this.getMediaDatabase(databasePath);
        const byServer = event.source.serverId
          ? db.prepare("SELECT voice_data FROM VoiceInfo WHERE CAST(svr_id AS TEXT)=? LIMIT 1").get(event.source.serverId)
          : null;
        if (byServer?.voice_data) return Buffer.from(byServer.voice_data);
        const byLocal = db
          .prepare("SELECT voice_data FROM VoiceInfo WHERE local_id=? AND create_time=? ORDER BY rowid DESC LIMIT 1")
          .get(event.source.localId, event.timestamp);
        if (byLocal?.voice_data) return Buffer.from(byLocal.voice_data);
      } catch {
        // 单个媒体库损坏/被占用时跳过，不阻断语音消息。
      }
    }
    return null;
  }

  async decodeVoice(event) {
    const silk = this.findVoiceBlob(event);
    if (!silk?.length) return "";
    const result = await silkWasm.decode(silk, 24000);
    if (!result?.data) return "";
    const wav = createWavBuffer(Buffer.from(result.data), 24000, 1);
    const outputPath = path.join(this.inboundMediaDir, `local_${event.rawid}_voice.wav`);
    fs.writeFileSync(outputPath, wav, { mode: 0o600 });
    return outputPath;
  }

  async enrichMedia(event) {
    if (event.messageType === "image") {
      try {
        const imagePath = await this.waitForMedia(
          () => this.decryptImage(event),
          Math.min(this.mediaWaitTimeoutMs, 10000),
        );
        if (imagePath) event.content = imagePath;
        else event.messageType = "text";
      } catch {
        // 单条图片的 I/O 错误（磁盘满/只读）不应杀死整个入站进程。
        event.messageType = "text";
      }
    } else if (event.messageType === "voice") {
      try {
        const voicePath = await this.waitForMedia(
          () => this.decodeVoice(event),
          Math.min(this.mediaWaitTimeoutMs, 10000),
        );
        if (voicePath) event.content = voicePath;
        else event.messageType = "text";
      } catch {
        event.messageType = "text";
      }
    } else if (event.messageType === "emoji") {
      const emoji = event.parsed?.emojiInfo || {};
      const emojiPath = await this.downloadWechatMedia(
        emoji.cdnUrl || emoji.externalUrl,
        `local_${event.rawid}_emoji`,
      );
      if (emojiPath) event.content = emojiPath;
      else event.messageType = "text";
    } else if (event.messageType === "file") {
      try {
        const filePath = await this.waitForMedia(
          () => this.findDownloadedFile(event),
          this.mediaWaitTimeoutMs,
        );
        if (filePath) event.content = filePath;
        else event.messageType = "text";
      } catch {
        // 文件目录读取异常时降级为文本占位，不中断整个入站。
        event.messageType = "text";
      }
    }
    if (Array.isArray(event.raw?.chatRecordList)) {
      await this.enrichForwardMedia(event);
    }
    delete event.parsed;
    delete event.source;
    return event;
  }

  async waitForMedia(probe, timeoutMs) {
    const deadline = Date.now() + Math.max(0, Number(timeoutMs) || 0);
    let delayMs = 50;
    while (true) {
      const value = await probe();
      if (value) return value;
      const remaining = deadline - Date.now();
      if (remaining <= 0) return "";
      await new Promise((resolve) => setTimeout(resolve, Math.min(delayMs, remaining)));
      delayMs = Math.min(1000, delayMs * 2);
    }
  }

  close() {
    this.saveState();
    for (const info of this.databases.values()) info.db.close();
    this.closeMediaDatabases();
    if (this.hardlinkDb) this.hardlinkDb.close();
    if (this.contactDb) this.contactDb.close();
    if (this.sessionDb) this.sessionDb.close();
    this.hardlinkDb = null;
    this.hardlinkDirectories = null;
    this.contactDb = null;
    this.contactRowsStatement = null;
    this.groupNicknameStatement = null;
    this.sessionDb = null;
    this.sessionRowsStatement = null;
    this.databases.clear();
    this.claimQueues.clear();
    this.messageFileSignatures.clear();
  }
}

module.exports = {
  WechatStore,
  isOutgoingMessage,
  openEncryptedDatabase,
  parseGroupNicknames,
  sameWechatIdentity,
};
