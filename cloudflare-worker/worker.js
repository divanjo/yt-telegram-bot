// Cloudflare Worker: принимает вебхук Telegram и запускает GitHub Actions
// только тогда, когда пользователь прислал ссылку или нажал кнопку качества.
//
// Переменные окружения Worker (Settings -> Variables and Secrets):
//   TELEGRAM_BOT_TOKEN          (Secret)  токен от BotFather
//   TELEGRAM_WEBHOOK_SECRET     (Secret)  тот же секрет, что в setWebhook
//   GITHUB_TOKEN                (Secret)  fine-grained PAT с Contents: Read and write
//   GITHUB_REPO                 (Text)    owner/repo
//   TELEGRAM_ALLOWED_USER_IDS   (Text)    ID через запятую; пусто = доступ всем
//
// Команды /start, /help, /id и подсказки Worker отвечает сам, без запуска Actions.

const TELEGRAM_API = "https://api.telegram.org";
const CALLBACK_RE =
  /^dl:[A-Za-z0-9_-]{4,24}:(best|audio|video:(?:144|240|360|480|720|1080))$/;
const URL_RE = /https?:\/\//i;

const WELCOME_TEXT = [
  "👋 Привет! Я скачиваю видео и аудио с YouTube, TikTok, Instagram, X (Twitter), VK, Rutube и других сайтов, которые поддерживает yt-dlp.",
  "",
  "Как пользоваться:",
  "1. Пришли ссылку на ролик (можно вместе с текстом).",
  "2. Подожди 1–2 минуты — придут кнопки выбора качества.",
  "3. Нажми кнопку и подожди ещё 1–2 минуты — пришлю файл.",
  "",
  "Что важно знать:",
  "• файлы — до 48 МБ (лимит Telegram Bot API — 50 МБ);",
  "• только отдельные ролики: без плейлистов и прямых эфиров;",
  "• бот запускается только по твоему сообщению, поэтому ответ приходит не мгновенно.",
  "",
  "Команды: /help — подсказка, /id — твой Telegram ID.",
].join("\n");

const HELP_TEXT = [
  "📖 Как пользоваться ботом",
  "",
  "1. Пришли ссылку на видео. Например:",
  "https://www.youtube.com/watch?v=...",
  "https://www.tiktok.com/@user/video/...",
  "https://www.instagram.com/reel/...",
  "",
  "2. Подожди 1–2 минуты: GitHub Actions запустит бота, и он пришлёт кнопки:",
  "• «Лучшее» — самый подходящий по качеству файл до 48 МБ;",
  "• «1080p», «720p», «360p» — ограничение по качеству;",
  "• «MP3» — только звук в MP3 (192 кбит/с).",
  "",
  "3. Нажми кнопку и подожди ещё 1–2 минуты. Если выбранное качество не помещается в 48 МБ, бот сам попробует качество пониже.",
  "",
  "Ограничения:",
  "• плейлисты и прямые эфиры не поддерживаются;",
  "• Instagram, TikTok и YouTube могут требовать cookies для некоторых роликов;",
  "• бот не обходит DRM и платные подписки.",
  "",
  "Команды: /start — начать, /help — эта справка, /id — твой Telegram ID.",
].join("\n");

const NO_URL_TEXT = [
  "Пришли ссылку на видео — например, https://www.youtube.com/watch?v=...",
  "Я поддерживаю YouTube, TikTok, Instagram, X (Twitter), VK, Rutube и другие сайты, с которыми работает yt-dlp.",
].join("\n");

const QUEUED_TEXT =
  "⏳ Ссылка получена. Запускаю обработку — это занимает 1–2 минуты. " +
  "Кнопки выбора качества придут отдельным сообщением.";

const DISPATCH_FAILED_TEXT =
  "⚠️ Не удалось запустить обработку ссылки. " +
  "Проверь настройки Worker (GITHUB_REPO, GITHUB_TOKEN) и попробуй ещё раз позже.";

function accessDeniedText(userId) {
  return (
    "⛔ Доступ к боту ограничен.\n" +
    `Твой Telegram ID: ${userId}.\n` +
    "Попроси администратора добавить его в TELEGRAM_ALLOWED_USER_IDS."
  );
}

