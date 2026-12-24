# Cloud runbook

Для именованных каналов используйте [комплект конкретной Automation](shared/automation.md). Ниже указаны настройки по умолчанию для football. Вход `scripts/automation.py` принимает полное тело события, проверяет профиль и вызывает день один раз. Установка зависимостей проверяет файлы офлайн, доступ к Telegram проверяется отдельно через `doctor.py --production`.

Репозиторий: **https://github.com/fansmok/tgnews** (ветка `main` для Automation).

Репозиторий клонируется в чистую Ubuntu VM. Зависимости ставит `.cursor/environment.json`. Секреты VM берёт из Cursor Dashboard, не из git.

Для защиты одной новости от повторной оплаты на разных VM настройте [общий резерв Kie](#защита-от-повторной-генерации-kie).

Первый запуск делайте вручную и с `PUBLISH_ALLOW=no`. Когда сухой прогон доходит до `publish-result.json` со статусом `dry_run`, переключайте секрет на `yes`.

Расписание cron на своей машине: каждые 15 минут с 09:00 до 23:59 МСК. Если cron в UTC, это `*/15 6-20 * * *`. Это расписание только для `cron_gate.sh`, не для Cloud Agent.

Automation по расписанию — один раз в 9:00 по Москве, cron `0 6 * * *` (поле в UTC). Его не переносят. Этот прогон записывает расписание и ставит отложкой только первую новость, обычно в 10:00. Реклама после неё может быть в любой час, а если она накрывает 10:00, новость сдвигается раньше, не раньше 8:00. Остальные минуты `day` сам откладывает вебхуком: агент просыпается за 30 минут до поста и за 30 минут до рекламы, а не каждые 15 минут. Для этого в секретах Dashboard нужны `QSTASH_TOKEN`, `CURSOR_AUTOMATION_WEBHOOK_URL` и `CURSOR_AUTOMATION_WEBHOOK_TOKEN`. Вебхук Make о новой рекламе по-прежнему будит агента сразу; если до перебитий больше 30 минут, скрипт ставит их на свою минуту.

1. Automation: триггер **Webhook** (реклама через Make и отложенные пробуждения постов) + один cron `0 6 * * *` UTC (9:00 МСК). Репозиторий `fansmok/tgnews`, ветка `main`, модель — самая дешёвая без длинного reasoning. Это расписание уже стоит, его не меняют. Каждые 15 минут агента не будить. Минуты постов скрипт ставит сам.

При изменении инструкций обновите в Automation оба поля. **Instructions** — `.cursor/automation-instructions.txt`, поле промпта запуска — `.cursor/automation-run-prompt.txt` (цепочка `day` → `prepare` → `fn-critic` → `release`).

Для **немедленного запуска после push**: Dashboard → Automation → **Run now** (ветка `main`, `PUBLISH_ALLOW=yes` в Secrets). Либо с Mac:

```bash
# в .env (не в git): CURSOR_AUTOMATION_WEBHOOK_URL и CURSOR_AUTOMATION_WEBHOOK_TOKEN
./scripts/trigger_cloud_automation.sh
```

Сценарий Make (каждый пункт обязателен — повторов на стороне Cursor нет):

- Триггер: Telegram Bot → Watch Updates тем ботом, который админ в канале рекламы. Типы: `channel_post` и `edited_channel_post` — исправленное время в посте тоже будит агента. Make сам ставит вебхук бота: `getWebhookInfo` у этого бота должен показывать адрес `hook.*.make.com`. Пустой адрес — сценарий выключен, реклама не приходит.
- Фильтр между триггером и HTTP (экономия токенов: пост без расписания не будит облачного агента). Условие — текст поста (то же выражение, что в `context`) «Matches pattern (case insensitive)»:

```text
\d{1,2}[:.\-]\d{2}|топ|перекрыва|без рекламы|рекламы нет|отмена
```

  Это ровно то, что читает `src/newsagent/ads.py`: время, «топ N минут», «перекрываем в…», отмена рекламы. Пост без этих слов скрипт всё равно не применил бы.
- Тело: Cursor принимает только JSON, текст поста — в поле `context`. Собирай модулем JSON → Create JSON, не руками: в тексте переносы строк и кавычки.

```json
{"context": "<ifempty(channel_post.text; ifempty(channel_post.caption; ifempty(edited_channel_post.text; edited_channel_post.caption)))>", "message_id": "<message_id>"}
```

- HTTP → Make a request: POST, заголовки `Authorization: Bearer <ключ>` и `Content-Type: application/json`, тело — результат Create JSON.
- На HTTP-модуль — обработчик ошибок Break: 3 попытки раз в минуту (ответ 503 или сеть). Для Project automation добавь заголовок `Idempotency-Key: <message_id>-<edit_date или date>`: повтор не запустит второго агента.

Отдельное unix-время не нужно: день берётся по Москве, часы в строках тоже московские. Пустой `{"source":"make"}` не несёт расписание, но агент всё равно перечитает канал рекламы сам.

Каждый запуск — новая VM без `memory/news.db`. `day` сначала сверяет слоты с отложкой и лентой канала новостей (Telethon): утренние посты видны, сетка заново не ставится, пост из паузы переносится. Без `TELEGRAM_STRING_SESSION` в секретах этого не будет — `day` вернёт `channel_warning`.

Пост в канале пишется так:

```text
Реклама сегодня
18:40
21-10 трансляция
```

Строка со временем начинается с `18:40` или `18-40`. Слово «трансляция» или «транса» в той же строке — правила трансляции: пауза 15 минут, второе перебитие ещё через 15 минут, третье не раньше чем через 1 час 30 минут.

2. Сохрани Automation, скопируй webhook URL и ключ. В `.env` на машине, где крутится cron (не в git):

```text
CURSOR_AUTOMATION_WEBHOOK_URL=
CURSOR_AUTOMATION_WEBHOOK_TOKEN=
```

3. Пока первый выпуск не дал `publish-result.json` со статусом `dry_run`, держи `PUBLISH_ALLOW=no`. Потом переключи секрет на `yes`.

### Cron на Mac (локально)

Репозиторий и `.env` должны быть на машине, которая крутит cron (сеть, `ADS_CHANNEL`, ключи Gemini/Kie для полного выпуска позже).

```bash
crontab -e
```

Каждые 15 минут, 09:00–23:59 **по Москве** (на Mac задай TZ в crontab):

```cron
CRON_TZ=Europe/Moscow
*/15 9-23 * * * /Users/fansmok/Desktop/NEWS-AGENT/scripts/cron_gate.sh
```

Лог: `memory/cron-gate.log`. Код выхода: `0` = слот готов, `2` = рано (idle), `1` = ошибка.

Уведомление на Mac, когда слот открылся. Cron не читает `~/.zshrc`, строка кладётся в `.env`:

```bash
NEWS_AGENT_NOTIFY_CMD=osascript -e "display notification \"Слот готов — открой Agent\" with title \"NEWS-AGENT\""
```

### VPS (Linux)

Тот же cron, путь к проекту и `python3` из venv:

```cron
CRON_TZ=Europe/Moscow
*/15 9-23 * * * cd /path/to/NEWS-AGENT && ./scripts/cron_gate.sh
```

На сервере нужны те же секреты, что локально (`.env` или переменные окружения). Рекламу можно подхватывать через `watch_ads.py` / `webhook_ads.py` отдельно.

**Важно:** `gate` только проверяет «пора ли готовить пост». Текст, критик и публикацию всё равно делает Agent в **новом чате** (~250k токенов) или отдельная автоматизация Cursor Cloud.

## Полностью в Cursor Cloud (без Mac и без своего cron)

Идея: репозиторий + секреты в [Cloud Agents](https://cursor.com/dashboard/cloud-agents), расписание — **Cursor Automation**, один прогон = облачная VM + агент по `agents/fn-director.md`. Публикация в Telegram идёт **с этой VM** (`publish.py`), не с вашего ноутбука.

### Что где крутится

| Часть | Где |
|-------|-----|
| `day` / `prepare` / `release` | Ubuntu VM Cloud Agent (`scripts/pipeline.py`) |
| Gemini, Kie, Telegram API | Запросы с VM по секретам Dashboard |
| **fn-critic**, fn-copy, fn-fixer | Subagent Task внутри того же Cloud Agent (токены **Included / Cloud Agents** в биллинге Cursor) |
| Утро 9:00 МСК и вебхук на минуту поста | Automation: cron `0 6 * * *` UTC + webhook |
| Установка deps | `.cursor/environment.json` → `install` + `doctor.py` |

Локальный Mac, `cron_gate.sh` и ручное открытие Cursor **не обязательны**, если Automation запускает агента по расписанию.

### Подготовка (один раз)

1. **Репозиторий** на GitHub или Origin, подключён к Cursor (ветка `main` / ваша рабочая).
2. **Dashboard → Cloud Agents → Secrets** — те же переменные, что в `.env.example` (`TELEGRAM_*`, `ADS_CHANNEL`, `GEMINI_*`, `KIE_*`, `PUBLISH_ALLOW`, `PUBLISH_BACKEND`, …). Секреты в git не класть.
3. **Первый прогон вручную** из Dashboard или Automation с `PUBLISH_ALLOW=no` — до `publish-result.json` со статусом `dry_run`. Потом `PUBLISH_ALLOW=yes`.
4. **Custom emoji / Premium** — если нужны гербы в посте: `PUBLISH_BACKEND=user` и `TELEGRAM_STRING_SESSION` в секретах; один раз локально `login_user.py`, строку сессии — в секреты.

### Automation (утро + webhook рекламы)

В Cursor: **Automations** → одна automation на выпуск:

| Поле | Что вставить |
|------|----------------|
| **Trigger 1** | Cron `0 6 * * *` UTC (9:00 МСК, один утренний запуск: расписание и первая новость). Уже стоит, не менять |
| **Trigger 2** | **Webhook** (Make → JSON с полем `context`, см. выше) |
| **Repo / branch** | `fansmok/tgnews`, `main` |
| **Instructions** | Целиком из **`.cursor/automation-instructions.txt`** |
| **Промпт запуска** | Целиком из **`.cursor/automation-run-prompt.txt`** |

Запускайте `python3 scripts/pipeline.py day --compact`. При `status=batch` сохраните `batch_id`. С ним выполните `prepare --compact --batch-id <id>` (до 20 минут), затем после проверок `release --compact --batch-id <id>`. В том же формате повторяйте release на заменах. План лежит в `memory/batches/<id>.json`. Если уже запущен старый day без идентификатора, закончите этот выпуск без обоих флагов.

Когда требуется `fn-copy`, он читает только `copy-brief.md`. Выполните `after_copy --compact --run-dir <run_dir>`. Критик проверяет каждый ready по брифу и изображениям и передаёт версию из первой строки в `critic_verdict.py --review`. Для исправления одной реплики указывает `--verdict REWORK --target fn-copy --voice-only` и замечание. Список approved уже согласован. При изменении материалов release вернёт пост на проверку.

Поштучные `scout`/`produce`/`publish` в Automation не использовать. Утро открывает день обычной новостью, обычно в 10:00 МСК; время слотов берётся из ответа `day`, руками его не переписывают. В том же ответе `wakes` — минуты, на которые скрипт уже поставил вебхук. Idle без готового слота агентов не зовёт.

Агент просыпается утром, на каждой минуте из `wakes` и когда Make присылает рекламу. Опрос каждые 15 минут не нужен.

Subagent **fn-critic** обязателен для publish. Director не пишет текст и не подменяет критика.

### Реклама и слоты

На каждом `gate` скрипт читает канал рекламы (нужны `ADS_CHANNEL` и доступ Telethon при закрытом канале). Отдельный `watch_ads.py` на VPS **не обязателен**, если Automation достаточно часто дергает `gate`. Мгновенный пересчёт сразу после поста в рекламе — опционально: свой маленький VPS с `webhook_ads.py` или редкий polling; Cloud Agent webhook для Telegram сам по себе не заменяет Telegram Bot API webhook без публичного URL.

### Токены и «холостые» прогоны

| Схема | Cursor-токены на «слот рано» |
|-------|------------------------------|
| `cron_gate.sh` на VPS/Mac | **0** (только Python) |
| Automation каждые 15 мин | **есть**: стартует Cloud Agent, даже если после `gate` одна строка и выход |

Посты после первого собираются за 30 минут до выхода. Утро в 9:00 по Москве одно, дальше `day` ставит вебхук ровно на нужную минуту. Опрос каждые 15 минут будит облачного агента вхолостую и тратит токены. `cron_gate.sh` на своей машине по-прежнему может звать вебхук только когда слот уже пора, без токенов на пустой проверке.

Посмотреть запросы Gemini по сохранённым выпускам можно командой `python3 scripts/optimize_pipeline.py --usage`. Поле `unmetered` указывает число попыток без данных о токенах. Сводка локальная, после очистки папок старые измерения исчезают. Для Composer используйте Usage Cursor.

### Что Automation не заменяет

- Смысл **fn-critic** — без LLM publish не пройдёт (так задумано в `AGENTS.md`).
- Gemini/Kie — отдельные ключи и квоты провайдеров, не путать с лимитом Composer в Cursor.


## Защита от повторной генерации Kie

Облачные запуски получают чистые копии репозитория. Локальная защита в `memory/kie-jobs/` работает между процессами с общим диском. Чтобы связать разные VM, добавьте в Dashboard Secrets два значения из одной базы Upstash Redis со включённой записью.

| Переменная | Значение |
|---|---|
| `KIE_REDIS_REST_URL` | HTTPS-адрес REST API базы |
| `KIE_REDIS_REST_TOKEN` | REST-токен с правами на `PING` и `MSETNX` |

Используйте одну базу для всех запусков профиля, включая ручные повторы. Токен QStash служит только для расписания. Отключите вытеснение ключей в Redis и не удаляйте ключи действующих сюжетов. Проверка `python3 scripts/doctor.py --production` выполняет `PING` при наличии настроек. Она не запускает генерацию. Проверьте право записи отдельно в настройках базы.

Перед созданием задачи одна команда [MSETNX](https://upstash.com/docs/redis/sdks/ts/commands/string/msetnx) резервирует идентификаторы сюжета. В базу уходят имя профиля, хеши и маркер `1`. Тексты, фотографии, ссылки и ID задач остаются в рабочей копии. Если резерв уже занят другой VM, повторный сюжет отклоняется. Если задан только один секрет или база не отвечает, платный запрос блокируется и действует правило недоступности генератора. При двух пустых настройках действует локальная защита.

Защита между VM действует с момента настройки общей базы на всех машинах. Старые задачи из удалённых VM в неё автоматически не попадают.
