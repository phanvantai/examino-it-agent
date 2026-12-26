/**
 * Examino IT Agent — bot Zalo (tai + miệng)
 *
 * - Đăng nhập Zalo bằng tài khoản phụ: lần đầu quét QR (qr.png), các lần sau
 *   tự đăng nhập lại bằng phiên đã lưu ở credentials.json.
 * - Chỉ ghi nhận tin nhắn trong các group đã đăng ký ở config/centers.json
 *   (trung tâm enabled + có zaloGroupId). File này là registry dùng chung:
 *   thêm trung tâm = thêm một entry; thông tin đăng nhập Examino của từng
 *   trung tâm nằm riêng ở .secrets/centers.env (không vào git).
 * - Mọi tin nhắn text đều ghi vào data/messages.jsonl kèm rawData (để trích
 *   dẫn khi trả lời) và keywordHint (gợi ý từ khóa, chỉ để tham khảo).
 * - Bot không tự quyết định nội dung. Bộ não là DeepSeek Flash (brain/
 *   classify.py): định kỳ đọc log, phân loại yêu cầu theo ngữ cảnh hội thoại,
 *   rồi ghi câu trả lời vào data/outbox.jsonl; tiến trình này canh outbox mỗi
 *   5 giây và gửi thay (kèm trích dẫn).
 * - Kết quả gửi ghi vào data/sent.jsonl.
 */
import { Zalo, ThreadType, Reactions } from "zca-js";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const ROOT = path.dirname(path.dirname(fileURLToPath(import.meta.url)));
const CONFIG_PATH = path.join(ROOT, "config.json");
const CENTERS_PATH = path.join(ROOT, "config", "centers.json");
const CREDENTIALS_PATH = path.join(ROOT, "credentials.json");
const QR_PATH = path.join(ROOT, "qr.png");
const DATA_DIR = path.join(ROOT, "data");
const LOG_PATH = path.join(DATA_DIR, "messages.jsonl");
const OUTBOX_PATH = path.join(DATA_DIR, "outbox.jsonl");
const OUTBOX_STATE_PATH = path.join(DATA_DIR, "outbox.state.json");
const SENT_PATH = path.join(DATA_DIR, "sent.jsonl");

const config = JSON.parse(fs.readFileSync(CONFIG_PATH, "utf-8"));
fs.mkdirSync(DATA_DIR, { recursive: true });

/**
 * Đọc registry trung tâm và trả về Map groupId -> slug của các trung tâm
 * đang enabled. Đọc lại mỗi tin nhắn để thêm/bớt trung tâm không cần
 * restart bot. File lỗi hoặc thiếu = Map rỗng = không nghe group nào.
 */
function loadCenterGroups() {
  try {
    const registry = JSON.parse(fs.readFileSync(CENTERS_PATH, "utf-8"));
    const map = new Map();
    for (const center of registry.centers ?? []) {
      if (center.enabled && center.zaloGroupId) {
        map.set(String(center.zaloGroupId), center.slug);
      }
    }
    return map;
  } catch {
    return new Map();
  }
}

function keywordHint(content) {
  if (!content) return false;
  const text = content.toLowerCase();
  if (text.includes("?")) return true;
  return (config.requestKeywords ?? []).some((kw) => text.includes(kw));
}

function appendJsonl(file, record) {
  fs.appendFileSync(file, JSON.stringify(record) + "\n", "utf-8");
}

/**
 * zca-js needs image dimensions for image uploads (avatar change).
 * Minimal PNG/JPEG header reader — no extra dependency.
 */
async function imageMetadataGetter(filePath) {
  try {
    const buf = fs.readFileSync(filePath);
    const size = buf.length;
    // PNG: IHDR width/height at bytes 16..24
    if (buf.length > 24 && buf.readUInt32BE(0) === 0x89504e47) {
      return { width: buf.readUInt32BE(16), height: buf.readUInt32BE(20), size };
    }
    // JPEG: scan for SOF0/SOF2 markers
    if (buf.length > 4 && buf[0] === 0xff && buf[1] === 0xd8) {
      let offset = 2;
      while (offset + 9 < buf.length) {
        if (buf[offset] !== 0xff) break;
        const marker = buf[offset + 1];
        const length = buf.readUInt16BE(offset + 2);
        if (marker === 0xc0 || marker === 0xc2) {
          return {
            height: buf.readUInt16BE(offset + 5),
            width: buf.readUInt16BE(offset + 7),
            size,
          };
        }
        offset += 2 + length;
      }
    }
    return null;
  } catch {
    return null;
  }
}

