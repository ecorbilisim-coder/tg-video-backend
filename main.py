const DEFAULT_MINITELEGRAM_URL = "https://minitelegram.com/";

const BOT_DESCRIPTION =
  "Bu bot, herkese açık Instagram video bağlantılarını indirerek Telegram üzerinden video olarak gönderir. Yalnızca Instagram desteklenir; TikTok ve diğer platformlar desteklenmez.";

const INSTAGRAM_WARNING =
  "⚠️ Bu bot yalnızca herkese açık Instagram videolarını destekler. TikTok ve diğer platformlar desteklenmez.";

const JSON_HEADERS = {
  "Content-Type": "application/json; charset=utf-8"
};

function jsonResponse(data, status = 200) {
  return new Response(JSON.stringify(data), {
    status,
    headers: JSON_HEADERS
  });
}

function isValidHttpsUrl(raw) {
  try {
    const u = new URL(String(raw || "").trim());
    return u.protocol === "https:";
  } catch {
    return false;
  }
}

function resolveMiniTelegramUrl(env) {
  const raw = String(env.MINITELEGRAM_URL || "").trim();
  if (!raw) return DEFAULT_MINITELEGRAM_URL;
  return isValidHttpsUrl(raw) ? raw : "";
}

function buildQuotaKeyboard(env, userId, includeQuotaActions = false) {
  const rows = [];
  const miniUrl = resolveMiniTelegramUrl(env);

  if (includeQuotaActions) {
    const actionRow = [];
    const blockId = String(env.ADSGRAM_BLOCK_ID || "").trim();

    if (blockId && miniUrl) {
      const sep = miniUrl.includes("?") ? "&" : "?";
      actionRow.push({
        text: "📺 Reklam İzle (+1 Hak)",
        url: `${miniUrl}${sep}uid=${encodeURIComponent(String(userId))}&block=${encodeURIComponent(blockId)}`
      });
    }

    const starsPrice = Math.max(1, Number.parseInt(env.STAR_SUB_PRICE || "50", 10) || 50);
    actionRow.push({
      text: `⭐ Abone Ol (${starsPrice} Stars)`,
      callback_data: "sub:buy"
    });

    rows.push(actionRow);
  }

  if (miniUrl) {
    rows.push([{ text: "MiniTelegram'da Görüntüle", url: miniUrl }]);
  }

  return rows.length ? { inline_keyboard: rows } : undefined;
}

function buildRenderDownloadUrl(env) {
  const raw = String(env.RENDER_API_URL || env.BACKEND_URL || "").trim();
  if (!raw) return "";
  const trimmed = raw.replace(/\/+$/, "");
  if (trimmed.endsWith("/download-video")) return trimmed;
  return `${trimmed}/download-video`;
}

function resolveBotToken(env) {
  return String(env.TELEGRAM_BOT_TOKEN || env.BOT_TOKEN || "").trim();
}

async function telegramCall(env, method, payload) {
  const token = resolveBotToken(env);
  if (!token) throw new Error("TELEGRAM_BOT_TOKEN is missing");

  const response = await fetch(`https://api.telegram.org/bot${token}/${method}`, {
    method: "POST",
    headers: JSON_HEADERS,
    body: JSON.stringify(payload),
    signal: AbortSignal.timeout(15000)
  });

  let result = {};
  try {
    result = await response.json();
  } catch {
    result = {};
  }

  if (!response.ok || !result.ok) {
    throw new Error(result.description || `Telegram HTTP ${response.status}`);
  }
  return result;
}

async function sendMessage(env, chatId, text, keyboard = null) {
  const payload = {
    chat_id: chatId,
    text,
    disable_web_page_preview: true
  };
  if (keyboard) payload.reply_markup = keyboard;
  return telegramCall(env, "sendMessage", payload);
}

async function answerCallbackQuery(env, callbackQueryId, text = "") {
  return telegramCall(env, "answerCallbackQuery", {
    callback_query_id: callbackQueryId,
    text,
    show_alert: false
  });
}

