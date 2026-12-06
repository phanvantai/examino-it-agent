/**
 * Examino IT Agent — bot Zalo (tai + miệng)
 *
 * - Đăng nhập Zalo bằng tài khoản phụ: lần đầu quét QR (qr.png), các lần sau
 *   tự đăng nhập lại bằng phiên đã lưu ở credentials.json.
 * - Chỉ ghi nhận tin nhắn trong các group ở config.json > allowedGroupIds.
 * - Mọi tin nhắn text đều ghi vào data/messages.jsonl kèm rawData (để trích
 *   dẫn khi trả lời) và keywordHint (gợi ý từ khóa, chỉ để tham khảo).
 * - Bot không tự quyết định nội dung. Bộ não là DeepSeek Flash (brain/
 *   classify.py): định kỳ đọc log, phân loại yêu cầu theo ngữ cảnh hội thoại,
 *   rồi ghi câu trả lời vào data/outbox.jsonl; tiến trình này canh outbox mỗi
 *   5 giây và gửi thay (kèm trích dẫn).
 * - Kết quả gửi ghi vào data/sent.jsonl.
 */
import { Zalo, ThreadType } from "zca-js";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const ROOT = path.dirname(path.dirname(fileURLToPath(import.meta.url)));
const CONFIG_PATH = path.join(ROOT, "config.json");
const CREDENTIALS_PATH = path.join(ROOT, "credentials.json");
const QR_PATH = path.join(ROOT, "qr.png");
const DATA_DIR = path.join(ROOT, "data");
const LOG_PATH = path.join(DATA_DIR, "messages.jsonl");
const OUTBOX_PATH = path.join(DATA_DIR, "outbox.jsonl");
const OUTBOX_STATE_PATH = path.join(DATA_DIR, "outbox.state.json");
const SENT_PATH = path.join(DATA_DIR, "sent.jsonl");

const config = JSON.parse(fs.readFileSync(CONFIG_PATH, "utf-8"));
fs.mkdirSync(DATA_DIR, { recursive: true });

function keywordHint(content) {
  if (!content) return false;
  const text = content.toLowerCase();
  if (text.includes("?")) return true;
  return (config.requestKeywords ?? []).some((kw) => text.includes(kw));
}

function appendJsonl(file, record) {
  fs.appendFileSync(file, JSON.stringify(record) + "\n", "utf-8");
}

async function login() {
  const zalo = new Zalo({ selfListen: false, logging: true });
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
    // Danh sách rỗng = không nghe group nào. Bot hỗ trợ chỉ được nghe
    // đúng các group Tai đã cho phép — không bao giờ mặc định nghe tất cả.
    const allowed = config.allowedGroupIds.map(String).includes(groupId);
    if (!allowed) return;

    const content =
      typeof message.data?.content === "string" ? message.data.content : "";
    const record = {
      time: new Date().toISOString(),
      groupId,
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
    try {
      const payload = { msg: entry.msg };
      if (entry.quoteData) payload.quote = entry.quoteData;
      await api.sendMessage(payload, entry.groupId, ThreadType.Group);
      appendJsonl(SENT_PATH, {
        time: new Date().toISOString(),
        groupId: entry.groupId,
        msg: entry.msg,
        status: "sent",
      });
      console.log(`[outbox] Đã gửi trả lời vào group ${entry.groupId}: ${String(entry.msg).slice(0, 60)}`);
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
console.log("[ready] Đang lắng nghe tin nhắn group...");