function sanitizeError(error) {
  const message = error && error.message ? error.message : String(error);
  return message.replace(/bot[0-9]+:[A-Za-z0-9_-]+/g, "bot<TOKEN>").slice(0, 300);
}

function timingSafeEqual(a, b) {
  if (typeof a !== "string" || typeof b !== "string") return false;
  const encoder = new TextEncoder();
  const left = encoder.encode(a);
  const right = encoder.encode(b);
  if (left.length !== right.length) return false;
  let diff = 0;
  for (let i = 0; i < left.length; i += 1) {
    diff |= left[i] ^ right[i];
  }
  return diff === 0;
}

// null = белый список не задан (доступ всем). Пустой Set = ошибка в списке (доступ никому).
function parseAllowedIds(raw) {
  if (raw === undefined || raw === null || String(raw).trim() === "") return null;
  const ids = new Set();
  for (const part of String(raw).trim().split(/[\s,;]+/)) {
    if (!part) continue;
    if (!/^[0-9]+$/.test(part) || Number(part) <= 0) return new Set();
    ids.add(Number(part));
  }
  return ids.size > 0 ? ids : new Set();
}

function isAllowed(env, userId) {
  const allowed = parseAllowedIds(env.TELEGRAM_ALLOWED_USER_IDS);
  return allowed === null || allowed.has(userId);
}

