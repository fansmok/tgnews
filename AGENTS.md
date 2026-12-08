# Football News Cloud Instructions

Язык работы: русский.

Механику выпуска делает `scripts/pipeline.py` (скрипты, без модели). Модель тратится только там, где нужен смысл:

```text
pipeline.py day       → idle: выход сразу, агентов не запускать
pipeline.py prepare   → все слоты: новость + текст Gemini + emoji + голос ‖ фото + карточка + авто-rework машинного FAIL
   needs_copy → Task fn-copy (Gemini недоступен) → pipeline.py after_copy
Task fn-critic        → на каждый ready, параллельно: PASS | REWORK (до 2 раз: pipeline.py rework --target …) | REJECT
   не PASS или duplicate → release готовит другую новость на ту же минуту (до 5 замен);
   replacements → критик и снова release, пока слот не вышел или лента не кончилась
pipeline.py release   → publish всех PASS + общий finish → fixer=needed: Task fn-fixer; skip: конец
```

Роли-агенты: `fn-director`, `fn-critic` (каждый выпуск), `fn-copy` (только если Gemini упал), `fn-fixer` (только при трудностях). Порядок и gates: `agents/fn-director.md`.

## Что считать ошибкой

- Director сам написал текст поста или сам вынес вердикт критика.
- Публикация без `critic.json` PASS и машинного PASS (`publish` проверяет сам).
- Сообщение ушло во время рекламной паузы или перебитие не на точную минуту `publish_at`.
- Опубликована новость, которая уже есть в `memory/news.db`.
- `release`/`finish` сказал `fixer=needed`, а `fn-fixer` не запущен. Штатные ситуации (нет новости, дубль, REWORK, Gemini/ленты недоступны) идут с `--category expected` и фиксера не будят, пока не повторятся 3 дня за неделю.
- В git попал секрет или отчёт о трудности с токеном.

## Пути

`agents/` и `skills/` — исходники, `.cursor/agents|skills/` — копии (после правки: `python3 scripts/sync_cursor_tree.py`). Контракты — `shared/`, скрипты — `scripts/`, память — `memory/`, инциденты — `memory/pipeline-fix-queue.md`.

## Секреты

Только Cursor Dashboard Secrets или локальный `.env`: `TELEGRAM_BOT_TOKEN`, `NEWS_CHANNEL_ID`, `ADS_CHANNEL`, `PUBLISH_ALLOW` (yes/no), `PUBLISH_BACKEND` (bot/user), `TELEGRAM_API_ID`, `TELEGRAM_API_HASH`, `TELEGRAM_STRING_SESSION`, `GEMINI_API_KEY`, `GEMINI_MODEL`, `KIE_API_KEY`, `KIE_MODEL`. В отчёты и handoff не писать.

## Правила контента и сетки (подробно — в `shared/`)

- Текст — близкий перевод (`shared/editorial-policy.md`), комментарий — отдельно (`shared/voice.md`). Оба пишет Gemini.
- 2 клуба в новости → 2 герба в начале заголовка.
- Новости — только публичные Telegram из `shared/sources.json` (`rss_enabled: false`; `max_age_hours`, при нехватке — `expand_age_hours`; если свежие уже заняты — чуть старше, до `deeper_age_hours`, вторая страница превью). RSS не читается. Сначала берётся свежий сюжет. Дубль и отказ редактора не останавливают поиск: следом идёт более старый пост с тех же каналов.
- Утро одним прогоном ставит обычный день: 4 поста (10:00, 13:30–14:30, 16:30–17:30, 19:30–20:30 МСК), отложкой. Первый пост всегда обычная новость, обычно в 10:00. Реклама после него может быть в любой час; если она накрывает 10:00 или поставила бы перебитие раньше новости, пост сдвигается раньше, не раньше 8:00.
- Вебхук — это новое сообщение в канале рекламы, не повтор утра. Посты канала рекламы за день складываются. Уже стоящий пост из паузы переносится той же отложкой (правка даты, не копия) на свободную минуту. Пустые перебития добавляются: обычная реклама — пауза 1 ч, затем +1ч и +1ч30м; «трансляция» и «транса» — пауза 15 мин, затем перебития +15м, +30м и +1ч30м; «топ N минут» / «перекрываем в ЧЧ:ММ» в посте меняют паузу (`shared/schedule-policy.md`).
- На каждую минуту слота выходит пост. Не подошёл сюжет (критик не PASS, дубль в канале) — скрипт ищет другую новость, в том числе чуть старше свежей. Пустой слот только если и в этом слое на каналах ничего не осталось.

## Отчёты о трудностях

Этапы `pipeline.py` сдают отчёты ролей сами. Агент-роль перед выходом:

```bash
python3 scripts/report_difficulty.py --run-dir <run_dir> --role <role> --status none
```

При сбое — `--status difficulty --severity … --summary … --recovered … --fix … --files …`.