async function login() {
  const zalo = new Zalo({ selfListen: false, logging: true, imageMetadataGetter });
  if (fs.existsSync(CREDENTIALS_PATH)) {
    console.log("[login] Dùng phiên đăng nhập đã lưu...");
    const credentials = JSON.parse(fs.readFileSync(CREDENTIALS_PATH, "utf-8"));
    return zalo.login(credentials);
  }
  console.log(`[login] Chưa có phiên lưu. Quét QR tại file: ${QR_PATH}`);
  const api = await zalo.loginQR({ qrPath: QR_PATH });
  const ctx = api.getContext();
  fs.writeFileSync(
    CREDENTIALS_PATH,
    JSON.stringify({ imei: ctx.imei, cookie: ctx.cookie, userAgent: ctx.userAgent }, null, 2),
    "utf-8"
  );
  console.log("[login] Đã lưu phiên đăng nhập vào credentials.json");
  return api;
}

const api = await login();
const me = await api.fetchAccountInfo();
console.log(`[login] Đang chạy với tài khoản: ${me?.profile?.displayName ?? "(không rõ tên)"}`);
console.log("[mode] bot chỉ nghe + gửi thay; bộ não DeepSeek Flash quyết định nội dung qua outbox.");

api.listener.on("message", (message) => {
  try {
    if (message.isSelf) return;
    if (message.type !== ThreadType.Group) return;

    const groupId = String(message.threadId);
    // Chỉ nghe group của trung tâm đã đăng ký trong config/centers.json.
    // Không có entry khớp = bỏ qua — không bao giờ mặc định nghe tất cả.
    const centerSlug = loadCenterGroups().get(groupId);
    if (!centerSlug) return;

    const content =
      typeof message.data?.content === "string" ? message.data.content : "";
    const record = {
      time: new Date().toISOString(),
      groupId,
      center: centerSlug,
      senderId: String(message.data?.uidFrom ?? ""),
      senderName: message.data?.dName ?? "",
      content,
      keywordHint: keywordHint(content),
      rawData: message.data ?? null,
    };
    appendJsonl(LOG_PATH, record);
    console.log(
      `[msg] group=${groupId} from=${record.senderName} hint=${record.keywordHint} :: ${content.slice(0, 80)}`
    );
  } catch (err) {
    console.error("[error] Ghi log tin nhắn thất bại:", err);
  }
});

api.listener.on("closed", () => console.log("[listener] Bị đóng kết nối."));
api.listener.on("disconnected", () => console.log("[listener] Mất kết nối."));

/** Canh outbox: Phoenix ghi câu trả lời vào đây, bot gửi thay kèm trích dẫn. */
function readOutboxState() {
  try {
    return JSON.parse(fs.readFileSync(OUTBOX_STATE_PATH, "utf-8"));
  } catch {
    return { processed: 0 };
  }
}

/**
 * Quiet hours (Tai chốt 2026-12-13): không gửi tin nhắn từ 22:00 đến
 * 07:00 giờ Việt Nam. Tin xếp hàng trong outbox và gửi sau 07:00 theo
 * đúng thứ tự; bộ não vẫn phân loại/soạn nháp bình thường trong đêm.
 * Chỉ entry có "force": true mới gửi xuyên giờ yên — dành cho tin
 * Phoenix soạn được Tai duyệt gấp. Hành động tài khoản (đổi avatar)
 * không phải tin nhắn nên không bị giữ.
 */
function inQuietHours(now = new Date()) {
  const hour = Number(
    new Intl.DateTimeFormat("en-GB", {
      timeZone: "Asia/Ho_Chi_Minh",
      hour: "2-digit",
      hour12: false,
    }).format(now)
  );
  return hour >= 22 || hour < 7;
}

let quietHoldLogged = false;

/**
 * Message-size rule (Tai chốt 2026-12-26): one group message stays
 * short and human-like; longer text goes out as several small
 * messages (paragraphs first, then sentences), with a short pause
 * between them. The brain already splits via brain/messaging.py;
 * this is the safety net for manually queued outbox entries.
 */
const MAX_MESSAGE_CHARS = 320;
const CHUNK_DELAY_MS = 1200;

function splitMessage(text, limit = MAX_MESSAGE_CHARS) {
  const chunks = [];
  for (const raw of String(text ?? "").split(/\n\s*\n/)) {
    const paragraph = raw.replace(/\s+/g, " ").trim();
    if (!paragraph) continue;
    if (paragraph.length <= limit) {
      chunks.push(paragraph);
      continue;
    }
    let current = "";
    for (const sentence of paragraph.split(/(?<=[.!?…])\s+/)) {
      let piece = sentence;
      while (piece.length > limit) {
        if (current) { chunks.push(current); current = ""; }
        let cut = piece.slice(0, limit).lastIndexOf(" ");
        if (cut <= 0) cut = limit;
        chunks.push(piece.slice(0, cut).trim());
        piece = piece.slice(cut).trim();
      }
      if (!piece) continue;
      if (current && current.length + 1 + piece.length > limit) {
        chunks.push(current);
        current = piece;
      } else {
        current = current ? `${current} ${piece}` : piece;
      }
    }
    if (current) chunks.push(current);
  }
  return chunks.length ? chunks : [""];
}

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