async function sendTelegram(env, method, payload) {
  const token = env.TELEGRAM_BOT_TOKEN;
  if (!token) {
    console.error("TELEGRAM_BOT_TOKEN is not configured");
    return;
  }
  try {
    const response = await fetch(`${TELEGRAM_API}/bot${token}/${method}`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    if (!response.ok) {
      console.error(`Telegram ${method} failed: HTTP ${response.status}`);
    }
  } catch (error) {
    console.error(`Telegram ${method} request failed: ${sanitizeError(error)}`);
  }
}

async function sendMessage(env, chatId, text) {
  await sendTelegram(env, "sendMessage", {
    chat_id: chatId,
    text,
    link_preview_options: { is_disabled: true },
  });
}

async function answerCallback(env, callbackQueryId, text, showAlert) {
  await sendTelegram(env, "answerCallbackQuery", {
    callback_query_id: callbackQueryId,
    text,
    show_alert: Boolean(showAlert),
  });
}

async function dispatchToGitHub(env, update) {
  const repo = String(env.GITHUB_REPO || "").trim();
  const token = String(env.GITHUB_TOKEN || "").trim();
  if (!/^[A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+$/.test(repo) || !token) {
    throw new Error("Worker misconfigured: GITHUB_REPO or GITHUB_TOKEN");
  }

  const response = await fetch(`https://api.github.com/repos/${repo}/dispatches`, {
    method: "POST",
    headers: {
      Authorization: `Bearer ${token}`,
      Accept: "application/vnd.github+json",
      "X-GitHub-Api-Version": "2022-11-28",
      "User-Agent": "yt-telegram-webhook-worker",
      "Content-Type": "application/json",
    },
    body: JSON.stringify({
      event_type: "telegram_update",
      client_payload: { update },
    }),
  });

  if (response.status !== 204) {
    const body = (await response.text()).slice(0, 200);
    throw new Error(`GitHub dispatch failed: HTTP ${response.status} ${body}`);
  }
}

async function handleMessage(env, update) {
  const message = update.message;
  if (!message || !message.chat || !message.from) return;

  const chat = message.chat;
  const user = message.from;
  if (user.is_bot || chat.type !== "private" || typeof message.text !== "string") {
    return;
  }

  if (!isAllowed(env, user.id)) {
    await sendMessage(env, chat.id, accessDeniedText(user.id));
    return;
  }

  const text = message.text.trim();
  const command = /^\/([A-Za-z0-9_]+)(?:@[A-Za-z0-9_]+)?(?:\s|$)/.exec(text);
  if (command) {
    const name = command[1].toLowerCase();
    if (name === "start") {
      await sendMessage(env, chat.id, WELCOME_TEXT);
      return;
    }
    if (name === "help") {
      await sendMessage(env, chat.id, HELP_TEXT);
      return;
    }
    if (name === "id") {
      await sendMessage(
        env,
        chat.id,
        [
          `👤 Твой Telegram ID: ${user.id}`,
          `💬 ID этого чата: ${chat.id}`,
          "",
          "Если бот работает по белому списку, добавь ID пользователя в TELEGRAM_ALLOWED_USER_IDS (в GitHub и в Worker).",
        ].join("\n"),
      );
      return;
    }
    await sendMessage(env, chat.id, NO_URL_TEXT);
    return;
  }

  if (!URL_RE.test(text)) {
    await sendMessage(env, chat.id, NO_URL_TEXT);
    return;
  }

  try {
    await dispatchToGitHub(env, update);
  } catch (error) {
    console.error(`Cannot dispatch message update: ${sanitizeError(error)}`);
    await sendMessage(env, chat.id, DISPATCH_FAILED_TEXT);
    return;
  }
  await sendMessage(env, chat.id, QUEUED_TEXT);
}

async function handleCallback(env, update) {
  const query = update.callback_query;
  if (!query || !query.from || query.from.is_bot) return;

  const user = query.from;
  if (!isAllowed(env, user.id)) {
    await answerCallback(env, query.id, "⛔ Доступ к боту ограничен.", true);
    return;
  }

  if (typeof query.data !== "string" || !CALLBACK_RE.test(query.data)) {
    await answerCallback(env, query.id, "Непонятная кнопка. Пришли ссылку заново.", true);
    return;
  }

  const message = query.message;
  if (!message) {
    await answerCallback(env, query.id, "Сообщение недоступно — пришли ссылку заново.", true);
    return;
  }
  if (!message.chat || message.chat.type !== "private" || message.chat.id !== user.id) {
    await answerCallback(env, query.id, "Эта кнопка доступна только в личном чате.", true);
    return;
  }
  // Одноразовый Action восстановит ссылку из текста этого сообщения.
  if (typeof message.text !== "string" || !URL_RE.test(message.text)) {
    await answerCallback(env, query.id, "Не вижу ссылку в сообщении. Пришли её ещё раз.", true);
    return;
  }

  try {
    await dispatchToGitHub(env, update);
  } catch (error) {
    console.error(`Cannot dispatch callback update: ${sanitizeError(error)}`);
    await answerCallback(
      env,
      query.id,
      "Не удалось запустить обработку. Попробуй ещё раз позже.",
      true,
    );
  }
  // При успехе не отвечаем на callback здесь: это сделает GitHub Action,
  // когда начнёт обработку (нужно для всплывающих подсказок о лимитах).
}

async function handleUpdate(env, update) {
  if (update.message) {
    await handleMessage(env, update);
  } else if (update.callback_query) {
    await handleCallback(env, update);
  }
}

export default {
  async fetch(request, env, ctx) {
    const url = new URL(request.url);
    if (request.method === "GET" && url.pathname === "/health") {
      return new Response("ok", { status: 200 });
    }
    if (request.method !== "POST" || (url.pathname !== "/" && url.pathname !== "")) {
      return new Response("Method Not Allowed", { status: 405 });
    }

    const expectedSecret = env.TELEGRAM_WEBHOOK_SECRET || "";
    const providedSecret = request.headers.get("X-Telegram-Bot-Api-Secret-Token") || "";
    if (!expectedSecret || !timingSafeEqual(providedSecret, expectedSecret)) {
      return new Response("Forbidden", { status: 403 });
    }

    let update;
    try {
      update = await request.json();
    } catch (error) {
      return new Response("Bad Request", { status: 400 });
    }
    if (!update || typeof update !== "object" || Array.isArray(update)) {
      return new Response("Bad Request", { status: 400 });
    }

    // Сразу отвечаем Telegram, а обработку (включая запуск GitHub Action)
    // выполняем в фоне, чтобы Telegram не делал повторные доставки.
    ctx.waitUntil(
      handleUpdate(env, update).catch((error) => {
        console.error(`handleUpdate failed: ${sanitizeError(error)}`);
      }),
    );
    return new Response("ok", { status: 200 });
  },
};