async function sendStarsInvoice(env, chatId) {
  const days = Math.max(1, Number.parseInt(env.STAR_SUB_DAYS || "30", 10) || 30);
  const price = Math.max(1, Number.parseInt(env.STAR_SUB_PRICE || "50", 10) || 50);

  return telegramCall(env, "sendInvoice", {
    chat_id: chatId,
    title: `${days} Günlük Sınırsız Instagram İndirme`,
    description: "Günlük kota ve reklam beklemeden sınırsız açık Instagram video indirme aboneliği.",
    payload: `sub:${chatId}:${days}`,
    currency: "XTR",
    prices: [{ label: `${days} Günlük Abonelik`, amount: price }]
  });
}

function extractInstagramUrl(text) {
  if (!text) return null;
  const match = text.match(/https?:\/\/[^\s<>"']+/i);
  if (!match) return null;

  const cleaned = match[0].replace(/[),.!?;}\]]+$/g, "");
  let parsed;
  try {
    parsed = new URL(cleaned);
  } catch {
    return null;
  }

  if (parsed.protocol !== "https:") return null;
  if (parsed.username || parsed.password) return null;
  if (parsed.port && parsed.port !== "443") return null;

  const host = parsed.hostname.toLowerCase();
  if (!new Set(["instagram.com", "www.instagram.com", "m.instagram.com"]).has(host)) return null;
  if (!/^\/(reel|reels|p|tv)\//i.test(parsed.pathname)) return null;

  return parsed.toString();
}

function utcDateKey() {
  return new Date().toISOString().slice(0, 10);
}

function secondsUntilNextUtcMidnight() {
  const now = new Date();
  const next = new Date(Date.UTC(now.getUTCFullYear(), now.getUTCMonth(), now.getUTCDate() + 1));
  return Math.max(60, Math.floor((next.getTime() - now.getTime()) / 1000));
}

async function claimUpdateIdempotency(env, updateId) {
  if (typeof updateId !== "number" && typeof updateId !== "string") return true;
  if (!env.USAGE_KV) return true;

  const key = `dedup:tg:${updateId}`;
  if (await env.USAGE_KV.get(key)) return false;
  await env.USAGE_KV.put(key, "1", { expirationTtl: 86400 });
  return true;
}

async function isActiveSubscriber(env, userId) {
  if (!env.USAGE_KV) return false;
  const raw = await env.USAGE_KV.get(`sub:${userId}`);
  if (!raw) return false;
  const expiresAt = Number(raw);
  return Number.isFinite(expiresAt) && expiresAt > Date.now();
}

async function activateSubscription(env, userId, days) {
  if (!env.USAGE_KV) throw new Error("USAGE_KV binding is missing");
  const key = `sub:${userId}`;
  const existing = Number((await env.USAGE_KV.get(key)) || "0");
  const base = existing > Date.now() ? existing : Date.now();
  const expiresAt = base + days * 86400 * 1000;
  const ttlSeconds = Math.max(3600, Math.floor((expiresAt - Date.now()) / 1000) + 86400);
  await env.USAGE_KV.put(key, String(expiresAt), { expirationTtl: ttlSeconds });
  return new Date(expiresAt);
}

async function grantAdBonus(env, userId) {
  if (!env.USAGE_KV) throw new Error("USAGE_KV binding is missing");
  const maxBonus = Math.max(1, Number.parseInt(env.MAX_DAILY_BONUS || "50", 10) || 50);
  const key = `bonus:${userId}:${utcDateKey()}`;
  const ttl = secondsUntilNextUtcMidnight() + 3600;

  const current = Number.parseInt((await env.USAGE_KV.get(key)) || "0", 10) || 0;
  if (current >= maxBonus) {
    return { granted: false, totalBonus: current, maxBonus };
  }
  const next = current + 1;
  await env.USAGE_KV.put(key, String(next), { expirationTtl: ttl });
  return { granted: true, totalBonus: next, maxBonus };
}

