import PostalMime from "postal-mime";

const CODE_KEYWORDS =
  /验证码|校验码|动态码|安全码|认证码|确认码|临时码|一次性|验证|xác minh|xác nhận|xác thực|nhập mã|verification|verify|code|otp|passcode|security code|confirmation/i;
const DIGIT_CODE_RE = /(?<!\d)\d{4,8}(?!\d)/g;
const ALNUM_CODE_RE = /\b(?=[A-Z0-9]{6,10}\b)(?=[A-Z0-9]*[A-Z])(?=[A-Z0-9]*\d)[A-Z0-9]{6,10}\b/g;
const EMAIL_RE = /[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}/g;
const URL_RE = /https?:\/\/[^\s"'<>)\]]+/gi;
const VERIFY_URL_KEYWORDS =
  /verify|confirm|activate|validate|auth|token|magic|signin|sign-in|login|xac-minh|kich-hoat|reset|accept/i;
const IGNORE_URL_KEYWORDS =
  /unsubscribe|privacy|terms|support|help|facebook\.com|twitter\.com|x\.com|instagram\.com|linkedin\.com|youtube\.com|\.(?:png|jpg|jpeg|gif|svg|css|woff|ico)(?:\?|$)/i;

function stripHtml(value) {
  if (!value) return "";
  return value
    .replace(/<(script|style)[^>]*>[\s\S]*?<\/\1>/gi, " ")
    .replace(/<[^>]+>/g, " ")
    .replace(/&nbsp;/gi, " ")
    .replace(/&amp;/gi, "&")
    .replace(/&lt;/gi, "<")
    .replace(/&gt;/gi, ">")
    .replace(/&quot;/gi, '"');
}

function normalizeSpace(value) {
  return (value || "").replace(/\s+/g, " ").trim();
}

function extractVerificationCode(subject, body) {
  const text = normalizeSpace(`${subject || ""}\n${body || ""}`);
  if (!text) return "";

  const candidates = [];
  for (const [regex, baseScore] of [
    [DIGIT_CODE_RE, 50],
    [ALNUM_CODE_RE, 20],
  ]) {
    regex.lastIndex = 0;
    let match;
    while ((match = regex.exec(text)) !== null) {
      const code = match[0];
      const start = match.index;
      const end = start + code.length;
      const win = text.slice(Math.max(0, start - 80), Math.min(text.length, end + 80));
      if (!CODE_KEYWORDS.test(win)) continue;
      if (/^(?:19|20)\d{2}$/.test(code)) continue;
      let score = baseScore;
      if (code.length === 6) score += 20;
      if ([4, 5, 7, 8].includes(code.length)) score += 5;
      candidates.push([score, code]);
    }
  }

  if (!candidates.length) return "";
  candidates.sort((a, b) => b[0] - a[0]);
  return candidates[0][1];
}

function extractVerificationLink(bodyText, bodyHtml) {
  const source = `${bodyHtml || ""}\n${bodyText || ""}`;
  if (!source.trim()) return "";
  let bestScore = 0;
  let bestUrl = "";
  const seen = new Set();
  URL_RE.lastIndex = 0;
  let match;
  while ((match = URL_RE.exec(source)) !== null) {
    const raw = match[0].replace(/&amp;/g, "&").replace(/[.,;:]+$/, "");
    if (seen.has(raw) || IGNORE_URL_KEYWORDS.test(raw)) continue;
    seen.add(raw);
    if (!VERIFY_URL_KEYWORDS.test(raw)) continue;
    let score = 10;
    const lower = raw.toLowerCase();
    if (lower.includes("verify") || lower.includes("confirm")) score += 20;
    if (lower.includes("token=") || lower.includes("code=") || lower.includes("key=")) score += 15;
    if (raw.length > 40) score += 5;
    if (score > bestScore) {
      bestScore = score;
      bestUrl = raw;
    }
  }
  return bestUrl;
}

function collectRecipients(parsed, message) {
  const found = new Set();
  const addList = (list) => {
    if (!Array.isArray(list)) return;
    for (const item of list) {
      if (item && item.address) found.add(item.address.toLowerCase());
    }
  };
  addList(parsed.to);
  addList(parsed.cc);
  addList(parsed.bcc);

  const headerNames = [
    "to",
    "cc",
    "delivered-to",
    "x-original-to",
    "envelope-to",
    "apparently-to",
    "original-recipient",
    "resent-to",
  ];
  for (const h of parsed.headers || []) {
    if (headerNames.includes((h.key || "").toLowerCase())) {
      const matches = (h.value || "").match(EMAIL_RE) || [];
      for (const addr of matches) found.add(addr.toLowerCase());
    }
  }
  if (message.to) found.add(message.to.toLowerCase());
  return Array.from(found);
}

function detectHmeAddress(recipients, bodyText) {
  for (const addr of recipients) {
    if (addr.endsWith("@icloud.com")) return addr;
  }
  const bodyEmails = (bodyText || "").match(EMAIL_RE) || [];
  for (const raw of bodyEmails) {
    const addr = raw.toLowerCase();
    if (addr.endsWith("@icloud.com")) return addr;
  }
  return recipients[0] || "";
}

function json(data, status = 200) {
  return new Response(JSON.stringify(data), {
    status,
    headers: {
      "Content-Type": "application/json; charset=utf-8",
      "Access-Control-Allow-Origin": "*",
      "Access-Control-Allow-Headers": "Authorization, Content-Type",
      "Access-Control-Allow-Methods": "GET, DELETE, OPTIONS",
    },
  });
}

function isAuthorized(request, env) {
  const expected = (env.API_TOKEN || "").trim();
  if (!expected) return false;
  const auth = request.headers.get("Authorization") || "";
  const token = auth.startsWith("Bearer ") ? auth.slice(7).trim() : "";
  if (token.length !== expected.length) return false;
  let diff = 0;
  for (let i = 0; i < token.length; i++) {
    diff |= token.charCodeAt(i) ^ expected.charCodeAt(i);
  }
  return diff === 0;
}

export default {
  async email(message, env) {
    const rawBuffer = await new Response(message.raw).arrayBuffer();
    const parser = new PostalMime();
    const parsed = await parser.parse(rawBuffer);

    const subject = parsed.subject || "";
    const sender = (parsed.from && parsed.from.address) || message.from || "";
    const bodyHtml = parsed.html || "";
    const bodyText = (parsed.text && parsed.text.trim()) || stripHtml(bodyHtml).trim();
    const bodyPreview = normalizeSpace(bodyText).slice(0, 500);
    const recipients = collectRecipients(parsed, message);
    const hmeAddress = detectHmeAddress(recipients, bodyText);
    const code = extractVerificationCode(subject, bodyText);
    const verifyUrl = extractVerificationLink(bodyText, bodyHtml);
    const receivedAt = parsed.date
      ? new Date(parsed.date).toISOString()
      : new Date().toISOString();
    const createdAt = new Date().toISOString();
    const uid =
      parsed.messageId ||
      `cf-${Date.now()}-${Math.random().toString(36).slice(2, 10)}`;

    await env.DB.prepare(
      `INSERT OR IGNORE INTO messages
        (uid, sender, recipients, hme_address, subject, code, verify_url, body_preview, body_text, body_html, received_at, created_at)
       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)`
    )
      .bind(
        uid,
        sender,
        recipients.join(", "),
        hmeAddress,
        subject,
        code,
        verifyUrl,
        bodyPreview,
        bodyText,
        bodyHtml,
        receivedAt,
        createdAt
      )
      .run();

    // Auto-prune messages older than 30 days to keep D1 compact
    const cutoff = new Date(Date.now() - 30 * 24 * 60 * 60 * 1000).toISOString();
    await env.DB.prepare("DELETE FROM messages WHERE created_at < ?").bind(cutoff).run();
  },

  async fetch(request, env) {
    if (request.method === "OPTIONS") {
      return json({ ok: true });
    }

    const url = new URL(request.url);
    if (url.pathname === "/health") {
      return json({ ok: true, service: "hme-mail-worker" });
    }

    if (!isAuthorized(request, env)) {
      return json({ ok: false, error: "Unauthorized" }, 401);
    }

    if (request.method === "GET" && url.pathname === "/messages") {
      const hme = (url.searchParams.get("hme") || "").trim().toLowerCase();
      const onlyCodes = ["1", "true", "yes"].includes(
        (url.searchParams.get("only_codes") || "").toLowerCase()
      );
      const sinceId = parseInt(url.searchParams.get("since_id") || "0", 10) || 0;
      const limit = Math.max(
        1,
        Math.min(500, parseInt(url.searchParams.get("limit") || "100", 10) || 100)
      );

      const clauses = [];
      const binds = [];
      if (hme) {
        clauses.push("(LOWER(hme_address) = ? OR LOWER(recipients) LIKE ?)");
        binds.push(hme, `%${hme}%`);
      }
      if (onlyCodes) {
        clauses.push("code IS NOT NULL AND code != ''");
      }
      if (sinceId > 0) {
        clauses.push("id > ?");
        binds.push(sinceId);
      }

      const where = clauses.length ? `WHERE ${clauses.join(" AND ")}` : "";
      const order = sinceId > 0 ? "ORDER BY id ASC" : "ORDER BY id DESC";
      binds.push(limit);

      const { results } = await env.DB.prepare(
        `SELECT id, uid, sender, recipients, hme_address, subject, code, verify_url,
                body_preview, body_text, body_html, received_at, created_at
         FROM messages
         ${where}
         ${order}
         LIMIT ?`
      )
        .bind(...binds)
        .all();

      return json({ ok: true, count: results.length, messages: results });
    }

    if (request.method === "GET" && url.pathname === "/latest") {
      const hme = (url.searchParams.get("hme") || "").trim().toLowerCase();
      const onlyCode = ["1", "true", "yes"].includes(
        (
          url.searchParams.get("only_code") ||
          url.searchParams.get("only_codes") ||
          ""
        ).toLowerCase()
      );

      const clauses = [];
      const binds = [];
      if (hme) {
        clauses.push("(LOWER(hme_address) = ? OR LOWER(recipients) LIKE ?)");
        binds.push(hme, `%${hme}%`);
      }
      if (onlyCode) {
        clauses.push("code IS NOT NULL AND code != ''");
      }
      const where = clauses.length ? `WHERE ${clauses.join(" AND ")}` : "";
      const row = await env.DB.prepare(
        `SELECT id, uid, sender, recipients, hme_address, subject, code, verify_url,
                body_preview, body_text, body_html, received_at, created_at
         FROM messages
         ${where}
         ORDER BY id DESC
         LIMIT 1`
      )
        .bind(...binds)
        .first();

      return json({
        ok: true,
        found: Boolean(row),
        code: row ? row.code || null : null,
        message: row || null,
      });
    }

    const msgMatch = url.pathname.match(/^\/messages\/(\d+)$/);
    if (msgMatch) {
      const id = parseInt(msgMatch[1], 10);
      if (request.method === "GET") {
        const row = await env.DB.prepare(
          `SELECT id, uid, sender, recipients, hme_address, subject, code, verify_url,
                  body_preview, body_text, body_html, received_at, created_at
           FROM messages WHERE id = ?`
        )
          .bind(id)
          .first();
        if (!row) return json({ ok: false, error: "Not found" }, 404);
        return json({ ok: true, message: row });
      }
      if (request.method === "DELETE") {
        const res = await env.DB.prepare("DELETE FROM messages WHERE id = ?")
          .bind(id)
          .run();
        return json({ ok: true, deleted: (res.meta && res.meta.changes > 0) || false });
      }
    }

    return json({ ok: false, error: "Not found" }, 404);
  },
};
