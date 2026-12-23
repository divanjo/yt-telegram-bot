# Telegram-бот для скачивания видео (yt-dlp) — запуск по ссылке, без 24/7

Бот принимает ссылку на видео и присылает файл прямо в Telegram. Скачивает видео и вытаскивает MP3 со всех сайтов, которые поддерживает [yt-dlp](https://github.com/yt-dlp/yt-dlp): YouTube, TikTok, Instagram, X (Twitter), VK, Rutube, Likee, Vimeo и тысячи других.

Главное отличие этой версии: **GitHub Actions не работает постоянно**. Бот просыпается только тогда, когда пришла ссылка или нажата кнопка, делает свою работу и завершается. В остальное время GitHub Actions не запущен.

---

## Как это работает

```text
Telegram (ссылка или нажатие кнопки)
        │
        ▼
Cloudflare Worker — бесплатный вебхук, работает постоянно
        │
        │ проверяет секрет Telegram и белый список,
        │ команды /start, /help, /id отвечает сам
        ▼
GitHub API: repository_dispatch (одно событие)
        │
        ▼
GitHub Actions: один короткий запуск
        │  checkout → ffmpeg → pip install → python bot.py --once
        │  обрабатывает ровно одно обновление и выходит
        ▼
Telegram Bot API: ответ, кнопки, отправка видео/MP3
```

- **Cron и `keepalive` больше не нужны** — в проекте нет запусков по расписанию.
- Обычные команды `/start`, `/help`, `/id` и ответы «пришли ссылку» обрабатывает сам Worker, не тратя минуты GitHub.
- Ссылка запускает **один** Action: он присылает сообщение с кнопками качества.
- Нажатие кнопки запускает **второй** Action: он скачивает файл, отправляет его и завершается.
- Если Action в этот момент уже выполняется, новые запуски идут параллельно — события не теряются.

### Можно ли было сделать это только силами GitHub?

Нет. GitHub Actions не умеет принимать входящие HTTP-запросы от Telegram и не может «проснуться» от сообщения в боте. Есть только два честных варианта:

1. Держать бота запущенным постоянно (опрос Telegram через `getUpdates`) — это старая схема с cron на 24/7.
2. Поставить перед GitHub маленький постоянный приёмник вебхуков — **Cloudflare Worker**. Он бесплатный, но требует отдельной регистрации в Cloudflare.

В этом проекте реализован второй вариант.

---

## Сначала честно: ограничения и компромиссы

- **Нужен бесплатный аккаунт Cloudflare** и один Worker. Без него схема «только по ссылке» не заработает.
- **Ответ приходит не мгновенно.** На каждый запуск GitHub Actions нужно ~1–2 минуты: запуск раннера, установка `ffmpeg` и зависимостей. Ссылка → кнопки ~1–2 минуты, нажатие кнопки → файл ещё ~1–2 минуты.
- **Команды работают сразу**, потому что их обрабатывает Worker, а не GitHub.
- **Репозиторий должен быть публичным.** На публичных репозиториях минуты GitHub Actions бесплатны. В приватном даётся 2000 минут в месяц, а каждый запуск расходует ~2–3 минуты.
- **Ссылка = два запуска Actions** (сообщение с кнопками + скачивание). Нажатие кнопки = один запуск. Команды и сообщения без ссылки = ноль запусков.
- **Лимит Telegram — 50 МБ на файл** через обычный Bot API. В проекте запас: файлы до 48 МБ. Видео больше 48 МБ скачать нельзя даже в минимальном качестве — только MP3 или ролик покороче.
- **Два секрета с доступом к GitHub и Telegram.** Токен бота и GitHub-токен хранятся в секретах Cloudflare Worker и GitHub, не в коде. GitHub-токен лучше выпустить fine-grained, только на этот репозиторий и только с правом `Contents: Read and write`.
- **YouTube может блокировать IP GitHub** сообщением «Sign in to confirm you're not a bot». Тогда помогают cookies (`YTDLP_COOKIES_BASE64`) и/или прокси (`YTDLP_PROXY`), но не всегда.
- **Правила GitHub.** Даже с запуском по событию GitHub Actions остаётся CI/CD-системой, а не хостингом. Для личного бота с белым списком риск невелик, но для большого числа пользователей или круглосуточной нагрузки лучше взять VPS.

Если всё это устраивает — идём дальше.

---

## Что умеет бот

- Принимает ссылку из личного чата (можно вместе с текстом).
- Присылает кнопки:
  - **✨ Лучшее (до 48 МБ)** — лучший вариант, который помещается в лимит;
  - **🎬 1080p / 720p / 360p** — ограничение по качеству (короткая сторона кадра, поэтому вертикальные видео 1080×1920 тоже работают);
  - **🎵 MP3 (аудио)** — звук в MP3, 192 кбит/с (если файл не влезает — бот автоматически снизит битрейт).
- Если видео не помещается в 48 МБ, автоматически пробует качество ниже.
- Предпочитает H.264 + MP4/AAC, чтобы Telegram показывал видео с превью и воспроизведением.
- Если Telegram не принимает файл как видео, отправляет тот же файл документом.
- Не хранит файлы после отправки: временный каталог удаляется.
- Поддерживает белый список пользователей, cookies сайтов и прокси.
- Не поддерживает плейлисты, прямые эфиры, DRM-защиту и обход платных подписок.

Команды в Telegram: `/start`, `/help`, `/id`. Их мгновенно обрабатывает Cloudflare Worker.

---

## Файлы проекта

```text
.
├── bot.py                              # Telegram-бот: --once (GitHub) и --poll (локально)
├── downloader.py                       # Выбор формата и скачивание через yt-dlp
├── cloudflare-worker/
│   └── worker.js                       # Вебхук Telegram → repository_dispatch в GitHub
├── requirements.txt                    # Зависимости для запуска
├── requirements-dev.txt                # + pytest для тестов
├── tests/                              # Тесты (57 штук, интернет не нужен)
├── .github/
│   └── workflows/
│       └── bot.yml                     # Один короткий запуск на одно событие
├── .gitignore
└── README.md
```

---

## Что понадобится

- Аккаунт Telegram.
- Аккаунт GitHub и **публичный** репозиторий с этим проектом.
- Бесплатный аккаунт Cloudflare ([dash.cloudflare.com](https://dash.cloudflare.com/sign-up)).
- Git для Windows (или GitHub Desktop) — по желанию, можно загрузить файлы через сайт.

---

## Шаг 1. Создай бота в Telegram

1. Открой [@BotFather](https://t.me/BotFather) и отправь `/newbot`.
2. Придумай имя (например, `My Video Saver`) и username, заканчивающийся на `bot` (например, `my_video_saver_bot`).
3. BotFather пришлёт токен вида `123456789:AAH...`. **Это пароль от бота.** Никому его не показывай, не вставляй в код и не коммить в Git.
4. Если токен утечёт — отправь BotFather `/revoke`, получи новый и обнови его в трёх местах: секрет GitHub, секрет Cloudflare Worker и команду `setWebhook`.

### Узнай свой Telegram ID

Он нужен для белого списка. Напиши боту [@userinfobot](https://t.me/userinfobot) или [@getmyid_bot](https://t.me/getmyid_bot) — они пришлют числовой ID вида `123456789`.

---

## Шаг 2. Создай репозиторий на GitHub и загрузи проект

1. Зайди на [github.com/new](https://github.com/new).
2. **Repository name:** например, `yt-telegram-bot`.
3. Выбери **Public**.
4. **Не** ставь галочки «Add a README file», «Add .gitignore», «Choose a license».
5. Нажми **Create repository**.

### Вариант А: через Git (рекомендуется)

В папке проекта открой PowerShell:

```powershell
git init -b main
git add .
git commit -m "Initial commit"
git remote add origin https://github.com/ТВОЙ_ЛОГИН/yt-telegram-bot.git
git push -u origin main
```

Если Git ещё не знает имя и email:

```powershell
git config user.name "Твоё Имя"
git config user.email "твой@email"
```

При первом `push` войди в GitHub через браузер.

### Вариант Б: через веб-интерфейс GitHub

1. В новом пустом репозитории нажми **uploading an existing file**.
2. Перетащи **все файлы и папки проекта**, включая `.github`, `.gitignore` и папку `cloudflare-worker`.
3. Нажми **Commit changes**.

После загрузки открой вкладку **Actions** — там должен быть воркфлоу **Telegram Bot**. Он не имеет кнопки `Run workflow` и не запускается по расписанию: только по событию от Worker.

---

## Шаг 3. Выпусти GitHub-токен для Worker

Worker должен уметь попросить GitHub запустить воркфлоу. Для этого нужен отдельный токен с минимальными правами.

1. GitHub → аватар → **Settings** → **Developer settings** → **Personal access tokens** → **Fine-grained tokens** → **Generate new token**.
2. **Token name:** например, `yt-telegram-worker`.
3. **Expiration:** выбери удобный срок (например, 90 дней или год). Поставь напоминание: когда токен истечёт, Worker перестанет запускать Actions, и его нужно будет заменить.
4. **Resource owner:** ты.
5. **Repository access:** **Only select repositories** → выбери свой репозиторий `yt-telegram-bot`.
6. **Repository permissions** → **Contents** → **Read and write**. Для `repository_dispatch` этого достаточно; остальные права не нужны.
7. Нажми **Generate token** и скопируй токен вида `github_pat_...` — он показывается один раз.

Этот токен будет храниться только в секретах Cloudflare Worker. В GitHub Secrets его класть не нужно.

---

## Шаг 4. Добавь секреты в GitHub

Репозиторий → **Settings** → **Secrets and variables** → **Actions** → **New repository secret**:

| Имя секрета | Обязателен | Что записать |
|---|---|---|
| `TELEGRAM_BOT_TOKEN` | **Да** | Токен от BotFather из Шага 1 |
| `TELEGRAM_ALLOWED_USER_IDS` | Очень желательно | Твой Telegram ID (или несколько через запятую: `111111111,222222222`) |
| `YTDLP_COOKIES_BASE64` | Нет | Cookies сайтов в base64 (см. раздел «Cookies») |
| `YTDLP_PROXY` | Нет | Прокси для yt-dlp, например `http://user:pass@host:port` |

Важно:

- Имена секретов должны совпадать **буква в букву**.
- Если `TELEGRAM_ALLOWED_USER_IDS` не заполнен, ботом сможет пользоваться любой, кто его найдёт. Обязательно заполни список.
- Этот же список ID нужно будет указать в переменных Cloudflare Worker (Шаг 5), чтобы чужие сообщения не запускали Actions.
- Права `Workflow permissions: Read and write` больше не нужны: воркфлоу ничего не коммитит.

### Необязательные настройки (Variables)

Их можно не задавать. Если хочешь изменить, открой **Settings → Secrets and variables → Actions → вкладка Variables → New repository variable**:

| Переменная | По умолчанию | Смысл |
|---|---|---|
| `MAX_CONCURRENT_DOWNLOADS` | `2` | Сколько загрузок идёт одновременно в одном запуске (1–8) |
| `USER_COOLDOWN_SECONDS` | `10` | Пауза между запусками загрузок одним пользователем |
| `MAX_ACTIVE_JOBS_PER_USER` | `2` | Сколько загрузок одного пользователя может идти одновременно |
| `LOG_LEVEL` | `INFO` | `DEBUG`, `INFO`, `WARNING` |

---

## Шаг 5. Создай Cloudflare Worker

Cloudflare Worker — это маленькая функция, которая постоянно слушает Telegram и запускает GitHub Actions. Бесплатный тариф Cloudflare Workers покрывает 100 000 запросов в день — для личного бота это с огромным запасом.

### 5.1. Создай Worker

1. Зайди на [dash.cloudflare.com](https://dash.cloudflare.com/) и войди (или зарегистрируйся бесплатно).
2. Слева открой **Workers & Pages** → **Create** → **Create Worker**.
3. Имя: например, `yt-telegram-webhook` → **Deploy**.
4. Нажми **Edit code** (или **Edit**).
5. Удали весь код-заготовку и вставь целиком содержимое файла [`cloudflare-worker/worker.js`](cloudflare-worker/worker.js).
6. Нажми **Deploy**.
7. Запомни адрес Worker — он выглядит так: `https://yt-telegram-webhook.ТВОЙ-СУБДОМЕН.workers.dev`. Если открыть `<адрес>/health` в браузере, должно появиться `ok`.

> Интерфейс Cloudflare иногда меняет названия кнопок. Ищи по смыслу: создать Worker → редактировать код → заменить код → Deploy → Settings → Variables and Secrets.

### 5.2. Сгенерируй секрет вебхука

Это отдельный пароль, которым Telegram будет подтверждать Worker, что запрос действительно от Telegram. Он не совпадает с токеном бота.

В PowerShell:

```powershell
-join ((1..32) | ForEach-Object { '{0:x2}' -f (Get-Random -Minimum 0 -Maximum 256) })
```

Скопируй полученную 64-символьную строку. Она понадобится в двух местах: в переменной Worker `TELEGRAM_WEBHOOK_SECRET` и в команде `setWebhook` на Шаге 6.

### 5.3. Добавь переменные и секреты Worker

В настройках Worker открой **Settings** → **Variables and Secrets** → **Add** и добавь:

| Имя | Тип | Значение |
|---|---|---|
| `TELEGRAM_BOT_TOKEN` | **Secret** | Токен от BotFather |
| `TELEGRAM_WEBHOOK_SECRET` | **Secret** | Строка из шага 5.2 |
| `GITHUB_TOKEN` | **Secret** | Fine-grained PAT из Шага 3 (`github_pat_...`) |
| `GITHUB_REPO` | Text | `ТВОЙ_ЛОГИН/yt-telegram-bot` |
| `TELEGRAM_ALLOWED_USER_IDS` | Text | Твой Telegram ID (тот же список, что в GitHub) |

После добавления нажми **Deploy**, чтобы изменения применились.

- Если `TELEGRAM_ALLOWED_USER_IDS` в Worker оставить пустым, Worker будет пересылать в GitHub сообщения от всех пользователей, а бот уже отклонит их по секрету GitHub. Это лишние запуски Actions — лучше держать списки одинаковыми.
- Если в списке опечатка (не цифры), Worker из соображений безопасности запретит доступ всем. Проверь значение, если бот вдруг пишет «Доступ ограничен» тебе самому.

---

## Шаг 6. Подключи вебхук Telegram к Worker

Выполни в PowerShell (подставь свои значения):

```powershell
$token = "123456789:AAH..."
$workerUrl = "https://yt-telegram-webhook.ТВОЙ-СУБДОМЕН.workers.dev/"
$webhookSecret = "СЕКРЕТ_ИЗ_ШАГА_5.2"

Invoke-RestMethod -Method Post -Uri "https://api.telegram.org/bot$token/setWebhook" -Body @{
  url = $workerUrl
  secret_token = $webhookSecret
  allowed_updates = '["message","callback_query"]'
  drop_pending_updates = "true"
}
```

Должно прийти `ok: True` и `Webhook was set`. Проверь настройку:

```powershell
Invoke-RestMethod "https://api.telegram.org/bot$token/getWebhookInfo" | ConvertTo-Json -Depth 5
```

В ответе должно быть:

- `url` — твой адрес Worker;
- `allowed_updates` — `message` и `callback_query`;
- `pending_update_count` — 0 или небольшое число;
- `last_error_message` отсутствует или пустой.

Если в `last_error_message` ошибка, Telegram не может достучаться до Worker — проверь адрес и что Worker задеплоен.

> После установки вебхука локальный запуск `python bot.py` в режиме опроса (`getUpdates`) перестанет получать сообщения. Для локальной отладки используй `--once` или сначала удали вебхук командой `deleteWebhook` (см. раздел «Локальный запуск»).

---

## Шаг 7. Проверь бота

1. Напиши боту `/start` — ответ должен прийти **сразу** (это Worker, GitHub не участвует).
2. Отправь ссылку на короткое видео, например с YouTube или TikTok.
3. Worker сразу ответит: «⏳ Ссылка получена. Запускаю обработку…».
4. Через 1–2 минуты придёт сообщение со ссылкой и кнопками качества.
5. Нажми, например, «720p» или «MP3». Через 1–2 минуты бот пришлёт файл, а сообщение с кнопками изменится на «✅ Готово: …».
6. Открой **Actions** в GitHub: там должно быть по одному запуску **Telegram Bot → Handle Telegram update** на ссылку и на нажатие кнопки. В логах job видно `Запуск: режим=одно обновление (--once)...`.

Если ответ на ссылку не пришёл за 3–4 минуты, смотри таблицу в разделе «Если бот не работает».

---

## Как это работает внутри (чтобы не было сюрпризов)

- **Worker** проверяет заголовок `X-Telegram-Bot-Api-Secret-Token`, тип чата (только личный), белый список и формат обновления. Затем вызывает GitHub API `repository_dispatch` с типом `telegram_update` и кладёт туда само Telegram-обновление.
- **GitHub Actions** запускает `python bot.py --once`. Скрипт читает обновление из переменной `TELEGRAM_UPDATE_JSON`, обрабатывает ровно один апдейт и завершается. `getUpdates` не используется вообще.
- **Кнопки качества.** При первом запуске бот отправляет сообщение, в тексте которого есть исходная ссылка, и кнопки с коротким `callback_data`. При нажатии кнопки приходит новый запуск; бот достаёт ссылку из текста сообщения с кнопками (`callback_query.message.text`). Поэтому состояние не нужно хранить между запусками, а кнопки работают, пока сообщение не отредактировано.
- **Команды** `/start`, `/help`, `/id` и ответы на сообщения без ссылки обрабатывает Worker, они не запускают GitHub Actions.
- **Параллельность.** У воркфлоу нет общей группы `concurrency`: два события одновременно запускают два независимых коротких job. Они не конфликтуют, потому что не опрашивают Telegram, а только вызывают методы Bot API.
- Не нажимай кнопку несколько раз подряд: каждое нажатие — отдельный запуск GitHub Actions и отдельная загрузка. Если что-то не пришло за 3–4 минуты, лучше проверь вкладку Actions, чем жать снова.
- **Чистый раннер.** Каждый запуск начинается с чистого окружения: файлы, cookies и логи не переезжают в следующий запуск. `yt-dlp` при каждом запуске обновляется до свежей версии.
- **Никакой базы данных и постоянного процесса нет.** Всё состояние на время обработки живёт в памяти одного запуска.

---

## Cookies: когда нужны и как добавить

Cookies нужны, если сайт требует вход или подтверждение «я не бот»:

- YouTube из GitHub Actions часто пишет `Sign in to confirm you're not a bot`, особенно для части видео и IP-адресов дата-центров;
- возрастные ограничения YouTube;
- некоторые ролики Instagram и TikTok;
- приватные видео, доступные только после входа.

**Важно:** cookies — это фактически доступ к твоему аккаунту. Используй отдельный (запасной) аккаунт, не публикуй cookies и не отправляй их никому. Cookies имеют срок жизни и иногда перестают работать — тогда экспортируй файл заново.

### Как получить `cookies.txt`

1. Войди в нужный сайт в браузере (например, YouTube или Instagram) под своим аккаунтом.
2. Установи расширение для экспорта cookies в формате Netscape, например **Get cookies.txt LOCALLY** (открытый исходный код). Осторожно с похожими поддельными расширениями.
3. На странице сайта нажми на расширение → **Export** → сохрани файл `cookies.txt`.
4. Проверь, что это текстовый файл, где строки разделены табуляцией и есть заголовок `# Netscape HTTP Cookie File`.

### Как закодировать в base64

Windows PowerShell:

```powershell
[Convert]::ToBase64String([IO.File]::ReadAllBytes("$PWD\cookies.txt")) | Set-Clipboard
```

Строка уже в буфере обмена — вставь её в секрет GitHub `YTDLP_COOKIES_BASE64` (Шаг 4). В Cloudflare cookies класть не нужно: их использует только бот в GitHub Actions.

Linux:

```bash
base64 -w0 cookies.txt
```

macOS:

```bash
base64 -i cookies.txt
```

Декодер в боте игнорирует переносы строк, так что можно вставлять и разбитую на строки base64-строку.

После добавления секрета в GitHub он применится к следующему запуску Action (то есть со следующей ссылки/кнопки). Перезапускать Worker не нужно.

### Прокси

Если сайт блокирует IP-адреса GitHub, можно указать прокси в секрете GitHub `YTDLP_PROXY`:

```text
http://ЛОГИН:ПАРОЛЬ@ХОСТ:ПОРТ
socks5://ЛОГИН:ПАРОЛЬ@ХОСТ:ПОРТ
```

Используй только свой прокси или оплаченный сервис; публичные прокси небезопасны и часто заблокированы сайтами. Прокси не гарантирует обход блокировок YouTube: иногда помогает только связка «cookies + хороший IP».

### Ограничения cookies

- YouTube может по-прежнему не пускать с IP GitHub даже с cookies — это ограничение со стороны YouTube, а не баг бота.
- Не используй cookies с чужих аккаунтов и не выкладывай их в репозиторий.
- В локальном запуске вместо base64 можно указать путь к файлу: `YTDLP_COOKIES_FILE=C:\путь\cookies.txt`.

---

## Обслуживание и обновления

### Обновить код бота

```powershell
git pull --rebase
git add .
git commit -m "Что изменил"
git push
```

Новый код подхватится со следующего запуска Action. Если хочешь поменять код Worker, открой его в Cloudflare → **Edit code** → вставь обновлённый `cloudflare-worker/worker.js` → **Deploy**.

### Обновить секреты

- **Секреты бота** (`TELEGRAM_BOT_TOKEN`, `TELEGRAM_ALLOWED_USER_IDS`, `YTDLP_COOKIES_BASE64`, `YTDLP_PROXY`) — в GitHub: **Settings → Secrets and variables → Actions**. Применятся со следующего запуска.
- **Секреты и переменные Worker** (`TELEGRAM_BOT_TOKEN`, `TELEGRAM_WEBHOOK_SECRET`, `GITHUB_TOKEN`, `GITHUB_REPO`, `TELEGRAM_ALLOWED_USER_IDS`) — в Cloudflare: Workers & Pages → твой Worker → Settings → Variables and Secrets. После изменения нажми **Deploy**.
- Если меняешь `TELEGRAM_ALLOWED_USER_IDS`, обнови его **и в GitHub, и в Worker**.
- Если переименовал репозиторий или аккаунт GitHub — обнови `GITHUB_REPO` в Worker.

### Заменить GitHub-токен (PAT)

Когда срок действия PAT подходит к концу:

1. Выпусти новый fine-grained token по Шагу 3.
2. Замени значение `GITHUB_TOKEN` в секретах Worker и нажми **Deploy**.
3. Старый токен удали в GitHub → Settings → Developer settings → Fine-grained tokens.

### Остановить бота

1. Удали вебхук, чтобы Telegram перестал слать обновления в Worker:

   ```powershell
   $token = "123456789:AAH..."
   Invoke-RestMethod -Method Post -Uri "https://api.telegram.org/bot$token/deleteWebhook"
   ```

2. В GitHub: **Actions → Telegram Bot → ⋯ → Disable workflow** (или удали/сделай приватным репозиторий).
3. В Cloudflare Worker можно удалить или очистить его переменные.
4. Если бот больше не нужен, отзови токен в BotFather командой `/revoke` и удали PAT.

### Если бот «завис» на середине загрузки

Каждый запуск ограничен 20 минутами в `bot.yml`. Если скачивание реально зависло, открой **Actions → Telegram Bot → нужный запуск → Cancel workflow** и пришли ссылку или нажми кнопку ещё раз.

---

## Локальный запуск и тесты (по желанию)

Понадобятся Python 3.12+ и `ffmpeg` в `PATH`.

```powershell
py -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements-dev.txt
```

### Тесты

Тесты не требуют интернета, Telegram-токена и Cloudflare; используется локальный HTTP-сервер и сгенерированное ffmpeg видео:

```powershell
python -m pytest -q
```

Ожидаемый результат: `57 passed`. Если `ffmpeg` не установлен, интеграционные тесты будут пропущены.

### Запуск в режиме опроса Telegram (как раньше)

Подходит для локальной отладки или VPS. **Сначала удали вебхук** (`deleteWebhook`), иначе Telegram не отдаёт обновления через `getUpdates`:

```powershell
$env:TELEGRAM_BOT_TOKEN = "123456789:AAH..."
$env:TELEGRAM_ALLOWED_USER_IDS = "123456789"
$env:BOT_MAX_RUNTIME_SECONDS = "0"
python bot.py
```

Пока запущен локальный опрос, не отправляй ссылки через Worker — одновременно должен работать только один способ получения обновлений. Чтобы вернуться к схеме с Worker, снова выполни `setWebhook` из Шага 6.

### Одноразовый режим вручную

Так работает GitHub Actions. Можно проверить обработку конкретного обновления без Telegram-сервера:

```powershell
$env:TELEGRAM_BOT_TOKEN = "123456789:AAH..."
$env:TELEGRAM_ALLOWED_USER_IDS = "123456789"
$env:TELEGRAM_UPDATE_JSON = '{"update_id":1,"message":{"message_id":1,"date":0,"chat":{"id":123456789,"type":"private"},"from":{"id":123456789,"is_bot":false,"first_name":"Test"},"text":"/id","entities":[{"type":"bot_command","offset":0,"length":3}]}}'
python bot.py --once
```

В реальном workflow эту переменную подставляет GitHub из события `repository_dispatch`.

---

## Если бот не работает: чек-лист

| Симптом | Что проверить |
|---|---|
| `/start` отвечает сразу, а на ссылку приходит «⏳ Ссылка получена», но кнопок нет 3+ минуты | Открой **Actions → Telegram Bot**: появился ли запуск? Если нет — проверь `GITHUB_REPO`, срок действия и права `GITHUB_TOKEN` (нужно `Contents: Read and write` на этот репозиторий). Если запуск красный — открой логи job. |
| На ссылку вообще нет ответа, даже «⏳» | `getWebhookInfo`: есть ли `last_error_message`? Совпадает ли `TELEGRAM_WEBHOOK_SECRET` в Worker с `secret_token` при `setWebhook`? Worker задеплоен и доступен по `/health`? |
| Worker пишет в логах `Forbidden` | Не совпадает `TELEGRAM_WEBHOOK_SECRET` и секрет из `setWebhook`. Сгенерируй новый секрет, обнови Worker и снова вызови `setWebhook`. |
| Сообщение «⚠️ Не удалось запустить обработку ссылки» | Worker не смог вызвать GitHub API. Проверь `GITHUB_REPO` (точно `логин/репозиторий`), `GITHUB_TOKEN`, его срок и права. Смотри логи Worker в Cloudflare. |
| Кнопки пришли, но после нажатия ничего нет 3+ минуты | Открой Actions: есть ли новый запуск? В логе — ошибка токена бота или лимита? Эта кнопка могла быть от старого сообщения без ссылки в тексте — пришли ссылку заново. |
| `403` / `404` от GitHub в логах Worker | PAT просрочен, отозван, выдан не на тот репозиторий или без прав `Contents: Read and write`. Выпусти новый (Шаг 3) и замени `GITHUB_TOKEN`. |
| «Доступ к боту ограничен» у тебя самого | Твой ID не в `TELEGRAM_ALLOWED_USER_IDS` в GitHub или в Worker. Обнови оба списка. |
| `/start`, `/help`, `/id` работают, а ссылки нет | Проблема в связке Worker → GitHub: смотри строки выше про `GITHUB_TOKEN`, `GITHUB_REPO` и логи Worker. |
| `Conflict: can't use getUpdates method while webhook is active` | Ты запустил локальный `python bot.py`, а вебхук ещё установлен. Удали вебхук или используй `--once`. |
| «Сайт требует подтвердить, что ты не бот» | Добавь cookies (`YTDLP_COOKIES_BASE64`) и/или прокси (`YTDLP_PROXY`) в секреты GitHub. Если не помогло — IP GitHub заблокирован сайтом; поможет только другой IP/VPS. |
| «Сайт требует вход» / «приватное видео» / возрастное ограничение | Нужны cookies сайта в секрете `YTDLP_COOKIES_BASE64`. |
| «Это плейлист» | Пришли ссылку на один конкретный ролик (в YouTube лучше без параметра `list=`). |
| «Прямые эфиры не поддерживаются» | Дождись окончания трансляции и пришли ссылку на запись. |
| «Видео не помещается в лимит 48 МБ» | Выбери MP3 или ролик покороче. Ограничение Bot API 50 МБ нельзя обойти в облаке GitHub без собственного локального Bot API сервера. |
| «Telegram не принял файл» | Файл слишком большой, неверный формат или сбой загрузки. Попробуй ещё раз, выбери качество ниже или MP3. |
| Долго нет ответа на ссылку | 1–2 минуты на запуск раннера и установку зависимостей — это нормально. Если больше 5 минут, проверь Actions и логи Worker. |
| Workflow не видно во вкладке Actions | Не загрузилась папка `.github/workflows` или Actions отключены в настройках репозитория. |
| В логах Actions `TELEGRAM_UPDATE_JSON не является корректным JSON` | Worker или GitHub передали повреждённое событие. Проверь версию `worker.js` в Cloudflare и обнови её из репозитория. |

Полезные команды:

```powershell
# Проверить вебхук
Invoke-RestMethod "https://api.telegram.org/bot$token/getWebhookInfo" | ConvertTo-Json -Depth 5

# Удалить вебхук (например, перед локальным запуском)
Invoke-RestMethod -Method Post -Uri "https://api.telegram.org/bot$token/deleteWebhook"

# Проверить Worker (должно быть "ok")
Invoke-RestMethod "https://yt-telegram-webhook.ТВОЙ-СУБДОМЕН.workers.dev/health"
```

---

## Настоящий 24/7 без GitHub Actions

Если перезапуски, задержки и политика GitHub не подходят, тот же проект можно запустить на машине, которая работает круглосуточно:

- бесплатный VPS (например, Oracle Cloud Always Free — требуются карта для верификации и свободные ресурсы в регионе);
- Raspberry Pi или старый компьютер с Linux;
- любой недорогой VPS.

Там достаточно установить Python 3.12+, `ffmpeg`, выполнить `pip install -r requirements.txt`, прописать переменные окружения (`TELEGRAM_BOT_TOKEN` и остальные) и запускать `python bot.py` (режим опроса Telegram) через `systemd` или Docker. Cloudflare Worker и GitHub Actions при этом не нужны. Ограничение 48 МБ останется, потому что оно связано с Bot API, а не с GitHub.

---

## Правовая заметка

Скачивай только тот контент, на который у тебя есть право, и соблюдай авторские права, правила сайтов и законодательство своей страны. Бот не обходит DRM, платные подписки и приватность чужих аккаунтов.
