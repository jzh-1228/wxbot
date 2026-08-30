"use strict";

const fzstd = require("fzstd");

// 微信本地数据库消息映射：保持消息标签和字段回退顺序稳定。

const TYPE_LABELS = new Map([
  [1, "[文本]"],
  [3, "[图片]"],
  [34, "[语音消息]"],
  [42, "[名片]"],
  [43, "[视频]"],
  [47, "[动画表情]"],
  [48, "[位置]"],
  [49, "[链接]"],
  [50, "[通话]"],
  [10000, "[系统消息]"],
  [244813135921, "[引用消息]"],
  [266287972401, "拍一拍"],
  [81604378673, "[聊天记录]"],
  [34359738417, "[文件]"],
  [103079215153, "[文件]"],
  [25769803825, "[文件]"],
]);

function decodeHtmlEntities(value) {
  let result = String(value || "");
  for (let attempt = 0; attempt < 2; attempt += 1) {
    const decoded = result
      .replaceAll("&amp;", "&")
      .replaceAll("&lt;", "<")
      .replaceAll("&gt;", ">")
      .replaceAll("&quot;", '"')
      .replaceAll("&apos;", "'")
      .replace(/&#(\d+);/g, (_, code) => String.fromCodePoint(Number(code)))
      .replace(/&#x([0-9a-f]+);/gi, (_, code) => String.fromCodePoint(parseInt(code, 16)));
    if (decoded === result) break;
    result = decoded;
  }
  return result;
}

function cleanUtf16(input) {
  const source = String(input || "").replace(
    /[\x00-\x08\x0B\x0C\x0E-\x1F\x7F-\x9F]/g,
    "",
  );
  let result = "";
  for (let index = 0; index < source.length; index += 1) {
    const code = source.charCodeAt(index);
    if (code >= 0xd800 && code <= 0xdbff) {
      const next = source.charCodeAt(index + 1);
      if (next >= 0xdc00 && next <= 0xdfff) {
        result += source[index] + source[index + 1];
        index += 1;
      } else {
        result += "\uFFFD";
      }
    } else if (code >= 0xdc00 && code <= 0xdfff) {
      result += "\uFFFD";
    } else {
      result += source[index];
    }
  }
  return result;
}

function stripSenderPrefix(content) {
  return String(content || "").replace(
    /^\s*([a-zA-Z0-9_@-]+):(?!\/\/)(?:\s*(?:\r?\n|<br\s*\/?>)\s*|\s*)/i,
    "",
  );
}

function extractSenderUsernameFromContent(content) {
  const normalized = cleanUtf16(decodeHtmlEntities(content));
  const match = /^\s*([a-zA-Z0-9_@-]{4,}):(?!\/\/)\s*(?:\r?\n|<br\s*\/?>)/i.exec(
    normalized,
  );
  return match?.[1]?.trim() || "";
}

function extractXmlValue(xml, tagName) {
  const regex = new RegExp(`<${tagName}(?:\\s[^>]*)?>([\\s\\S]*?)</${tagName}>`, "i");
  const match = regex.exec(String(xml || ""));
  return match
    ? decodeHtmlEntities(match[1].replace(/<!\[CDATA\[/g, "").replace(/\]\]>/g, "")).trim()
    : "";
}

function extractXmlAttribute(xml, tagName, attributeName) {
  const regex = new RegExp(
    `<${tagName}[^>]*\\s${attributeName}\\s*=\\s*['\"]([^'\"]*)['\"]`,
    "i",
  );
  return decodeHtmlEntities(regex.exec(String(xml || ""))?.[1] || "").trim();
}

function decodeBinaryContent(data, fallbackValue = "") {
  if (!Buffer.isBuffer(data) || data.length === 0) return "";
  try {
    if (data.length >= 4) {
      const magicLE = data.readUInt32LE(0);
      const magicBE = data.readUInt32BE(0);
      if (magicLE === 0xfd2fb528 || magicBE === 0xfd2fb528) {
        return Buffer.from(fzstd.decompress(data)).toString("utf8");
      }
    }
    const decoded = data.toString("utf8");
    const replacementCount = (decoded.match(/\uFFFD/g) || []).length;
    if (replacementCount < decoded.length * 0.2) return decoded.replace(/\uFFFD/g, "");
    return fallbackValue || data.toString("latin1");
  } catch {
    return fallbackValue;
  }
}

function decodeMaybeCompressed(raw) {
  if (!raw) return "";
  if (Buffer.isBuffer(raw) || raw instanceof Uint8Array) {
    return decodeBinaryContent(Buffer.from(raw));
  }
  if (typeof raw !== "string") return "";
  const compact = raw.replace(/\s+/g, "").trim();
  if (compact.length > 16 && compact.length % 2 === 0 && /^[0-9a-f]+$/i.test(compact)) {
    return decodeBinaryContent(Buffer.from(compact, "hex"), raw);
  }
  if (compact.length > 16 && compact.length % 4 === 0 && /^[A-Za-z0-9+/=]+$/.test(compact)) {
    try {
      return decodeBinaryContent(Buffer.from(compact, "base64"), raw);
    } catch {
      return raw;
    }
  }
  return raw;
}

function decodeMessageContent(messageContent, compressContent) {
  return decodeMaybeCompressed(compressContent) || decodeMaybeCompressed(messageContent);
}

function decodePackedInfo(raw) {
  if (!raw) return null;
  if (Buffer.isBuffer(raw) || raw instanceof Uint8Array) return Buffer.from(raw);
  if (Array.isArray(raw)) return Buffer.from(raw);
  if (typeof raw === "object" && Array.isArray(raw.data)) return Buffer.from(raw.data);
  if (typeof raw !== "string") return null;
  const compact = raw.replace(/\s+/g, "");
  if (compact.length % 2 === 0 && /^[0-9a-f]+$/i.test(compact)) {
    return Buffer.from(compact, "hex");
  }
  try {
    return Buffer.from(raw, "base64");
  } catch {
    return null;
  }
}

function parseImageDatNameFromRow(row) {
  const packed =
    row.packed_info_data ??
    row.packedInfoData ??
    row.packed_info_blob ??
    row.BytesExtra ??
    row.bytes_extra ??
    row.WCDB_CT_packed_info ??
    row.reserved0;
  const buffer = decodePackedInfo(packed);
  if (!buffer?.length) return "";
  const printable = Buffer.from(
    [...buffer].map((byte) => (byte >= 0x20 && byte <= 0x7e ? byte : 0x20)),
  ).toString("utf8");
  const datMatch = /([0-9a-f]{8,})(?:\.t)?\.dat/i.exec(printable);
  if (datMatch?.[1]) return datMatch[1].toLowerCase();
  return /([0-9a-f]{16,})/i.exec(printable)?.[1]?.toLowerCase() || "";
}

function parseImageInfo(content) {
  return {
    md5: extractXmlValue(content, "md5") || extractXmlAttribute(content, "img", "md5"),
    aesKey: extractXmlAttribute(content, "img", "aeskey"),
    cdnThumbUrl: extractXmlAttribute(content, "img", "cdnthumburl"),
  };
}

function directAppMessageType(content) {
  const appMatch = /<appmsg[\s\S]*?>([\s\S]*?)<\/appmsg>/i.exec(content);
  const source = (appMatch?.[1] || content)
    .replace(/<refermsg[\s\S]*?<\/refermsg>/gi, "")
    .replace(/<patMsg[\s\S]*?<\/patMsg>/gi, "");
  return extractXmlValue(source, "type");
}

function parseFinderInfo(content) {
  const finder = extractXmlValue(content, "finderFeed");
  if (!finder) return null;
  const rawTitle = cleanUtf16(extractXmlValue(content, "title"));
  const description = cleanUtf16(extractXmlValue(finder, "desc"));
  const nickname = cleanUtf16(extractXmlValue(finder, "nickname"));
  const duration = Number(extractXmlValue(finder, "videoPlayDuration") || 0);
  const title = !rawTitle || rawTitle.includes("不支持") ? description : rawTitle;
  return {
    title,
    description,
    nickname,
    username: extractXmlValue(finder, "username"),
    avatar: extractXmlValue(finder, "avatar"),
    coverUrl:
      extractXmlValue(finder, "thumbUrl") ||
      extractXmlValue(finder, "coverUrl") ||
      extractXmlValue(finder, "thumburl") ||
      extractXmlValue(finder, "coverurl"),
    mediaUrl: extractXmlValue(finder, "url"),
    objectId: extractXmlValue(finder, "objectId"),
    duration: Number.isFinite(duration) && duration > 0 ? duration : 0,
  };
}

function renderFinderInfo(info) {
  if (!info) return "[视频号]";
  const body = info.title || info.description || "";
  const author = info.nickname || "";
  const duration = info.duration ? `（${info.duration}秒）` : "";
  if (author && body) return `[视频号] ${author}：${body}${duration}`;
  return `[视频号] ${body || author}${duration}`.trim();
}

function parseEmojiInfo(content) {
  const source = extractXmlValue(content, "emojiitem") || content;
  return {
    md5:
      extractXmlValue(source, "md5") ||
      extractXmlAttribute(source, "emoji", "md5"),
    cdnUrl:
      extractXmlValue(source, "cdnurlstring") ||
      extractXmlAttribute(source, "emoji", "cdnurl"),
    encryptedUrl:
      extractXmlValue(source, "encrypturlstring") ||
      extractXmlAttribute(source, "emoji", "encrypturl"),
    aesKey:
      extractXmlValue(source, "aeskey") ||
      extractXmlAttribute(source, "emoji", "aeskey"),
    externalUrl:
      extractXmlValue(source, "externurl") ||
      extractXmlAttribute(source, "emoji", "externurl"),
  };
}

function parseQuote(content) {
  const normalized = decodeHtmlEntities(content);
  const match = /<refermsg>([\s\S]*?)<\/refermsg>/i.exec(normalized);
  if (!match) return null;
  const xml = match[0];
  const type = extractXmlValue(xml, "type");
  const rawContent = extractXmlValue(xml, "content");
  let rendered = rawContent;
  if (type === "1") rendered = stripSenderPrefix(rawContent).trim();
  else if (type === "3") rendered = "[image]";
  else if (type === "34") rendered = "[语音]";
  else if (type === "43") rendered = "[视频]";
  else if (type === "47") rendered = "[动画表情]";
  else if (type === "42") rendered = "[名片]";
  else if (type === "48") rendered = "[位置]";
  else if (type === "49") rendered = extractXmlValue(decodeHtmlEntities(rawContent), "title") || "[链接]";
  else rendered = rendered && !rendered.includes("wxid_") ? rendered : "[消息]";

  const rawid =
    extractXmlValue(xml, "svrid") ||
    extractXmlValue(xml, "newmsgid") ||
    extractXmlValue(xml, "msgid");
  const senderWxid =
    extractXmlValue(xml, "chatusr") ||
    extractXmlValue(xml, "fromusr") ||
    extractXmlValue(xml, "fromusername");
  const sender = extractXmlValue(xml, "displayname") || senderWxid;
  const createTime = Number(extractXmlValue(xml, "createtime") || 0);
  return {
    replyToMessageId: rawid,
    quote: {
      platformMessageId: rawid,
      wechatType: Number(type || 0),
      content: cleanUtf16(rendered).slice(0, 2000),
      accountName: sender,
      senderWxid,
      targetCreateTime: Number.isFinite(createTime) && createTime > 0 ? createTime : undefined,
    },
  };
}

function extractTopLevelXmlElements(source, tagName) {
  const pattern = new RegExp(`<(/?)${tagName}\\b([^>]*)>`, "gi");
  const result = [];
  let depth = 0;
  let openEnd = -1;
  let openStart = -1;
  let openAttrs = "";
  let match;
  while ((match = pattern.exec(source || "")) !== null) {
    const closing = match[1] === "/";
    const selfClosing = !closing && /\/\s*>$/.test(match[0]);
    if (!closing) {
      if (depth === 0) {
        openStart = match.index;
        openEnd = pattern.lastIndex;
        openAttrs = match[2] || "";
      }
      if (!selfClosing) depth += 1;
      continue;
    }
    if (depth <= 0) continue;
    depth -= 1;
    if (depth === 0 && openEnd >= 0 && openStart >= 0) {
      result.push({ attrs: openAttrs, inner: source.slice(openEnd, match.index) });
      openEnd = -1;
      openStart = -1;
      openAttrs = "";
    }
  }
  return result;
}

function parseForwardDataItem(itemXml, attrs, depth = 0) {
  if (depth > 4) return null;
  const datatype = Number(/datatype\s*=\s*["']?(\d+)/i.exec(attrs || "")?.[1] || extractXmlValue(itemXml, "datatype") || 0);
  const item = {
    datatype,
    dataid: cleanUtf16(/dataid\s*=\s*["']([^"']*)/i.exec(attrs || "")?.[1] || ""),
    datasourceid: cleanUtf16(/datasourceid\s*=\s*["']([^"']*)/i.exec(attrs || "")?.[1] || ""),
    sourcename: cleanUtf16(extractXmlValue(itemXml, "sourcename")),
    // 微信合并记录通常只保存名称和头像；该字段仅保留 XML 中可能存在的
    // 原始账号候选，是否能作为真 ID 由联系人索引进一步校验。
    sourceUsername: cleanUtf16(extractXmlValue(itemXml, "sourceusername")),
    sourcetime: extractXmlValue(itemXml, "sourcetime"),
    sourceheadurl: extractXmlValue(itemXml, "sourceheadurl"),
    datadesc: cleanUtf16(
      extractXmlValue(itemXml, "datadesc") || extractXmlValue(itemXml, "content"),
    ),
    datatitle: cleanUtf16(extractXmlValue(itemXml, "datatitle")),
    fileext: extractXmlValue(itemXml, "fileext"),
    datasize: Number(extractXmlValue(itemXml, "datasize") || 0),
    messageuuid: extractXmlValue(itemXml, "messageuuid"),
    fromnewmsgid: extractXmlValue(itemXml, "fromnewmsgid"),
    srcMsgLocalid: Number(extractXmlValue(itemXml, "srcMsgLocalid") || 0),
    srcMsgCreateTime: Number(extractXmlValue(itemXml, "srcMsgCreateTime") || 0),
    dataurl: cleanUtf16(extractXmlValue(itemXml, "dataurl")),
    datacdnurl:
      extractXmlValue(itemXml, "cdndataurl") ||
      extractXmlValue(itemXml, "datacdnurl"),
    cdndatakey: extractXmlValue(itemXml, "cdndatakey"),
    datathumburl:
      extractXmlValue(itemXml, "datathumburl") ||
      extractXmlValue(itemXml, "thumburl") ||
      extractXmlValue(itemXml, "cdnthumburl"),
    cdnthumbkey: extractXmlValue(itemXml, "cdnthumbkey"),
    md5: extractXmlValue(itemXml, "md5"),
    fullmd5: extractXmlValue(itemXml, "fullmd5"),
    thumbfullmd5: extractXmlValue(itemXml, "thumbfullmd5"),
    imgwidth: Number(extractXmlValue(itemXml, "imgwidth") || extractXmlValue(itemXml, "width") || 0),
    imgheight: Number(extractXmlValue(itemXml, "imgheight") || extractXmlValue(itemXml, "height") || 0),
  };
  if (datatype === 22 || itemXml.includes("<finderFeed")) {
    item.finder = parseFinderInfo(itemXml);
  }
  if (datatype === 37 || datatype === 47 || itemXml.includes("<emojiitem")) {
    item.emoji = parseEmojiInfo(itemXml);
  }
  const nested = extractXmlValue(itemXml, "recordxml");
  if (datatype === 17 && nested) item.chatRecordList = parseForwardContainer(nested, depth + 1);
  return Object.values(item).some(Boolean) ? item : null;
}

function parseForwardContainer(container, depth = 0) {
  if (depth > 4) return [];
  const sources = [String(container || "")];
  const decoded = decodeHtmlEntities(container);
  if (decoded !== sources[0]) sources.push(decoded);
  for (const match of String(container || "").matchAll(/<!\[CDATA\[([\s\S]*?)\]\]>/g)) {
    if (match[1]) sources.push(match[1], decodeHtmlEntities(match[1]));
  }
  const items = [];
  const seen = new Set();
  for (const source of sources) {
    for (const element of extractTopLevelXmlElements(source, "dataitem")) {
      const item = parseForwardDataItem(element.inner, element.attrs, depth);
      if (!item) continue;
      const key = `${item.datatype}|${item.sourcename}|${item.sourcetime}|${item.datadesc}|${item.datatitle}|${item.messageuuid}`;
      if (!seen.has(key)) {
        seen.add(key);
        items.push(item);
      }
      if (items.length >= 200) return items;
    }
  }
  return items;
}

function parseForwardChatRecordList(content) {
  const normalized = decodeHtmlEntities(content);
  if (!normalized.includes("<recorditem") && !normalized.includes("<dataitem")) return [];
  const result = [];
  const seen = new Set();
  const records = [...normalized.matchAll(/<recorditem>([\s\S]*?)<\/recorditem>/gi)];
  const containers = records.length ? records.map((match) => match[1]) : [normalized];
  for (const container of containers) {
    for (const item of parseForwardContainer(container)) {
      const key = `${item.datatype}|${item.sourcename}|${item.sourcetime}|${item.datadesc}|${item.datatitle}|${item.messageuuid}`;
      if (!seen.has(key)) {
        seen.add(key);
        result.push(item);
      }
      if (result.length >= 200) return result;
    }
  }
  return result;
}

function forwardItemLabel(item) {
  const title = String(item.datatitle || "").trim();
  const description = String(item.datadesc || "").trim();
  const url = String(item.dataurl || "").trim();
  const linkText = [title || description, url].filter(Boolean).join(" ");
  const labels = {
    1: description || title || "[文本]",
    2: "[图片]",
    3: "[图片]",
    4: "[视频]",
    5: `[链接] ${linkText}`.trim(),
    6: title ? `[文件] ${title}` : "[文件]",
    8: title ? `[文件] ${title}` : "[文件]",
    17: title ? `[聊天记录] ${title}` : "[聊天记录]",
    19: title ? `[小程序] ${title}` : description || "[特殊消息]",
    22: renderFinderInfo(item.finder) || (title ? `[视频号] ${title}` : "[视频号]"),
    23: title ? `[直播] ${title}` : "[直播]",
    34: title ? `[语音] ${title}` : "[语音]",
    37: description || "[动画表情]",
    43: "[视频]",
    47: "[动画表情]",
    49: title ? `[文件] ${title}` : "[文件]",
  };
  return labels[item.datatype] || description || title || "[消息]";
}

function renderForwardChatRecord(title, items, depth = 0) {
  const lines = [`[聊天记录] ${title || "聊天记录"}`];
  for (const item of items.slice(0, 200)) {
    const sender = item.sourcename || "未知发送者";
    const time = item.sourcetime ? ` ${item.sourcetime}` : "";
    lines.push(`${sender}${time}: ${forwardItemLabel(item).slice(0, 2000)}`);
    if (depth < 3 && Array.isArray(item.chatRecordList) && item.chatRecordList.length) {
      const nested = renderForwardChatRecord(item.datatitle || "嵌套聊天记录", item.chatRecordList, depth + 1)
        .split("\n")
        .map((line) => `  ${line}`);
      lines.push(...nested);
    }
    if (lines.join("\n").length >= 30000) break;
  }
  return lines.join("\n").slice(0, 30000);
}

function parseSystemMessage(content) {
  const normalized = cleanUtf16(decodeHtmlEntities(content));
  const readable =
    extractXmlValue(normalized, "plain") ||
    extractXmlValue(normalized, "text") ||
    extractXmlValue(normalized, "replacemsg");
  if (readable) return stripSenderPrefix(readable).replace(/\s+/g, " ").trim();
  return stripSenderPrefix(normalized.replace(/<[^>]+>/g, " "))
    .replace(/\s+/g, " ")
    .trim() || "微信系统消息";
}

function parsePatMessage(content) {
  const title = extractXmlValue(decodeHtmlEntities(content), "title");
  return title || stripSenderPrefix(decodeHtmlEntities(content)).replace(/<[^>]+>/g, " ").replace(/\s+/g, " ").trim() || "拍一拍";
}

function parsePatInfo(content) {
  const normalized = decodeHtmlEntities(content);
  return {
    fromWxid: extractXmlValue(normalized, "fromusername"),
    chatWxid: extractXmlValue(normalized, "chatusername"),
    targetWxid: extractXmlValue(normalized, "pattedusername"),
  };
}

function parseLocationInfo(content) {
  const label = cleanUtf16(extractXmlAttribute(content, "location", "label"));
  const poiname = cleanUtf16(extractXmlAttribute(content, "location", "poiname"));
  const latitude = extractXmlAttribute(content, "location", "x");
  const longitude = extractXmlAttribute(content, "location", "y");
  const scale = extractXmlAttribute(content, "location", "scale");
  const details = [poiname || label];
  if (label && label !== poiname) details.push(label);
  if (latitude && longitude) details.push(`${latitude},${longitude}`);
  return {
    label,
    poiname,
    latitude,
    longitude,
    scale,
    display: `[位置] ${details.filter(Boolean).join(" | ")}`.trim(),
  };
}

function parseVideoInfo(content) {
  const duration = Number(extractXmlAttribute(content, "videomsg", "playlength") || 0);
  const size = Number(extractXmlAttribute(content, "videomsg", "length") || 0);
  const details = [];
  if (Number.isFinite(duration) && duration > 0) details.push(`时长: ${duration}秒`);
  if (Number.isFinite(size) && size > 0) details.push(`大小: ${size}字节`);
  return {
    duration: Number.isFinite(duration) && duration > 0 ? duration : 0,
    size: Number.isFinite(size) && size > 0 ? size : 0,
    display: details.length ? `[视频] ${details.join("，")}` : "[视频]",
  };
}

function parseContactCard(content) {
  const username =
    extractXmlAttribute(content, "msg", "username") ||
    extractXmlValue(content, "username");
  const nickname =
    extractXmlAttribute(content, "msg", "nickname") ||
    extractXmlValue(content, "nickname");
  return {
    user_id: username,
    nickname,
    alias: extractXmlAttribute(content, "msg", "alias") || extractXmlValue(content, "alias"),
    province: extractXmlAttribute(content, "msg", "province"),
    city: extractXmlAttribute(content, "msg", "city"),
    sex: Number(extractXmlAttribute(content, "msg", "sex") || 0),
  };
}

function parsePaymentInfo(content, kind) {
  return {
    kind,
    title: extractXmlValue(content, "title"),
    description: extractXmlValue(content, "des"),
    transaction_id: extractXmlValue(content, "transcationid") || extractXmlValue(content, "transactionid"),
    transfer_id: extractXmlValue(content, "transferid"),
    fee_description: extractXmlValue(content, "feedesc"),
    total_fee: Number(extractXmlValue(content, "total_fee") || 0),
    fee_type: extractXmlValue(content, "fee_type"),
    pay_memo: extractXmlValue(content, "pay_memo"),
    native_url: extractXmlValue(content, "nativeurl"),
  };
}

function isRecallMessage(content) {
  return /<(?:revokemsg|sysmsg\b[^>]*type=["']revokemsg["'])/i.test(content || "");
}

function parseRecallInfo(content) {
  return {
    recalled_message_id:
      extractXmlValue(content, "newmsgid") ||
      extractXmlValue(content, "msgid"),
    text: parseSystemMessage(content),
  };
}

function parseAppMessage(content) {
  const type = directAppMessageType(content);
  const title = extractXmlValue(content, "title");
  const description = cleanUtf16(
    extractXmlValue(content, "des") || extractXmlValue(content, "description"),
  );
  const finder = parseFinderInfo(content);
  if (type === "51") {
    return {
      kind: "video_channel",
      display: renderFinderInfo(finder),
      finder,
    };
  }
  if (type === "6") {
    const fileName = title || extractXmlValue(content, "filename");
    return {
      kind: "file",
      display: fileName ? `[文件] ${fileName}` : "[文件]",
      fileName,
      fileSize: Number(extractXmlValue(content, "totallen") || extractXmlValue(content, "filesize") || 0),
      fileMd5: extractXmlValue(content, "md5") || extractXmlValue(content, "filemd5"),
    };
  }
  if (type === "19") {
    const items = parseForwardChatRecordList(content);
    return {
      kind: "chat_record",
      display: renderForwardChatRecord(title || "聊天记录", items),
      chatRecordTitle: title || "聊天记录",
      chatRecordList: items,
    };
  }
  if (type === "57") return { kind: "reply", display: title || "[引用消息]" };
  if (type === "5" || type === "49") {
    const url = extractXmlValue(content, "url");
    const details = [title, description, url].filter(Boolean);
    return {
      kind: "link",
      display: `[链接] ${details.join(" | ")}`.trim(),
      title,
      description,
      url,
    };
  }
  if (type === "87") {
    const announcement = extractXmlValue(content, "textannouncement") || title || description;
    return { kind: "system", sub_type: "announcement", display: `[群公告] ${announcement || ""}`.trim(), title, description };
  }
  if (type === "3") {
    const url = extractXmlValue(content, "musicurl") || extractXmlValue(content, "url");
    const details = [title, description, url].filter(Boolean);
    return { kind: "system", sub_type: "music", display: details.length ? `[音乐] ${details.join(" | ")}` : "[音乐]", title, description, url };
  }
  if (type === "33" || type === "36") {
    const pagePath = extractXmlValue(content, "pagepath") || extractXmlValue(content, "url");
    const appId = extractXmlValue(content, "weappinfo_username") || extractXmlValue(content, "appid");
    const details = [title, description, pagePath].filter(Boolean);
    return {
      kind: "mini_program",
      display: details.length ? `[小程序] ${details.join(" | ")}` : "[小程序]",
      title,
      description,
      pagePath,
      appId,
    };
  }
  if (type === "2000") {
    const transfer = parsePaymentInfo(content, "transfer");
    return {
      ...transfer,
      display: `[转账] ${transfer.fee_description || title || description || ""}`.trim(),
    };
  }
  if (/hongbao|red.?packet|redenvelope/i.test(content)) {
    const redPacket = parsePaymentInfo(content, "red_packet");
    return {
      ...redPacket,
      display: `[红包] ${title || description || ""}`.trim(),
    };
  }
  return { kind: "system", display: title || description || "[系统消息]", title, description };
}

function parseMessage(row) {
  const localType = Number(row.local_type || 0);
  const rawContent = decodeMessageContent(row.message_content, row.compress_content);
  const content = cleanUtf16(decodeHtmlEntities(rawContent));
  const quote = parseQuote(content);
  let display = "";
  let messageType = "text";
  let fileName = "";
  let app = null;
  let locationInfo = null;
  let videoInfo = null;
  let contactCardInfo = null;
  let noticeInfo = null;
  const mentionUserIds = extractMentionUserIds(content);

  if (localType === 1) display = stripSenderPrefix(content).trim();
  else if (localType === 3) {
    display = "[图片]";
    messageType = "image";
  } else if (localType === 34) {
    display = "[语音消息]";
    messageType = "voice";
  } else if (localType === 43) {
    videoInfo = parseVideoInfo(content);
    display = videoInfo.display;
    messageType = "video";
  }
  else if (localType === 47) {
    display = "[动画表情]";
    messageType = "emoji";
  }
  else if (localType === 48) {
    locationInfo = parseLocationInfo(content);
    display = locationInfo.display;
    messageType = "location";
  }
  else if (localType === 42) {
    contactCardInfo = parseContactCard(content);
    display = `[名片] ${contactCardInfo.nickname || contactCardInfo.user_id || "未知联系人"}`;
    messageType = "contact_card";
  }
  else if (localType === 10000 || localType === 10002) {
    if (isRecallMessage(content)) {
      noticeInfo = parseRecallInfo(content);
      display = noticeInfo.text;
      messageType = "recall";
    } else {
      display = parseSystemMessage(content);
      messageType = "system";
    }
  }
  else if (localType === 266287972401) {
    display = parsePatMessage(content);
    messageType = "pat";
  }
  else if (localType === 49 || content.includes("<appmsg")) {
    app = parseAppMessage(content);
    app.app_type = directAppMessageType(content);
    display = app.display;
    messageType = app.kind;
    if (app.kind === "file") {
      messageType = "file";
      fileName = app.fileName || "";
    }
  } else if (localType === 244813135921) {
    display = extractXmlValue(content, "title") || "[引用消息]";
    messageType = "reply";
  }
  else if (localType === 81604378673) {
    app = parseAppMessage(content);
    app.app_type = directAppMessageType(content);
    display = app.display;
    messageType = "chat_record";
  } else display = stripSenderPrefix(content).trim() || TYPE_LABELS.get(localType) || "[消息]";

  if (quote) messageType = "reply";

  return {
    localType,
    rawContent,
    display,
    messageType,
    fileName,
    quote,
    app,
    locationInfo,
    videoInfo,
    contactCardInfo,
    noticeInfo,
    patInfo: localType === 266287972401 ? parsePatInfo(content) : null,
    imageInfo: localType === 3 ? parseImageInfo(content) : null,
    imageDatName: localType === 3 ? parseImageDatNameFromRow(row) : "",
    emojiInfo: localType === 47 ? parseEmojiInfo(content) : null,
    mentionUserIds,
  };
}

function extractMentionUserIds(content) {
  const result = new Set();
  const source = String(content || "")
    .replace(/<refermsg\b[^>]*>[\s\S]*?<\/refermsg>/gi, "")
    .replace(/<recordxml\b[^>]*>[\s\S]*?<\/recordxml>/gi, "");
  const add = (value) => {
    const unwrapped = String(value || "")
      .replace(/<!\[CDATA\[/gi, "")
      .replace(/\]\]>/g, "");
    for (const token of unwrapped.split(/[;,|\s]+/)) {
      const normalized = token.trim();
      if (/^(?:wxid_[^,;|\s]+|[^,;|\s]+@chatroom)$/i.test(normalized)) result.add(normalized);
    }
  };
  for (const match of source.matchAll(/<atuserlist[^>]*>([\s\S]*?)<\/atuserlist>/gi)) add(match[1]);
  for (const match of source.matchAll(/\"atuserlist\"\s*:\s*\"([^\"]*)\"/gi)) add(match[1]);
  return [...result];
}

module.exports = {
  decodeMessageContent,
  extractSenderUsernameFromContent,
  extractXmlAttribute,
  extractXmlValue,
  parseForwardChatRecordList,
  parseImageDatNameFromRow,
  parseMessage,
  parsePatInfo,
  extractMentionUserIds,
  stripSenderPrefix,
};