async function checkAndConsumeQuotaKV(env, userId) {
  if (!env.USAGE_KV) throw new Error("USAGE_KV binding is missing");

  if (await isActiveSubscriber(env, userId)) {
    return { allowed: true, subscriber: true, source: "subscription" };
  }

  const freeLimit = Math.max(1, Number.parseInt(env.MAX_DAILY_DOWNLOADS || "5", 10) || 5);
  const ttl = secondsUntilNextUtcMidnight() + 3600;

  const usedKey = `usage:${userId}:${utcDateKey()}`;
  const bonusKey = `bonus:${userId}:${utcDateKey()}`;

  const used = Number.parseInt((await env.USAGE_KV.get(usedKey)) || "0", 10) || 0;
  const bonus = Number.parseInt((await env.USAGE_KV.get(bonusKey)) || "0", 10) || 0;

  if (used < freeLimit) {
    const nextUsed = used + 1;
    await env.USAGE_KV.put(usedKey, String(nextUsed), { expirationTtl: ttl });
    return {
      allowed: true,
      subscriber: false,
      source: "free",
      usedKey,
      prevUsed: used,
      nextUsed,
      freeLimit,
      bonusRemaining: bonus
    };
  }

  if (bonus > 0) {
    const nextBonus = bonus - 1;
    await env.USAGE_KV.put(bonusKey, String(nextBonus), { expirationTtl: ttl });
    return {
      allowed: true,
      subscriber: false,
      source: "bonus",
      bonusKey,
      prevBonus: bonus,
      nextBonus,
      freeLimit,
      bonusRemaining: nextBonus
    };
  }

  return { allowed: false, subscriber: false, freeLimit, bonusRemaining: 0 };
}

async function refundQuotaKV(env, quota) {
  if (!env.USAGE_KV || !quota?.allowed || quota.subscriber) return;
  const ttl = secondsUntilNextUtcMidnight() + 3600;

  if (quota.source === "free" && quota.usedKey) {
    const cur = Number.parseInt((await env.USAGE_KV.get(quota.usedKey)) || "0", 10) || 0;
    if (cur === quota.nextUsed) {
      await env.USAGE_KV.put(quota.usedKey, String(quota.prevUsed), { expirationTtl: ttl });
    }
  } else if (quota.source === "bonus" && quota.bonusKey) {
    const cur = Number.parseInt((await env.USAGE_KV.get(quota.bonusKey)) || "0", 10) || 0;
    if (cur === quota.nextBonus) {
      await env.USAGE_KV.put(quota.bonusKey, String(quota.prevBonus), { expirationTtl: ttl });
    }
  }
}

async function handleAdReward(request, env) {
  const expectedToken = String(env.ADSGRAM_TOKEN || "").trim();
  const providedToken =
    request.headers.get("X-Adsgram-Token") ||
    new URL(request.url).searchParams.get("token") ||
    "";

  if (!expectedToken || providedToken !== expectedToken) {
    return jsonResponse({ error: "Unauthorized" }, 401);
  }

  let body = {};
  try {
    body = await request.json();
  } catch {
    body = {};
  }

  const urlParams = new URL(request.url).searchParams;
  const userId = String(body.user_id || urlParams.get("userid") || urlParams.get("uid") || "").trim();
  if (!/^\d+$/.test(userId)) {
    return jsonResponse({ error: "Invalid user_id" }, 400);
  }

  const res = await grantAdBonus(env, userId);
  if (res.granted) {
    try {
      await sendMessage(
        env,
        Number(userId),
        `🎉 Reklam doğrulandı! Hesabına +1 indirme hakkı eklendi (Bonus hak: ${res.totalBonus}).`
      );
    } catch {}
  }

  return jsonResponse({ ok: true, ...res });
}