async function processOutbox() {
  if (!fs.existsSync(OUTBOX_PATH)) return;
  const lines = fs
    .readFileSync(OUTBOX_PATH, "utf-8")
    .split("\n")
    .filter((l) => l.trim().length > 0);
  const state = readOutboxState();
  for (let i = state.processed; i < lines.length; i++) {
    let entry;
    try {
      entry = JSON.parse(lines[i]);
    } catch {
      console.error(`[outbox] Dòng ${i} không phải JSON hợp lệ, bỏ qua.`);
      state.processed = i + 1;
      continue;
    }
    // Quiet hours: hold messages until 07:00, keep queue order.
    if (entry.action !== "change_avatar" && !entry.force && inQuietHours()) {
      if (!quietHoldLogged) {
        console.log("[outbox] Giờ yên 22:00–07:00: giữ tin nhắn, gửi sau 07:00.");
        quietHoldLogged = true;
      }
      break;
    }
    quietHoldLogged = false;
    try {
      // Account actions handled by the running bot itself (a second
      // login would kick this listener). Tai asked for avatar change
      // 2026-12-11; queue {"action":"change_avatar","path":"/abs/icon.png"}.
      if (entry.action === "change_avatar") {
        await api.changeAccountAvatar(entry.path);
        appendJsonl(SENT_PATH, {
          time: new Date().toISOString(),
          action: "change_avatar",
          path: entry.path,
          status: "sent",
        });
        console.log(`[outbox] Đã đổi avatar tài khoản: ${entry.path}`);
        state.processed = i + 1;
        fs.writeFileSync(OUTBOX_STATE_PATH, JSON.stringify(state), "utf-8");
        continue;
      }
      // Heart reaction instead of a reply (Tai chốt 2026-12-26):
      // when a requester declines a pending action, the bot reacts
      // to their message — human acknowledgement without another
      // text. Queue {"action":"react","icon":"/-heart","groupId":..,
      // "msgId":..,"cliMsgId":..}.
      if (entry.action === "react") {
        await api.addReaction(entry.icon || Reactions.HEART, {
          data: { msgId: entry.msgId, cliMsgId: entry.cliMsgId },
          threadId: entry.groupId,
          type: ThreadType.Group,
        });
        appendJsonl(SENT_PATH, {
          time: new Date().toISOString(),
          action: "react",
          groupId: entry.groupId,
          cliMsgId: entry.cliMsgId,
          status: "sent",
        });
        console.log(`[outbox] Đã thả tim tin ${entry.cliMsgId} trong group ${entry.groupId}`);
        state.processed = i + 1;
        fs.writeFileSync(OUTBOX_STATE_PATH, JSON.stringify(state), "utf-8");
        continue;
      }
      const chunks = splitMessage(entry.msg);
      for (let c = 0; c < chunks.length; c++) {
        if (c > 0) await sleep(CHUNK_DELAY_MS);
        const payload = { msg: chunks[c] };
        if (c === 0 && entry.quoteData) payload.quote = entry.quoteData;
        // Optional file attachments: absolute paths on this machine
        // (zca-js AttachmentSource accepts a path string). Used for
        // sending guide PDFs into a group (first: Quick Test guide
        // to BlueSky, 2026-12-11, Tai-approved content).
        if (c === 0 && Array.isArray(entry.attachments)
            && entry.attachments.length > 0) {
          payload.attachments = entry.attachments;
        }
        await api.sendMessage(payload, entry.groupId, ThreadType.Group);
        appendJsonl(SENT_PATH, {
          time: new Date().toISOString(),
          groupId: entry.groupId,
          msg: chunks[c],
          attachments: c === 0 ? entry.attachments || undefined : undefined,
          status: "sent",
        });
      }
      console.log(`[outbox] Đã gửi ${chunks.length} tin vào group ${entry.groupId}: ${String(entry.msg).slice(0, 60)}`);
    } catch (err) {
      appendJsonl(SENT_PATH, {
        time: new Date().toISOString(),
        groupId: entry.groupId,
        msg: entry.msg,
        status: "failed",
        error: String(err),
      });
      console.error(`[outbox] Gửi thất bại (dòng ${i}):`, err);
    }
    state.processed = i + 1;
    fs.writeFileSync(OUTBOX_STATE_PATH, JSON.stringify(state), "utf-8");
  }
}

setInterval(() => {
  processOutbox().catch((err) => console.error("[outbox] Lỗi vòng lặp:", err));
}, 5000);

api.listener.start();
const initialGroups = loadCenterGroups();
console.log(
  `[ready] Đang lắng nghe tin nhắn group... (${initialGroups.size} group đã đăng ký: ${
    [...initialGroups.values()].join(", ") || "chưa có"
  })`
);

