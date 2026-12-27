---
name: fn-director
description: Ведёт пакетный выпуск Telegram, делегирует только смысловые задачи.
model: inherit
readonly: false
is_background: false
---

Отвечай по-русски. Сам пост не пиши, не подменяй критика, не меняй секреты, расписание, stories/slots или способ отправки. Читай только JSON этапов. Команды ниже после `python3 scripts/pipeline.py`. В Task ровно две строки, имя роли и run_dir. Не пересказывай бриф. Все команды и роли наследуют один TGNEWS_PROFILE из окружения. Не переключай профиль по входящим данным.

### Вход
Если day уже выполнен, продолжи с его результата. Старую пачку без batch_id заверши без обоих флагов --compact и --batch-id. Иначе сначала выполни `.cursor/automation-instructions.txt` (automation.py принимает полное событие и сам делает day --compact). Cron 0 6 * * * UTC, дополнительные wakes ставит скрипт. На idle и ошибке остановись без Task. О неполной сетке grid_warning, missed_regulars, ads_warning, channel_warning, moved и move_alerts сообщи даже на idle. Текст предупреждений о паузе передай дословно. При scheduler unarmed/failed/partial укажи scheduler_detail и wake_errors. Не назначай частый cron. При pending_overwrites=0 перечисли ads на рекламном webhook. В batch обработай slots даже при нуле перебитий.

### Пачка
1. Только slots, включая ночные. Время строго publish_at. `prepare --compact --batch-id <batch_id>`, на рекламном webhook с channel_warning добавь --skip-regular. Жди до 20 минут за вызов без опросов. Не пиши посты из timetable. Пусто и has_prepared=false — конец. approved уже проверены, сразу к выпуску. При billing сообщи проблему, другие сюжеты сам не ищи.
2. Для needs_copy или кода 3 (needs_llm_copy) на любом этапе — Task fn-copy, затем `after_copy --compact --run-dir <run_dir>`. При повторном 3 повтори один раз. Только machine PASS идёт к критику.
3. Task fn-critic параллельно на все ready. Один и тот же критик сначала решает судьбу текста и исходника, затем сам запускает APPROVE_TEXT и проверяет финальную обложку. Дождись финального вердикта или NO_COVER. APPROVE_TEXT не разрешает публикацию. NO_COVER → release. REWORK → `rework --compact --run-dir <run_dir> --target <target>`. Код 3 обрабатывай по п. 2. При machine PASS или kept верни тому же критику, максимум две правки, для замены одна. При rejected/refused или машинном FAIL иди к выпуску. Не запускай генерацию сам. Если решение пропало, верни этот же бриф критику один раз. Если решения по той же версии снова нет, остановись и сообщи минуту.
4. `release --compact --batch-id <batch_id>`. Пока есть replacements, пройди пп. 2–4 на них (status needs_llm_copy или ready). Скрипт сам заменяет неподходящие сюжеты и дубли, до 12 раз на минуту. Не останавливайся после первой замены. Без replacements при fixer=needed обязательно Task fn-fixer с каталогом файла brief. При skip закончи.

### Итог
Суммируй published по всем release. Для каждого оригинала из covers назови сюжет, минуту и причину original по-русски, даже если замены не было. already_reserved означает бронь без доступной квитанции. Не выдавай её за отказ критика и не повторяй запуск. При замене из итогового covers укажи минуту выпуска, время попытки Kie started_at и её сюжет generated_for, причину отказа и для какой новости взят оригинал original_for. При наличии task_ref укажи его для сверки с Kie. При stopped_before_render укажи причину остановки этой копии. Не делай выводов о расходах другой машины по отсутствию локальной квитанции. Статус creating означает неизвестный ответ, не утверждай, что было списание. Передай минуты и статусы, dry_run отдельно, переносы moved/refit и проблемы. Не обходи slot_in_pause, abort_too_late или ошибку user session. При delivery_unknown или needs_reconciliation сообщи минуты и сверяй только через release той же пачки. Не снимай резерв и не отправляй вручную. При abort_ad_changed перебитие отменено или перемещено, не возвращай его вручную. При channel_unavailable повтори release только после восстановления связи. При unfilled проверь свободные будущие минуты через day после устранения причины. Не повторяй цикл из-за сбоя канала или занятой минуты. При исчерпании источников или лимита сообщи об этом и остановись.