async function handleStatus(env, chatId, userId) {
  if (await isActiveSubscriber(env, userId)) {
    const expiresRaw = Number((await env.USAGE_KV.get(`sub:${userId}`)) || "0");
    const dateStr = new Date(expiresRaw).toISOString().slice(0, 10);
    return sendMessage(
      env,
      chatId,
      `⭐ Aktif aboneliğin var (Bitiş: ${dateStr} UTC). Sınırsız indirebilirsin.`,
      buildQuotaKeyboard(env, userId, false)
    );
  }

  const freeLimit = Math.max(1, Number.parseInt(env.MAX_DAILY_DOWNLOADS || "5", 10) || 5);
  const used = Number.parseInt((await env.USAGE_KV.get(`usage:${userId}:${utcDateKey()}`)) || "0", 10) || 0;
  const bonus = Number.parseInt((await env.USAGE_KV.get(`bonus:${userId}:${utcDateKey()}`)) || "0", 10) || 0;
  const freeLeft = Math.max(0, freeLimit - used);

  return sendMessage(
    env,
    chatId,
    `📊 Bugünkü Hakların (UTC)\n• Ücretsiz kalan: ${freeLeft}/${freeLimit}\n• Reklam bonus hak: ${bonus}`,
    buildQuotaKeyboard(env, userId, freeLeft === 0 && bonus === 0)
  );
}

async function handleStart(env, chatId, userId) {
  const freeLimit = Math.max(1, Number.parseInt(env.MAX_DAILY_DOWNLOADS || "5", 10) || 5);
  const text =
    `👋 Hoş geldin!\n\n${BOT_DESCRIPTION}\n\n` +
    `🎁 Günlük ${freeLimit} ücretsiz indirme hakkın var. Bittiğinde reklam izleyerek +1 hak kazanabilir veya Stars ile abone olabilirsin.\n\n` +
    `📥 Herkese açık bir Instagram video bağlantısı gönder.`;
  return sendMessage(env, chatId, text, buildQuotaKeyboard(env, userId, false));
}

