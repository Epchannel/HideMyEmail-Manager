const $ = (sel) => document.querySelector(sel);
const $$ = (sel) => Array.from(document.querySelectorAll(sel));

let currentAddresses = [];
let selectedEmails = new Set();
let lastGenerated = [];
let cachedBatches = [];
let addrOffset = 0;
let addrTotalFiltered = 0;
let autoSyncTimer = null;
let batchPollTimer = null;
let countdownTimer = null;
let capturePollTimer = null;
let lastKnownUnread = null;

function loadPref(key, fallback) {
  try {
    const val = localStorage.getItem(`hme_${key}`);
    return val === null ? fallback : JSON.parse(val);
  } catch {
    return fallback;
  }
}

function savePref(key, value) {
  try {
    localStorage.setItem(`hme_${key}`, JSON.stringify(value));
  } catch {}
}

function esc(str) {
  return String(str ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function fmtDate(iso) {
  if (!iso) return "—";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  const pad = (n) => String(n).padStart(2, "0");
  return `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())} · ${pad(d.getDate())}/${pad(d.getMonth() + 1)}/${d.getFullYear()}`;
}

function fmtRelative(iso) {
  if (!iso) return "";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "";
  const diffSec = Math.floor((Date.now() - d.getTime()) / 1000);
  if (diffSec < 0) return "vừa xong";
  if (diffSec < 60) return `${diffSec} giây trước`;
  const diffMin = Math.floor(diffSec / 60);
  if (diffMin < 60) return `${diffMin} phút trước`;
  const diffHour = Math.floor(diffMin / 60);
  if (diffHour < 24) return `${diffHour} giờ trước`;
  const diffDay = Math.floor(diffHour / 24);
  return `${diffDay} ngày trước`;
}

function toast(msg, type = "ok") {
  const box = $("#toast-container");
  const el = document.createElement("div");
  el.className = `toast ${type}`;
  el.textContent = msg;
  box.appendChild(el);
  setTimeout(() => el.remove(), 3500);
}

async function copyText(text, label = "Đã copy") {
  try {
    await navigator.clipboard.writeText(text);
    toast(`${label}: ${text.length > 42 ? text.slice(0, 42) + "..." : text}`);
    return true;
  } catch {
    const ta = document.createElement("textarea");
    ta.value = text;
    document.body.appendChild(ta);
    ta.select();
    document.execCommand("copy");
    ta.remove();
    toast(`${label}`);
    return true;
  }
}

async function api(path, options = {}) {
  const opts = { ...options };
  if (opts.body && typeof opts.body !== "string") {
    opts.headers = { "Content-Type": "application/json", ...(opts.headers || {}) };
    opts.body = JSON.stringify(opts.body);
  }
  const resp = await fetch(path, opts);
  const data = await resp.json().catch(() => ({ ok: false, error: `HTTP ${resp.status}` }));
  if (!resp.ok && data.ok === undefined) {
    data.ok = false;
  }
  return data;
}

const TAB_TITLES = {
  dashboard: "Tổng quan",
  generate: "Tạo Email & Batch Scheduler",
  addresses: "Quản lý Địa chỉ",
  inbox: "Hộp thư & Mã OTP",
};

// ---------- Theme, Sidebar, Modals & Shortcuts ----------
function applyTheme(theme) {
  const mode = theme === "light" ? "light" : "dark";
  document.documentElement.setAttribute("data-theme", mode);
  const btn = $("#btn-toggle-theme");
  if (btn) btn.textContent = mode === "dark" ? "🌙 Tối" : "☀️ Sáng";
  savePref("theme", mode);
}

$("#btn-toggle-theme")?.addEventListener("click", () => {
  const cur = document.documentElement.getAttribute("data-theme") || "dark";
  applyTheme(cur === "dark" ? "light" : "dark");
});

function closeMobileSidebar() {
  $("#sidebar")?.classList.remove("open");
  const bd = $("#sidebar-backdrop");
  if (bd) bd.hidden = true;
}

$("#btn-mobile-menu")?.addEventListener("click", () => {
  $("#sidebar")?.classList.add("open");
  const bd = $("#sidebar-backdrop");
  if (bd) bd.hidden = false;
});
$("#sidebar-backdrop")?.addEventListener("click", closeMobileSidebar);

function closeAllModals() {
  $$(".modal-backdrop").forEach((m) => {
    m.hidden = true;
  });
}

$$(".modal-backdrop").forEach((backdrop) => {
  backdrop.addEventListener("click", (e) => {
    if (e.target === backdrop) backdrop.hidden = true;
  });
});

document.addEventListener("keydown", (e) => {
  if (e.key === "Escape") {
    closeAllModals();
    closeMobileSidebar();
    return;
  }
  const tag = (e.target && e.target.tagName) || "";
  if (["INPUT", "TEXTAREA", "SELECT"].includes(tag) || e.ctrlKey || e.metaKey || e.altKey) {
    return;
  }
  if (e.key === "1") switchTab("dashboard");
  else if (e.key === "2") switchTab("generate");
  else if (e.key === "3") switchTab("addresses");
  else if (e.key === "4") switchTab("inbox");
  else if (e.key === "/") {
    e.preventDefault();
    if ($("#tab-addresses").classList.contains("active")) $("#addr-search")?.focus();
    else if ($("#tab-inbox").classList.contains("active")) $("#msg-search")?.focus();
    else if ($("#tab-generate").classList.contains("active")) $("#gen-label")?.focus();
  }
});

// ---------- Tabs ----------
function switchTab(tabName) {
  $$(".tab-btn").forEach((b) => b.classList.toggle("active", b.dataset.tab === tabName));
  $$(".tab-panel").forEach((p) => p.classList.toggle("active", p.id === `tab-${tabName}`));
  const titleEl = $("#page-title");
  if (titleEl) titleEl.textContent = TAB_TITLES[tabName] || "HideMyEmail Manager";
  closeMobileSidebar();

  if (tabName === "addresses") {
    loadBatchFilterOptions();
    loadAddresses();
  }
  if (tabName === "inbox") {
    loadInboxConfig();
    loadMessages();
  }
  if (tabName === "generate") loadBatches();
}

$$(".tab-btn").forEach((btn) => {
  btn.addEventListener("click", () => switchTab(btn.dataset.tab));
});

// ---------- Status & Dashboard ----------
function updateCountsUI(counts, quota) {
  if (counts) {
    $("#stat-total").textContent = counts.total;
    $("#stat-unused").textContent = counts.unused;
    $("#stat-used").textContent = counts.used;
    $("#stat-unread").textContent = `${counts.codes_count} / ${counts.unread_messages}`;
    $("#nav-addr-count").textContent = counts.total;
    const unreadBadge = $("#nav-unread-count");
    if (counts.unread_messages > 0) {
      unreadBadge.hidden = false;
      unreadBadge.textContent = counts.unread_messages;
    } else {
      unreadBadge.hidden = true;
    }
    if (lastKnownUnread !== null && counts.unread_messages > lastKnownUnread) {
      notifyDesktop(
        "HideMyEmail có mail mới!",
        `Hiện có ${counts.unread_messages} tin nhắn chưa đọc.`
      );
    }
    lastKnownUnread = counts.unread_messages;
  }
  if (quota) {
    $("#stat-quota").textContent = `${quota.remaining_estimate} / ${quota.limit_estimate}`;
    renderQuotaDots("#quota-dots", quota.remaining_estimate, quota.limit_estimate);
    renderQuotaDots("#gen-quota-dots", quota.remaining_estimate, quota.limit_estimate);
  }
}

function renderQuotaDots(selector, remaining, limit) {
  const el = $(selector);
  if (!el) return;
  const total = Math.max(1, Number(limit) || 5);
  const avail = Math.max(0, Math.min(total, Number(remaining) || 0));
  let html = "";
  for (let i = 0; i < total; i++) {
    html += `<span class="q-dot ${i < avail ? "avail" : "used"}" title="${avail}/${total} slot sẵn sàng trong 1 giờ"></span>`;
  }
  el.innerHTML = html;
}

async function loadStatus(refresh = false) {
  const data = await api(`/api/status${refresh ? "?refresh=1" : ""}`);
  if (!data.ok) {
    toast(data.error || "Không tải được trạng thái", "err");
    return;
  }
  $("#cookie-region").value = data.region || "global";
  updateCountsUI(data.counts, data.quota);

  const pill = $("#account-pill");
  const infoBody = $("#account-info-body");

  if (data.account) {
    pill.className = "status-pill ok";
    pill.textContent = `● ${data.account.apple_id}`;
    infoBody.innerHTML = `
      <div class="kv-key">Apple ID</div><div class="mono">${esc(data.account.apple_id)}</div>
      <div class="kv-key">Tên</div><div>${esc(data.account.name)}</div>
      <div class="kv-key">Hide My Email</div><div>${data.account.hide_my_email_available ? '<span class="pill pill-green">Available</span>' : '<span class="pill pill-red">Unavailable</span>'}</div>
      <div class="kv-key">Partition</div><div>${esc(data.account.user_partition ?? "—")}</div>
      <div class="kv-key">Maildomain</div><div class="mono">${esc(data.account.maildomain_host || "—")}</div>
      <div class="kv-key">Region</div><div>${esc(data.region)}</div>
      <div class="kv-key">IMAP Inbox</div><div>${data.inbox?.configured ? esc(data.inbox.masked_account) : '<span class="muted">Chưa cấu hình</span>'}</div>
    `;
  } else {
    pill.className = "status-pill err";
    pill.textContent = "● Chưa kết nối iCloud";
    infoBody.innerHTML = `
      <div class="kv-key">Trạng thái</div>
      <div style="color:#fca5a5;">${esc(data.account_error || "Chưa có cookie hợp lệ")}</div>
    `;
  }

  if (data.account) {
    loadForwardTo();
  }

  if (data.capture_running) {
    $("#capture-status-text").textContent = "Đang mở trình duyệt bắt cookie...";
    startCapturePoll();
  } else if (data.capture_last_result) {
    $("#capture-status-text").textContent = data.capture_last_result.message || "";
  }
}

function startCapturePoll() {
  if (capturePollTimer) return;
  capturePollTimer = setInterval(async () => {
    const data = await api("/api/status");
    if (!data.capture_running) {
      clearInterval(capturePollTimer);
      capturePollTimer = null;
      await loadStatus(true);
      if (data.capture_last_result) {
        toast(data.capture_last_result.message, data.capture_last_result.ok ? "ok" : "err");
      }
    }
  }, 2500);
}

$("#btn-refresh-all").addEventListener("click", () => {
  loadStatus(true);
  loadAddresses();
  loadBatches();
  toast("Đã làm mới dữ liệu");
});

$("#btn-quick-pick").addEventListener("click", async () => {
  const btn = $("#btn-quick-pick");
  btn.disabled = true;
  const res = await api("/api/addresses/pick", { method: "POST", body: { mark_used: true } });
  btn.disabled = false;
  if (!res.ok) {
    toast(res.error || "Không lấy được email", "err");
    return;
  }
  if (!res.found || !res.email) {
    toast("Hết email Unused! Hãy tạo thêm hoặc đồng bộ từ iCloud.", "err");
    return;
  }
  if (res.counts) updateCountsUI(res.counts, null);
  await copyText(res.email, "Đã copy & chuyển Used");
  if ($("#tab-addresses").classList.contains("active")) loadAddresses();
});

$("#btn-open-api-docs").addEventListener("click", () => {
  $("#api-docs-modal").hidden = false;
});
$("#btn-close-api-docs").addEventListener("click", () => {
  $("#api-docs-modal").hidden = true;
});

// ---------- Multi-Account Switcher & Matrix ----------
async function loadAccountsMatrix(checkLive = false) {
  const tbody = $("#accounts-matrix-tbody");
  if (!tbody) return;
  if (checkLive) {
    tbody.innerHTML = `<tr><td colspan="6" class="muted center">Đang kiểm tra kết nối tất cả tài khoản iCloud...</td></tr>`;
  }
  const data = await api(`/api/accounts/matrix${checkLive ? "?check=1" : ""}`);
  if (!data.ok) return;
  const rows = data.accounts || [];
  if (!rows.length) {
    tbody.innerHTML = `<tr><td colspan="6" class="muted center">Chưa có tài khoản nào.</td></tr>`;
    return;
  }
  tbody.innerHTML = rows
    .map((a) => {
      const totalCount = a.icloud_count !== null && a.icloud_count !== undefined ? a.icloud_count : a.address_count;
      const countClass = totalCount >= 600 ? "text-amber" : "";
      const cookiePill =
        a.cookie_status === "live"
          ? `<span class="pill pill-green">Live</span>`
          : a.cookie_status === "expired"
          ? `<span class="pill pill-red">Hết hạn</span>`
          : a.has_cookie
          ? `<span class="pill pill-blue">Có Cookie</span>`
          : `<span class="pill pill-amber">Thiếu</span>`;
      const q = a.quota || { remaining_estimate: 5, limit_estimate: 5 };
      const quotaText = a.next_available_at
        ? `<span class="text-amber">${q.remaining_estimate}/${q.limit_estimate} (mở ${esc(fmtDate(a.next_available_at))})</span>`
        : `<span class="text-green">${q.remaining_estimate}/${q.limit_estimate}</span>`;
      const fwdText = a.forward_to || a.receiving_address || "—";
      const activeTag = a.is_active ? ` <span class="pill pill-blue">Đang dùng</span>` : "";
      const switchBtn = !a.is_active
        ? `<button class="btn btn-secondary btn-sm" onclick="switchAccount('${esc(a.id)}')">Chọn</button>`
        : "";
      return `
        <tr>
          <td>
            <strong>${esc(a.name)}</strong>${activeTag}
            <div class="small muted mono">${esc(a.apple_id || a.id)} · ${esc(a.region)}</div>
          </td>
          <td>${cookiePill}</td>
          <td class="mono ${countClass}">${totalCount} / ${a.limit_cap}</td>
          <td>${quotaText}</td>
          <td class="mono small">${esc(fwdText)}</td>
          <td style="text-align:right;">${switchBtn}</td>
        </tr>
      `;
    })
    .join("");
}

$("#btn-check-all-accounts").addEventListener("click", () => loadAccountsMatrix(true));

async function loadAccounts() {
  const data = await api("/api/accounts");
  if (!data.ok) return;
  const accounts = data.accounts || [];
  const sel = $("#account-switcher");
  if (sel) {
    sel.innerHTML = accounts
      .map((a) => {
        const label = a.apple_id ? `${a.name} (${a.apple_id})` : a.name;
        return `<option value="${esc(a.id)}" ${a.is_active ? "selected" : ""}>${esc(label)}</option>`;
      })
      .join("");
  }

  const batchSel = $("#batch-account-select");
  if (batchSel) {
    const curVal = batchSel.value;
    batchSel.innerHTML =
      `<option value="auto">🔄 Tất cả tài khoản (Auto-Rotate Pool)</option>` +
      accounts
        .map((a) => {
          const label = a.apple_id ? `${a.name} (${a.apple_id})` : a.name;
          return `<option value="${esc(a.id)}">${esc(label)}</option>`;
        })
        .join("");
    if (curVal && [...batchSel.options].some((o) => o.value === curVal)) {
      batchSel.value = curVal;
    } else {
      batchSel.value = accounts.length > 1 ? "auto" : data.active_account_id || "default";
    }
  }

  const addrAccSel = $("#addr-account-filter");
  if (addrAccSel) {
    const curFilter = addrAccSel.value || "all";
    addrAccSel.innerHTML =
      `<option value="all">Tất cả Tài khoản</option>` +
      accounts
        .map((a) => `<option value="${esc(a.id)}">${esc(a.name)}</option>`)
        .join("");
    addrAccSel.value = [...addrAccSel.options].some((o) => o.value === curFilter) ? curFilter : "all";
  }

  const box = $("#accounts-list-box");
  if (box) {
    box.innerHTML = accounts
      .map((a) => {
        const statusPill = a.has_cookie
          ? `<span class="pill pill-green">Có Cookie</span>`
          : `<span class="pill pill-amber">Chưa đăng nhập</span>`;
        const delBtn = !a.is_default
          ? `<button class="btn btn-danger btn-sm" onclick="deleteAccount('${esc(a.id)}')">Xóa</button>`
          : "";
        const switchBtn = !a.is_active
          ? `<button class="btn btn-secondary btn-sm" onclick="switchAccount('${esc(a.id)}')">Chọn</button>`
          : `<span class="pill pill-blue">Đang dùng</span>`;
        const checkAppleBtn = a.receiving_address
          ? `<button class="btn btn-ghost btn-sm" onclick='checkAppleVerifyCode(${JSON.stringify(a.receiving_address)})' title="Kiểm tra mã xác minh Apple gửi về ${esc(a.receiving_address)}">🔍 Mã Apple</button>`
          : "";
        const recvInfo = a.receiving_address ? ` · Nhận: ${a.receiving_address}` : "";
        return `
          <div class="acc-row ${a.is_active ? "active" : ""}">
            <div>
              <strong>${esc(a.name)}</strong>
              <div class="small muted">${esc(a.apple_id || "Chưa xác thực")} · ${esc(a.region)}${esc(recvInfo)}</div>
            </div>
            <div class="row wrap">
              ${statusPill}
              ${checkAppleBtn}
              ${switchBtn}
              ${delBtn}
            </div>
          </div>
        `;
      })
      .join("");
  }
  loadAccountsMatrix(false);
}

window.checkAppleVerifyCode = async (receivingAddr) => {
  toast(`Đang kiểm tra mail xác minh gửi về ${receivingAddr}...`);
  const res = await api(
    `/api/mail/latest?hme=${encodeURIComponent(receivingAddr)}&sync=1`
  );
  if (res.ok && res.found && res.message) {
    if (res.code) {
      await copyText(res.code, `Mã xác minh (${receivingAddr})`);
    } else {
      toast(`Có mail mới: "${res.message.subject}" — mở tab Hộp thư để xem!`);
    }
  } else {
    toast(`Chưa thấy mail nào gửi về ${receivingAddr}`, "err");
  }
};

window.switchAccount = async (id) => {
  toast("Đang chuyển tài khoản iCloud...");
  const res = await api("/api/accounts/switch", { method: "POST", body: { id } });
  if (res.ok) {
    toast(
      res.account
        ? `Đã chuyển sang ${res.account.apple_id}`
        : "Đã chuyển tài khoản (cần đăng nhập/nạp cookie)"
    );
    await loadAccounts();
    await loadStatus(false);
  } else {
    toast(res.error || "Không chuyển được tài khoản", "err");
  }
};

window.deleteAccount = async (id) => {
  if (!confirm("Xóa tài khoản này khỏi danh sách quản lý? (Không ảnh hưởng tới tài khoản Apple thật)")) {
    return;
  }
  const res = await api(`/api/accounts/${encodeURIComponent(id)}`, { method: "DELETE" });
  if (res.ok) {
    toast("Đã xóa tài khoản");
    await loadAccounts();
    await loadStatus(false);
  } else {
    toast(res.error || "Xóa thất bại", "err");
  }
};

$("#account-switcher").addEventListener("change", (e) => switchAccount(e.target.value));
$("#btn-manage-accounts").addEventListener("click", () => {
  loadAccounts();
  $("#accounts-modal").hidden = false;
});
$("#btn-close-accounts-modal").addEventListener("click", () => {
  $("#accounts-modal").hidden = true;
});

async function submitAddAccount(captureMode) {
  const name = $("#new-acc-name").value.trim();
  const region = $("#new-acc-region").value;
  const receiving_address = $("#new-acc-receiving").value.trim();
  const raw = $("#new-acc-cookie").value.trim();
  if (!name) {
    toast("Vui lòng nhập tên gợi nhớ cho tài khoản", "err");
    return;
  }
  if (!captureMode && !raw) {
    toast("Vui lòng dán cookie hoặc bấm nút Mở trình duyệt đăng nhập", "err");
    return;
  }
  const res = await api("/api/accounts", {
    method: "POST",
    body: {
      name,
      region,
      receiving_address,
      raw: captureMode ? "" : raw,
      capture: captureMode,
    },
  });
  if (res.ok) {
    $("#new-acc-name").value = "";
    $("#new-acc-receiving").value = "";
    $("#new-acc-cookie").value = "";
    toast(
      res.capture_started
        ? `Đã tạo "${name}" và mở cửa sổ trình duyệt riêng để đăng nhập!`
        : `Đã thêm và chuyển sang "${name}"`
    );
    await loadAccounts();
    await loadStatus(false);
    if (res.capture_started) startCapturePoll();
  } else {
    toast(res.error || "Không thêm được tài khoản", "err");
  }
}

$("#form-add-account").addEventListener("submit", (e) => {
  e.preventDefault();
  submitAddAccount(false);
});
$("#btn-add-acc-capture").addEventListener("click", () => submitAddAccount(true));

$("#btn-recheck-account").addEventListener("click", () => loadStatus(true));

async function loadForwardTo() {
  const sel = $("#forward-to-select");
  if (!sel) return;
  const res = await api("/api/forward-to");
  if (!res.ok) {
    sel.innerHTML = `<option value="">Không tải được danh sách</option>`;
    return;
  }
  const options = res.options || [];
  if (!options.length) {
    sel.innerHTML = `<option value="">Không có địa chỉ chuyển tiếp</option>`;
    return;
  }
  sel.innerHTML = options
    .map(
      (email) =>
        `<option value="${esc(email)}" ${email === res.selected ? "selected" : ""}>${esc(email)}</option>`
    )
    .join("");
}

$("#btn-save-forward-to").addEventListener("click", async () => {
  const email = $("#forward-to-select").value;
  if (!email) return;
  const btn = $("#btn-save-forward-to");
  btn.disabled = true;
  btn.textContent = "Đang đổi...";
  const res = await api("/api/forward-to", { method: "POST", body: { email } });
  btn.disabled = false;
  btn.textContent = "Đổi";
  if (res.ok) {
    toast(`Đã đổi Forward To → ${email}`);
  } else {
    toast(res.error || "Không đổi được địa chỉ chuyển tiếp", "err");
  }
});

$("#btn-capture-cookie").addEventListener("click", async () => {
  const region = $("#cookie-region").value;
  const res = await api("/api/cookie/capture", { method: "POST", body: { region } });
  if (res.ok) {
    toast(res.message || "Đang mở trình duyệt...");
    $("#capture-status-text").textContent = res.message || "";
    startCapturePoll();
  } else {
    toast(res.error || "Không mở được trình duyệt", "err");
  }
});

$("#btn-save-cookie").addEventListener("click", async () => {
  const raw = $("#cookie-raw-input").value.trim();
  const region = $("#cookie-region").value;
  if (!raw) {
    toast("Vui lòng dán cookie trước khi lưu", "err");
    return;
  }
  const btn = $("#btn-save-cookie");
  btn.disabled = true;
  const res = await api("/api/cookie", { method: "POST", body: { raw, region } });
  btn.disabled = false;
  if (res.ok) {
    $("#cookie-raw-input").value = "";
    toast("Đã lưu và xác thực cookie thành công!");
    loadStatus(false);
  } else {
    toast(res.error || "Cookie không hợp lệ", "err");
  }
});

// ---------- Generate ----------
$("#form-generate").addEventListener("submit", async (e) => {
  e.preventDefault();
  const label = $("#gen-label").value.trim();
  const note = $("#gen-note").value.trim();
  const count = parseInt($("#gen-count").value, 10) || 1;
  const save_file = $("#gen-save-file").checked;

  const btn = $("#btn-generate");
  btn.disabled = true;
  btn.textContent = "Đang tạo...";

  const res = await api("/api/generate", {
    method: "POST",
    body: { label, note, count, save_file },
  });

  btn.disabled = false;
  btn.textContent = "⚡ Tạo ngay";

  if (res.counts || res.quota) updateCountsUI(res.counts, res.quota);

  const emails = res.emails || [];
  const items = res.items || emails.map((email) => ({ email, created_at: new Date().toISOString() }));
  lastGenerated = emails;
  if (items.length > 0) {
    $("#gen-result-box").hidden = false;
    $("#gen-result-title").textContent = `Đã tạo ${items.length}/${res.requested} email`;
    $("#gen-result-list").innerHTML = items
      .map(
        (it) => `
        <li>
          <div>
            <div class="mono">${esc(it.email)}</div>
            <div class="muted small">🕒 ${esc(fmtDate(it.created_at))}</div>
          </div>
          <button class="btn btn-ghost btn-sm" onclick="copyText('${esc(it.email)}')">Copy</button>
        </li>`
      )
      .join("");
    toast(`Đã tạo thành công ${items.length} email`);
  }
  if (res.error) {
    toast(res.error, "err");
  }
});

$("#btn-copy-generated").addEventListener("click", () => {
  if (lastGenerated.length) copyText(lastGenerated.join("\n"), `Đã copy ${lastGenerated.length} email`);
});

// ---------- Batches ----------
function formatCountdown(iso) {
  if (!iso) return "";
  const diffSec = Math.max(0, Math.floor((new Date(iso).getTime() - Date.now()) / 1000));
  const m = Math.floor(diffSec / 60);
  const s = diffSec % 60;
  return `${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}`;
}

function updateBatchCountdowns() {
  $$("[data-cooldown-until]").forEach((el) => {
    const iso = el.dataset.cooldownUntil;
    el.textContent = `⏳ Nghỉ rate-limit còn ${formatCountdown(iso)} (đến ${fmtDate(iso)})`;
  });
}

async function loadBatches() {
  const data = await api("/api/batches");
  if (!data.ok) return;
  const list = $("#batches-list");
  const batches = data.batches || [];
  cachedBatches = batches;

  if (!batches.length) {
    list.innerHTML = `<div class="muted small">Chưa có batch nào.</div>`;
    stopBatchPoll();
    return;
  }

  let hasActive = false;
  let hasCooldown = false;
  const renderCard = (b) => {
    const pct = Math.min(100, Math.round((b.reserved / Math.max(1, b.target)) * 100));
    if (b.state === "running" || b.worker_active) hasActive = true;
    if (b.cooldown_until) hasCooldown = true;
    const statePill =
      b.state === "finished"
        ? "pill-green"
        : b.state === "running"
        ? "pill-blue"
        : b.state === "paused"
        ? "pill-amber"
        : "pill-red";
    const cooldownInfo = b.cooldown_until
      ? `<div class="small text-amber" data-cooldown-until="${esc(b.cooldown_until)}">⏳ Nghỉ rate-limit còn ${esc(formatCountdown(b.cooldown_until))} (đến ${esc(fmtDate(b.cooldown_until))})</div>`
      : "";
    const authAlert = b.auth_expired
      ? `<div class="auth-alert"><span>⚠ Cookie iCloud hết hạn!</span><button class="btn btn-primary btn-sm" onclick="switchTab('dashboard')">Bắt lại Cookie</button></div>`
      : "";
    const controls =
      b.state === "finished" || b.state === "stopped"
        ? `<div class="row" style="margin-top:8px;"><button class="btn btn-ghost btn-sm" onclick="deleteBatch('${esc(b.id)}')">🗑 Xóa lịch sử</button></div>`
        : `
          <div class="row" style="margin-top:8px;">
            ${
              b.state === "running" && b.worker_active
                ? `<button class="btn btn-ghost btn-sm" onclick="batchAction('${esc(b.id)}','pause')">⏸ Tạm dừng</button>`
                : `<button class="btn btn-secondary btn-sm" onclick="batchAction('${esc(b.id)}','resume')">▶ Tiếp tục</button>`
            }
            <button class="btn btn-danger btn-sm" onclick="batchAction('${esc(b.id)}','stop')">■ Dừng</button>
          </div>
        `;
    return `
      <div class="batch-item">
        <div class="row space-between wrap">
          <div class="row" style="gap:6px;">
            <strong>${esc(b.label)}</strong>
            <span class="badge">${esc(b.account_name || b.account_id || "default")}</span>
          </div>
          <span class="pill ${statePill}">${esc(b.state)} · ${b.reserved}/${b.target} (${pct}%)</span>
        </div>
        <div class="progress-bar"><div class="progress-fill" style="width:${pct}%"></div></div>
        <div class="muted small">${esc(b.status_message || `Bắt đầu: ${fmtDate(b.started_at)}`)}</div>
        ${cooldownInfo}
        ${authAlert}
        ${controls}
      </div>
    `;
  };

  const activeBatches = batches.filter((b) => b.state === "running" || b.state === "paused");
  const historyBatches = batches.filter((b) => b.state !== "running" && b.state !== "paused");
  let html = "";
  if (activeBatches.length) {
    html += `<div class="batch-group-title">Đang chạy / Tạm dừng (${activeBatches.length})</div>`;
    html += activeBatches.map(renderCard).join("");
  }
  if (historyBatches.length) {
    html += `<div class="batch-group-title">Lịch sử (${historyBatches.length})</div>`;
    html += historyBatches.map(renderCard).join("");
  }
  list.innerHTML = html;

  if (hasActive) startBatchPoll();
  else stopBatchPoll();

  if (hasCooldown && !countdownTimer) {
    countdownTimer = setInterval(updateBatchCountdowns, 1000);
  } else if (!hasCooldown && countdownTimer) {
    clearInterval(countdownTimer);
    countdownTimer = null;
  }
}

$("#btn-resume-all-batches").addEventListener("click", async () => {
  const res = await api("/api/batches/resume-all", { method: "POST" });
  if (res.ok) {
    toast(res.resumed > 0 ? `Đã tiếp tục ${res.resumed} batch` : "Không có batch nào cần tiếp tục");
    loadBatches();
  }
});

function startBatchPoll() {
  if (batchPollTimer) return;
  batchPollTimer = setInterval(() => {
    loadBatches();
    loadStatus(false);
  }, 4000);
}

function stopBatchPoll() {
  if (batchPollTimer) {
    clearInterval(batchPollTimer);
    batchPollTimer = null;
  }
}

window.batchAction = async (id, action) => {
  const res = await api(`/api/batches/${encodeURIComponent(id)}/${action}`, { method: "POST" });
  if (res.ok) {
    toast(`Đã ${action} batch`);
    loadBatches();
  } else {
    toast(res.error || "Thao tác thất bại", "err");
  }
};

window.deleteBatch = async (id) => {
  const res = await api(`/api/batches/${encodeURIComponent(id)}`, { method: "DELETE" });
  if (res.ok) {
    toast("Đã xóa batch khỏi lịch sử");
    loadBatches();
  } else {
    toast(res.error || "Xóa batch thất bại", "err");
  }
};

$("#form-batch").addEventListener("submit", async (e) => {
  e.preventDefault();
  const label = $("#batch-label").value.trim();
  const note = $("#batch-note").value.trim();
  const account_id = $("#batch-account-select")?.value || "default";
  const target = parseInt($("#batch-target").value, 10) || 10;
  const interval_seconds = parseInt($("#batch-interval").value, 10) || 5;
  const res = await api("/api/batches", {
    method: "POST",
    body: { label, note, account_id, target, interval_seconds },
  });
  if (res.ok) {
    toast(`Đã bắt đầu batch "${label}" (${target} email)`);
    $("#batch-label").value = "";
    $("#batch-note").value = "";
    loadBatches();
  } else {
    toast(res.error || "Không tạo được batch", "err");
  }
});

$("#btn-refresh-batches").addEventListener("click", loadBatches);

// ---------- Addresses ----------
async function loadBatchFilterOptions() {
  const sel = $("#addr-batch-filter");
  if (!sel) return;
  const current = sel.value;
  const data = await api("/api/batches");
  if (!data.ok) return;
  const batches = data.batches || [];
  sel.innerHTML =
    `<option value="">Tất cả Batch</option>` +
    batches
      .map(
        (b) =>
          `<option value="${esc(b.id)}" ${b.id === current ? "selected" : ""}>Batch: ${esc(b.label)} (${b.reserved}/${b.target})</option>`
      )
      .join("");
}

function updateBulkBar() {
  const bar = $("#bulk-bar");
  const count = selectedEmails.size;
  bar.hidden = count === 0;
  $("#bulk-count").textContent = `Đã chọn ${count} địa chỉ`;
  const selectAll = $("#addr-select-all");
  if (selectAll) {
    selectAll.checked =
      currentAddresses.length > 0 &&
      currentAddresses.every((a) => selectedEmails.has(a.email));
  }
}

async function loadAddresses(resetPage = false) {
  if (resetPage) addrOffset = 0;
  const q = encodeURIComponent($("#addr-search").value.trim());
  const st = encodeURIComponent($("#addr-state-filter").value);
  const act = encodeURIComponent($("#addr-active-filter").value);
  const bid = encodeURIComponent($("#addr-batch-filter").value || "");
  const aid = encodeURIComponent($("#addr-account-filter")?.value || "all");
  const limit = parseInt($("#addr-page-size").value, 10) || 100;
  const data = await api(
    `/api/addresses?state=${st}&active=${act}&q=${q}&batch_id=${bid}&account_id=${aid}&limit=${limit}&offset=${addrOffset}`
  );
  if (!data.ok) {
    toast(data.error || "Không tải được danh sách địa chỉ", "err");
    return;
  }
  currentAddresses = data.addresses || [];
  addrTotalFiltered = Number(data.total_filtered ?? currentAddresses.length);
  const validSet = new Set(currentAddresses.map((a) => a.email));
  selectedEmails = new Set([...selectedEmails].filter((e) => validSet.has(e)));
  updateCountsUI(data.counts, null);
  renderAddresses();
  updateBulkBar();
  updatePaginationUI(limit);
}

function updatePaginationUI(limit) {
  const start = addrTotalFiltered === 0 ? 0 : addrOffset + 1;
  const end = Math.min(addrOffset + currentAddresses.length, addrTotalFiltered);
  $("#addr-page-info").textContent = `Hiển thị ${start}–${end} / ${addrTotalFiltered} địa chỉ`;
  $("#btn-addr-prev").disabled = addrOffset <= 0;
  $("#btn-addr-next").disabled = addrOffset + limit >= addrTotalFiltered;
}

let addrOnlyHasMail = false;

$$("#addr-filter-chips .chip").forEach((chip) => {
  chip.addEventListener("click", () => {
    $$("#addr-filter-chips .chip").forEach((c) => c.classList.remove("active"));
    chip.classList.add("active");
    const st = chip.dataset.state;
    if (st === "has_mail") {
      addrOnlyHasMail = true;
      $("#addr-state-filter").value = "all";
    } else {
      addrOnlyHasMail = false;
      $("#addr-state-filter").value = st;
    }
    loadAddresses(true);
  });
});

function renderAddresses() {
  const tbody = $("#addr-tbody");
  const visible = addrOnlyHasMail
    ? currentAddresses.filter((a) => (a.mail_count || 0) > 0)
    : currentAddresses;
  if (!visible.length) {
    tbody.innerHTML = `<tr><td colspan="7" class="muted center" style="padding:24px;">Không có địa chỉ nào khớp bộ lọc.</td></tr>`;
    return;
  }
  tbody.innerHTML = visible
    .map((a) => {
      const active = a.is_active !== false;
      const noteHtml = a.note ? `<div class="muted small">${esc(a.note)}</div>` : "";
      const mailBadge =
        a.mail_count > 0
          ? `<span class="badge ${a.unread_mail_count > 0 ? "badge-warn" : ""}" title="${a.mail_count} mail (${a.unread_mail_count} chưa đọc)">📬 ${a.mail_count}</span>`
          : "";
      const checked = selectedEmails.has(a.email) ? "checked" : "";
      const accBadge = a.account_name
        ? `<span class="badge" title="Tài khoản sở hữu">${esc(a.account_name)}</span>`
        : "";
      return `
        <tr>
          <td><input type="checkbox" ${checked} onchange='toggleSelectEmail(${JSON.stringify(a.email)}, this.checked)' /></td>
          <td>
            <div class="email-cell">
              <button class="email-copy-btn mono" onclick="copyAddress('${esc(a.email)}','${esc(a.state)}', this)" title="Bấm để Copy email">
                <span>${esc(a.email)}</span>
                <span class="copy-hint">📋</span>
              </button>
              ${accBadge}
              ${mailBadge}
            </div>
          </td>
          <td>
            <div>${esc(a.label || "—")}</div>
            ${noteHtml}
          </td>
          <td>
            <select class="input input-sm" onchange="changeAddressState('${esc(a.email)}', this.value)">
              <option value="unused" ${a.state === "unused" ? "selected" : ""}>unused</option>
              <option value="used" ${a.state === "used" ? "selected" : ""}>used</option>
              <option value="trash" ${a.state === "trash" ? "selected" : ""}>trash</option>
            </select>
          </td>
          <td>
            <span class="pill ${active ? "pill-green" : "pill-red"}">${active ? "Active" : "Inactive"}</span>
          </td>
          <td class="small">
            <div>${esc(fmtDate(a.created_at))}</div>
            <div class="muted">${esc(fmtRelative(a.created_at))}</div>
          </td>
          <td style="text-align:right; white-space:nowrap;">
            <button class="btn btn-ghost btn-icon" onclick='waitOtpForAddress(${JSON.stringify(a.email)}, this)' title="Chờ OTP tối đa 60 giây">⏳</button>
            <button class="btn btn-ghost btn-icon" onclick='openMailForAddress(${JSON.stringify(a.email)})' title="Xem mail gửi tới địa chỉ này">📬</button>
            <button class="btn btn-ghost btn-icon" onclick='openEditModal(${JSON.stringify(a.email)}, ${JSON.stringify(a.label || "")}, ${JSON.stringify(a.note || "")})' title="Sửa Label / Ghi chú">✎</button>
            <button class="btn btn-ghost btn-icon" onclick="toggleForwarding('${esc(a.email)}', ${!active})" title="${active ? "Tắt chuyển tiếp" : "Bật chuyển tiếp"}">${active ? "⏻" : "▶"}</button>
            <button class="btn btn-danger btn-icon" onclick='deleteAddressFromICloud(${JSON.stringify(a.email)})' title="Xóa vĩnh viễn khỏi iCloud để giải phóng slot 700">🗑</button>
          </td>
        </tr>
      `;
    })
    .join("");
}

window.toggleSelectEmail = (email, isChecked) => {
  if (isChecked) selectedEmails.add(email);
  else selectedEmails.delete(email);
  updateBulkBar();
};

$("#addr-select-all").addEventListener("change", (e) => {
  if (e.target.checked) {
    currentAddresses.forEach((a) => selectedEmails.add(a.email));
  } else {
    selectedEmails.clear();
  }
  renderAddresses();
  updateBulkBar();
});

async function runBulkAction(payload, label) {
  const emails = [...selectedEmails];
  if (!emails.length) return;
  toast(`Đang xử lý ${emails.length} địa chỉ...`);
  const res = await api("/api/addresses/bulk", {
    method: "POST",
    body: { emails, ...payload },
  });
  if (res.ok) {
    selectedEmails.clear();
    if (res.counts) updateCountsUI(res.counts, null);
    toast(`${label}: xong ${res.updated}/${emails.length} địa chỉ`);
    loadAddresses();
  } else {
    toast(res.error || "Thao tác hàng loạt thất bại", "err");
  }
}

$("#btn-bulk-copy").addEventListener("click", () => {
  const emails = [...selectedEmails];
  if (emails.length) copyText(emails.join("\n"), `Đã copy ${emails.length} địa chỉ`);
});
$("#btn-bulk-used").addEventListener("click", () =>
  runBulkAction({ action: "mark_state", state: "used" }, "Chuyển Used")
);
$("#btn-bulk-unused").addEventListener("click", () =>
  runBulkAction({ action: "mark_state", state: "unused" }, "Chuyển Unused")
);
$("#btn-bulk-trash").addEventListener("click", () =>
  runBulkAction({ action: "mark_state", state: "trash" }, "Chuyển Trash")
);
$("#btn-bulk-deactivate").addEventListener("click", () =>
  runBulkAction({ action: "set_active", is_active: false }, "Tắt chuyển tiếp")
);
$("#btn-bulk-reactivate").addEventListener("click", () =>
  runBulkAction({ action: "set_active", is_active: true }, "Bật chuyển tiếp")
);
$("#btn-bulk-delete-icloud").addEventListener("click", () => {
  const n = selectedEmails.size;
  if (!n) return;
  if (
    !confirm(
      `XÓA VĨNH VIỄN ${n} địa chỉ đã chọn khỏi iCloud?\n(Thao tác này không thể hoàn tác, giúp giải phóng giới hạn 700 địa chỉ của Apple)`
    )
  ) {
    return;
  }
  runBulkAction({ action: "delete_icloud" }, "Xóa khỏi iCloud");
});

window.deleteAddressFromICloud = async (email) => {
  if (
    !confirm(
      `Xóa vĩnh viễn "${email}" khỏi iCloud?\n(Sẽ tự tắt chuyển tiếp rồi xóa hẳn để giải phóng slot 700 địa chỉ)`
    )
  ) {
    return;
  }
  toast(`Đang xóa ${email} khỏi iCloud...`);
  const res = await api(`/api/addresses/${encodeURIComponent(email)}`, { method: "DELETE" });
  if (res.ok) {
    toast(`Đã xóa vĩnh viễn ${email} khỏi iCloud`);
    loadAddresses();
  } else {
    toast(res.error || "Xóa trên iCloud thất bại", "err");
  }
};

window.waitOtpForAddress = async (email, btn) => {
  if (btn) {
    btn.disabled = true;
    btn.textContent = "Đang chờ...";
  }
  toast(`Đang chờ OTP cho ${email} (tối đa 60s)...`);
  const res = await api(
    `/api/mail/latest?hme=${encodeURIComponent(email)}&only_code=1&sync=1&wait=60`
  );
  if (btn) {
    btn.disabled = false;
    btn.textContent = "⏳ OTP";
  }
  if (res.ok && res.found && res.code) {
    await copyText(res.code, `OTP của ${email}`);
    notifyDesktop(`OTP mới: ${res.code}`, `Gửi tới ${email}`);
    loadAddresses();
    loadStatus(false);
  } else {
    toast(`Chưa nhận được OTP cho ${email} trong 60s`, "err");
  }
};

window.copyAddress = async (email, state, btnEl) => {
  await copyText(email, "Đã copy email");
  if (btnEl) {
    btnEl.classList.add("copied");
    const hint = btnEl.querySelector(".copy-hint");
    if (hint) hint.textContent = "✓";
    setTimeout(() => {
      btnEl.classList.remove("copied");
      if (hint) hint.textContent = "📋";
    }, 1500);
  }
  if ($("#addr-auto-used").checked && state === "unused") {
    await changeAddressState(email, "used");
  }
};

window.changeAddressState = async (email, newState) => {
  const res = await api(`/api/addresses/${encodeURIComponent(email)}`, {
    method: "PATCH",
    body: { state: newState },
  });
  if (res.ok) {
    updateCountsUI(res.counts, null);
    toast(`Đã chuyển ${email} → ${newState}`);
    loadAddresses();
  } else {
    toast(res.error || "Không đổi được trạng thái", "err");
  }
};

window.toggleForwarding = async (email, targetActive) => {
  toast(`Đang ${targetActive ? "bật" : "tắt"} chuyển tiếp trên iCloud...`);
  const res = await api(`/api/addresses/${encodeURIComponent(email)}`, {
    method: "PATCH",
    body: { is_active: targetActive },
  });
  if (res.ok) {
    toast(`Đã ${targetActive ? "bật" : "tắt"} chuyển tiếp cho ${email}`);
    loadAddresses();
  } else {
    toast(res.error || "Cập nhật iCloud thất bại", "err");
  }
};

window.openMailForAddress = (email) => {
  $("#msg-hme-filter").value = email;
  switchTab("inbox");
};

window.openEditModal = (email, label, note) => {
  $("#edit-email-display").textContent = email;
  $("#edit-email-hidden").value = email;
  $("#edit-label-input").value = label;
  $("#edit-note-input").value = note;
  $("#edit-modal").hidden = false;
};

function closeEditModal() {
  $("#edit-modal").hidden = true;
}

$("#btn-close-modal").addEventListener("click", closeEditModal);
$("#btn-cancel-modal").addEventListener("click", closeEditModal);

$("#form-edit-meta").addEventListener("submit", async (e) => {
  e.preventDefault();
  const email = $("#edit-email-hidden").value;
  const label = $("#edit-label-input").value.trim();
  const note = $("#edit-note-input").value.trim();
  const res = await api(`/api/addresses/${encodeURIComponent(email)}`, {
    method: "PATCH",
    body: { label, note },
  });
  if (res.ok) {
    closeEditModal();
    toast("Đã cập nhật Label & Note lên iCloud");
    loadAddresses();
  } else {
    toast(res.error || "Cập nhật thất bại", "err");
  }
});

let searchDebounce = null;
$("#addr-search").addEventListener("input", () => {
  clearTimeout(searchDebounce);
  searchDebounce = setTimeout(() => loadAddresses(true), 250);
});
$("#addr-state-filter").addEventListener("change", () => loadAddresses(true));
$("#addr-active-filter").addEventListener("change", () => loadAddresses(true));
$("#addr-batch-filter").addEventListener("change", () => loadAddresses(true));
$("#addr-account-filter").addEventListener("change", () => loadAddresses(true));
$("#addr-page-size").addEventListener("change", (e) => {
  savePref("page_size", e.target.value);
  loadAddresses(true);
});
$("#btn-addr-prev").addEventListener("click", () => {
  const limit = parseInt($("#addr-page-size").value, 10) || 100;
  addrOffset = Math.max(0, addrOffset - limit);
  loadAddresses(false);
});
$("#btn-addr-next").addEventListener("click", () => {
  const limit = parseInt($("#addr-page-size").value, 10) || 100;
  if (addrOffset + limit < addrTotalFiltered) {
    addrOffset += limit;
    loadAddresses(false);
  }
});
$("#btn-export-txt").addEventListener("click", () => {
  const q = encodeURIComponent($("#addr-search").value.trim());
  const st = encodeURIComponent($("#addr-state-filter").value);
  const act = encodeURIComponent($("#addr-active-filter").value);
  const bid = encodeURIComponent($("#addr-batch-filter").value || "");
  const aid = encodeURIComponent($("#addr-account-filter")?.value || "all");
  const includeTime = $("#addr-export-time")?.checked ? "1" : "0";
  window.location.href = `/api/export/addresses.txt?state=${st}&active=${act}&q=${q}&batch_id=${bid}&account_id=${aid}&include_time=${includeTime}`;
});
$("#addr-auto-used").addEventListener("change", (e) => {
  savePref("auto_used", e.target.checked);
});

$("#btn-sync-icloud").addEventListener("click", async () => {
  const btn = $("#btn-sync-icloud");
  btn.disabled = true;
  btn.textContent = "Đang đồng bộ...";
  const res = await api("/api/addresses/sync", { method: "POST" });
  btn.disabled = false;
  btn.textContent = "☁ Đồng bộ iCloud";
  if (res.ok) {
    toast(`Đã đồng bộ ${res.synced} địa chỉ từ iCloud`);
    loadAddresses();
  } else {
    toast(res.error || "Đồng bộ iCloud thất bại", "err");
  }
});

$("#btn-copy-all-addr").addEventListener("click", () => {
  if (!currentAddresses.length) {
    toast("Không có địa chỉ nào để copy", "err");
    return;
  }
  copyText(
    currentAddresses.map((a) => a.email).join("\n"),
    `Đã copy ${currentAddresses.length} địa chỉ`
  );
});

// ---------- Inbox & OTP (Split View) ----------
$("#btn-open-inbox-config").addEventListener("click", () => {
  loadInboxConfig();
  $("#inbox-config-modal").hidden = false;
});
$("#btn-close-inbox-config").addEventListener("click", () => {
  $("#inbox-config-modal").hidden = true;
});

function syncProviderFields() {
  const isCf = $("#inbox-provider").value === "cloudflare_worker";
  $("#cf-worker-fields").hidden = !isCf;
  $("#imap-fields").hidden = isCf;
}

$("#inbox-provider").addEventListener("change", syncProviderFields);

async function loadInboxConfig() {
  const data = await api("/api/inbox/config");
  if (!data.ok || !data.configured || !data.config) {
    syncProviderFields();
    return;
  }
  const provider = data.provider || data.config.provider || "imap";
  $("#inbox-provider").value = provider;
  syncProviderFields();

  if (provider === "cloudflare_worker") {
    $("#cf-worker-url").value = data.config.worker_url || "";
    $("#cf-receiving-addr").value = data.config.receiving_address || "";
  } else {
    $("#imap-host").value = data.config.host || "";
    $("#imap-port").value = data.config.port || 993;
    $("#imap-user").value = data.config.username || "";
    $("#imap-folder").value = data.config.folder || "INBOX";
    $("#imap-ssl").checked = Boolean(data.config.use_ssl);
  }
}

async function saveImapConfig(test) {
  const provider = $("#inbox-provider").value;
  let payload;
  if (provider === "cloudflare_worker") {
    payload = {
      provider: "cloudflare_worker",
      worker_url: $("#cf-worker-url").value.trim(),
      worker_token: $("#cf-worker-token").value.trim(),
      receiving_address: $("#cf-receiving-addr").value.trim(),
      test,
    };
  } else {
    payload = {
      provider: "imap",
      host: $("#imap-host").value.trim(),
      port: parseInt($("#imap-port").value, 10) || 993,
      username: $("#imap-user").value.trim(),
      password: $("#imap-pass").value,
      folder: $("#imap-folder").value.trim() || "INBOX",
      use_ssl: $("#imap-ssl").checked,
      test,
    };
  }
  const res = await api("/api/inbox/config", { method: "POST", body: payload });
  if (res.ok) {
    $("#imap-pass").value = "";
    $("#cf-worker-token").value = "";
    $("#inbox-config-modal").hidden = true;
    toast(test ? "Kết nối thành công & đã lưu!" : "Đã lưu cấu hình nguồn nhận mail");
    loadStatus(false);
  } else {
    toast(res.error || "Lưu cấu hình thất bại", "err");
  }
}

$("#form-imap").addEventListener("submit", (e) => {
  e.preventDefault();
  saveImapConfig(false);
});
$("#btn-save-imap-test").addEventListener("click", () => saveImapConfig(true));

let currentOpenedMail = null;
let mailReaderMode = "html";

async function loadMessages() {
  const hme = encodeURIComponent($("#msg-hme-filter").value.trim());
  const q = encodeURIComponent($("#msg-search").value.trim());
  const onlyCodes = $("#msg-only-codes").checked ? "1" : "0";
  const onlyUnread = $("#msg-only-unread").checked ? "1" : "0";
  const data = await api(
    `/api/inbox/messages?only_codes=${onlyCodes}&only_unread=${onlyUnread}&hme=${hme}&q=${q}`
  );
  if (!data.ok) return;

  const list = $("#messages-list");
  const msgs = data.messages || [];
  if (!msgs.length) {
    list.innerHTML = `<div class="muted center" style="padding:28px;">Chưa có tin nhắn nào khớp bộ lọc.</div>`;
    return;
  }

  list.innerHTML = msgs
    .map((m) => {
      const isSelected = currentOpenedMail && currentOpenedMail.id === m.id;
      const otpHtml = m.code
        ? `<button class="otp-badge mono" onclick="event.stopPropagation(); copyText('${esc(m.code)}','Đã copy OTP')">🔑 ${esc(m.code)}</button>`
        : "";
      const verifyHtml = m.verify_url
        ? `<a class="verify-link-btn" onclick="event.stopPropagation()" href="${esc(m.verify_url)}" target="_blank" rel="noopener noreferrer">🔗 Verify</a>`
        : "";
      return `
        <div class="msg-card ${m.is_read ? "" : "unread"} ${isSelected ? "selected" : ""}" onclick="openMailReader(${m.id})">
          <div class="row space-between" style="align-items:flex-start;">
            <strong style="font-size:13px;">${esc(m.subject || "(Không tiêu đề)")}</strong>
            <span class="small muted" style="white-space:nowrap;">${esc(fmtRelative(m.received_at))}</span>
          </div>
          <div class="small muted" style="margin-top:3px; overflow:hidden; text-overflow:ellipsis; white-space:nowrap;">
            ${esc(m.sender || "—")} → <span class="mono">${esc(m.hme_address || "—")}</span>
          </div>
          ${otpHtml || verifyHtml ? `<div class="row wrap" style="margin-top:7px;">${otpHtml}${verifyHtml}</div>` : ""}
        </div>
      `;
    })
    .join("");
}

function renderMailReaderBody() {
  const iframe = $("#mail-modal-iframe");
  const pre = $("#mail-modal-text");
  const toggleBtn = $("#btn-mail-toggle-mode");
  if (!currentOpenedMail) return;

  const hasHtml = Boolean(currentOpenedMail.body_html && currentOpenedMail.body_html.trim());
  toggleBtn.hidden = !hasHtml;

  if (hasHtml && mailReaderMode === "html") {
    iframe.hidden = false;
    pre.hidden = true;
    iframe.srcdoc = currentOpenedMail.body_html;
    toggleBtn.textContent = "Xem văn bản thuần";
  } else {
    iframe.hidden = true;
    pre.hidden = false;
    pre.textContent = currentOpenedMail.body_text || currentOpenedMail.body_preview || "(Không có nội dung)";
    toggleBtn.textContent = "Xem bản HTML";
  }
}

window.openMailReader = async (messageId) => {
  const res = await api(`/api/inbox/messages/${messageId}?mark_read=1`);
  if (!res.ok || !res.message) {
    toast(res.error || "Không mở được nội dung mail", "err");
    return;
  }
  const m = res.message;
  currentOpenedMail = m;
  mailReaderMode = m.body_html && m.body_html.trim() ? "html" : "text";

  $("#mail-pane-empty").hidden = true;
  $("#mail-pane-content").hidden = false;
  $("#mail-modal-subject").textContent = m.subject || "(Không tiêu đề)";
  $("#mail-modal-meta").innerHTML = `
    <div>Từ:</div><div>${esc(m.sender || "—")}</div>
    <div>Đến HME:</div><div class="mono">${esc(m.hme_address || "—")}</div>
    <div>Người nhận:</div><div class="mono">${esc(m.recipients || "—")}</div>
    <div>Thời gian:</div><div>${esc(fmtDate(m.received_at))}</div>
  `;

  const otpBar = $("#mail-modal-otp-bar");
  const actionParts = [];
  if (m.code) {
    actionParts.push(
      `<button class="otp-badge mono" onclick="copyText('${esc(m.code)}','Đã copy OTP')">🔑 Mã xác minh: ${esc(m.code)} <span class="small">Copy</span></button>`
    );
  }
  if (m.verify_url) {
    actionParts.push(
      `<a class="verify-link-btn" href="${esc(m.verify_url)}" target="_blank" rel="noopener noreferrer">🔗 Mở link xác minh</a>`
    );
    actionParts.push(
      `<button class="btn btn-ghost btn-sm" onclick='copyText(${JSON.stringify(m.verify_url)}, "Đã copy link xác minh")'>Copy link</button>`
    );
  }
  if (actionParts.length) {
    otpBar.hidden = false;
    otpBar.innerHTML = `<div class="row wrap">${actionParts.join("")}</div>`;
  } else {
    otpBar.hidden = true;
    otpBar.innerHTML = "";
  }

  renderMailReaderBody();
  loadMessages();
  loadStatus(false);
};

function clearMailPane() {
  $("#mail-pane-content").hidden = true;
  $("#mail-pane-empty").hidden = false;
  $("#mail-modal-iframe").srcdoc = "";
  currentOpenedMail = null;
}

$("#btn-mail-toggle-mode").addEventListener("click", () => {
  mailReaderMode = mailReaderMode === "html" ? "text" : "html";
  renderMailReaderBody();
});
$("#btn-mail-delete").addEventListener("click", async () => {
  if (!currentOpenedMail) return;
  const res = await api(`/api/inbox/messages/${currentOpenedMail.id}`, { method: "DELETE" });
  if (res.ok) {
    toast("Đã xóa tin nhắn khỏi local DB");
    clearMailPane();
    loadMessages();
    loadStatus(false);
  } else {
    toast(res.error || "Xóa thất bại", "err");
  }
});

window.markRead = async (ids) => {
  const res = await api("/api/inbox/messages/read", { method: "POST", body: { ids } });
  if (res.ok) {
    loadMessages();
    loadStatus(false);
  }
};

$("#btn-mark-all-read").addEventListener("click", async () => {
  const res = await api("/api/inbox/messages/read", { method: "POST", body: { all: true } });
  if (res.ok) {
    toast(`Đã đánh dấu đã đọc ${res.updated} tin`);
    loadMessages();
    loadStatus(false);
  }
});

function notifyDesktop(title, body) {
  if (!$("#msg-desktop-notify")?.checked) return;
  if (!("Notification" in window)) return;
  if (Notification.permission === "granted") {
    new Notification(title, { body });
  }
}

$("#msg-desktop-notify").addEventListener("change", async (e) => {
  if (!e.target.checked) return;
  if (!("Notification" in window)) {
    toast("Trình duyệt không hỗ trợ Desktop Notification", "err");
    e.target.checked = false;
    return;
  }
  if (Notification.permission === "default") {
    const perm = await Notification.requestPermission();
    if (perm !== "granted") {
      e.target.checked = false;
      toast("Bạn đã từ chối quyền thông báo", "err");
    }
  } else if (Notification.permission === "denied") {
    e.target.checked = false;
    toast("Trình duyệt đang chặn quyền thông báo cho trang này", "err");
  }
});

async function syncInboxNow(silent = false) {
  const btn = $("#btn-sync-inbox");
  btn.disabled = true;
  const res = await api("/api/inbox/sync", { method: "POST", body: { limit: 100 } });
  btn.disabled = false;
  if (res.ok) {
    if (!silent || res.inserted > 0) {
      toast(`Đồng bộ Inbox xong (+${res.inserted} tin mới)`);
    }
    if (res.inserted > 0) {
      notifyDesktop("HideMyEmail có tin mới!", `Vừa nhận thêm ${res.inserted} email mới.`);
    }
    loadMessages();
    loadStatus(false);
  } else if (!silent) {
    toast(res.error || "Đồng bộ Inbox thất bại", "err");
  }
}

$("#btn-sync-inbox").addEventListener("click", () => syncInboxNow(false));

$("#msg-auto-sync").addEventListener("change", (e) => {
  if (e.target.checked) {
    syncInboxNow(true);
    autoSyncTimer = setInterval(() => syncInboxNow(true), 15000);
    toast("Đã bật tự đồng bộ Inbox mỗi 15 giây");
  } else {
    clearInterval(autoSyncTimer);
    autoSyncTimer = null;
  }
});

let msgSearchDebounce = null;
$("#msg-search").addEventListener("input", () => {
  clearTimeout(msgSearchDebounce);
  msgSearchDebounce = setTimeout(loadMessages, 250);
});
$("#msg-hme-filter").addEventListener("input", () => {
  clearTimeout(msgSearchDebounce);
  msgSearchDebounce = setTimeout(loadMessages, 250);
});
$("#msg-only-codes").addEventListener("change", loadMessages);
$("#msg-only-unread").addEventListener("change", loadMessages);

// ---------- Init ----------
applyTheme(loadPref("theme", "dark"));
$("#addr-auto-used").checked = Boolean(loadPref("auto_used", false));
$("#addr-page-size").value = String(loadPref("page_size", "100"));
loadAccounts();
loadStatus(false);
// Light background UI poll every 15s so unread badges from server auto-sync update automatically
setInterval(() => {
  loadStatus(false);
}, 15000);