async function handleVideoRequest(env, chatId, userId, text) {
  const url = extractInstagramUrl(text);
  if (!url) {
    return sendMessage(env, chatId, INSTAGRAM_WARNING, buildQuotaKeyboard(env, userId, false));
  }

  let quota;
  try {
    quota = await checkAndConsumeQuotaKV(env, userId);
  } catch (err) {
    console.error("KV quota error:", err?.message || err);
    return sendMessage(env, chatId, "⚠️ Şu anda istek kontrolü yapılamıyor. Lütfen daha sonra tekrar dene.");
  }

  if (!quota.allowed) {
    return sendMessage(
      env,
      chatId,
      `⏳ Günlük ${quota.freeLimit} ücretsiz indirme hakkın doldu.\n\n` +
        `📺 Reklam izleyerek +1 hak kazanabilir veya ⭐ Stars ile sınırsız aboneliğe geçebilirsin.\n` +
        `Yeni ücretsiz haklar UTC gün değişiminde yenilenir.`,
      buildQuotaKeyboard(env, userId, true)
    );
  }

  const endpoint = buildRenderDownloadUrl(env);
  const apiKey = String(env.RENDER_API_KEY || "").trim();

  if (!endpoint || !isValidHttpsUrl(endpoint) || !apiKey) {
    try {
      await refundQuotaKV(env, quota);
    } catch {}
    return sendMessage(env, chatId, "❌ İndirme servisi şu anda yapılandırılmamış. Lütfen daha sonra tekrar dene.");
  }

  try {
    const response = await fetch(endpoint, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-API-Key": apiKey
      },
      body: JSON.stringify({ url, chat_id: Number(chatId) }),
      signal: AbortSignal.timeout(20000)
    });

    let result = {};
    try {
      result = await response.json();
    } catch {
      result = {};
    }

    if (response.status !== 202 || result.accepted !== true) {
      throw new Error(result.detail || result.error || `Render HTTP ${response.status}`);
    }

    const suffix = quota.subscriber
      ? " (Abonelik: Sınırsız)"
      : ` (Kaynak: ${quota.source === "bonus" ? "Reklam Bonus" : "Ücretsiz"}, Bonus kalan: ${quota.bonusRemaining})`;

    await sendMessage(
      env,
      chatId,
      `⏳ Instagram videon işleme alındı.${suffix}\n\nİndirme tamamlandığında video otomatik olarak gönderilecek.`,
      buildQuotaKeyboard(env, userId, false)
    );
  } catch (err) {
    console.error("Render request error:", err?.message || err);
    try {
      await refundQuotaKV(env, quota);
    } catch {}
    await sendMessage(env, chatId, "❌ İndirme isteği şu anda başlatılamadı. Lütfen biraz sonra tekrar dene.");
  }
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);

    if (request.method === "GET" && url.pathname === "/health") {
      return jsonResponse({
        status: "online",
        service: "Instagram Video Bot",
        supported_platform: "Instagram",
        tiktok_enabled: false
      });
    }

    if (request.method === "POST" && url.pathname === "/ad-reward") {
      return handleAdReward(request, env);
    }

    if (request.method !== "POST") {
      return jsonResponse({ status: "online", service: "Instagram Video Bot" });
    }

    const secret = String(env.TELEGRAM_WEBHOOK_SECRET || "").trim();
    if (secret && (request.headers.get("X-Telegram-Bot-Api-Secret-Token") || "") !== secret) {
      return jsonResponse({ error: "Unauthorized" }, 401);
    }

    let update;
    try {
      update = await request.json();
    } catch {
      return jsonResponse({ error: "Invalid JSON" }, 400);
    }

    try {
      const isFresh = await claimUpdateIdempotency(env, update?.update_id);
      if (!isFresh) return jsonResponse({ ok: true, duplicate: true });
    } catch {}

    if (update?.pre_checkout_query) {
      await telegramCall(env, "answerPreCheckoutQuery", {
        pre_checkout_query_id: update.pre_checkout_query.id,
        ok: true
      });
      return jsonResponse({ ok: true });
    }

    if (update?.callback_query) {
      const cq = update.callback_query;
      const chatId = cq.message?.chat?.id;
      const userId = cq.from?.id;
      if (cq.data === "sub:buy" && chatId) {
        await answerCallbackQuery(env, cq.id, "Stars faturası açılıyor...");
        await sendStarsInvoice(env, chatId);
      } else if (userId && chatId) {
        await answerCallbackQuery(env, cq.id);
      }
      return jsonResponse({ ok: true });
    }

    const message = update?.message || update?.edited_message;
    if (!message?.chat?.id || !message?.from?.id) return jsonResponse({ ok: true });

    const chatId = message.chat.id;
    const userId = message.from.id;

    if (message.successful_payment) {
      const payload = String(message.successful_payment.invoice_payload || "");
      const days = Math.max(1, Number.parseInt(payload.split(":")[2] || env.STAR_SUB_DAYS || "30", 10) || 30);
      const until = await activateSubscription(env, userId, days);
      await sendMessage(
        env,
        chatId,
        `🎉 Aboneliğin aktif! ${until.toISOString().slice(0, 10)} (UTC) tarihine kadar sınırsız indirebilirsin.`,
        buildQuotaKeyboard(env, userId, false)
      );
      return jsonResponse({ ok: true });
    }

    const text = String(message.text || message.caption || "").trim();
    if (!text) {
      await sendMessage(env, chatId, INSTAGRAM_WARNING, buildQuotaKeyboard(env, userId, false));
      return jsonResponse({ ok: true });
    }

    if (/^\/start(?:@\w+)?(?:\s|$)/i.test(text)) {
      await handleStart(env, chatId, userId);
      return jsonResponse({ ok: true });
    }

    if (/^\/status(?:@\w+)?(?:\s|$)/i.test(text)) {
      await handleStatus(env, chatId, userId);
      return jsonResponse({ ok: true });
    }

    if (/^\/help(?:@\w+)?(?:\s|$)/i.test(text)) {
      await sendMessage(
        env,
        chatId,
        `${BOT_DESCRIPTION}\n\nKomutlar: /start, /status\n📥 Açık Instagram video bağlantısı gönder.`,
        buildQuotaKeyboard(env, userId, false)
      );
      return jsonResponse({ ok: true });
    }

    await handleVideoRequest(env, chatId, userId, text);
    return jsonResponse({ ok: true });
  }
};
