# Карта выпуска

| Шаг | Кто | Что внутри | Артефакты | Дальше только если |
|-----|-----|------------|-----------|--------------------|
| day | `pipeline.py day` | doctor, реклама, перенос из паузы, расписание; в работу только слоты, которым пора (утро — первая новость, дальше за 30 мин, перебития — за 30 мин до рекламы) | `memory/day-ads.json`, `memory/day-plan.json` | `status=batch` |
| prepare | `pipeline.py prepare` | на каждый слот из `slots`: open_post, lock_slot, fetch_news, pick_story; затем produce по 2 слота параллельно: write_copy, place_emoji, write_voice, render_caption ‖ fetch_photo, compose_photo, review_photo, validate_post; машинный FAIL — до 2 авто-rework | `story.json`, `copy.json`, `caption.html`, `design.json`, `machine.json`, `critic-brief.md` | `ready` или `needs_copy` |
| copy | Task `fn-copy` | только для `needs_copy` (Gemini упал), затем `after_copy` (emoji, голос, caption, карточка) | `copy.json` engine=cursor | — |
| critic | Task `fn-critic` | смысл, фото, гербы по `critic-brief.md` + картинка; вердикт `critic_verdict.py` | `critic.json` | PASS (REWORK → `pipeline.py rework`, до 2 раз) |
| release | `pipeline.py release` | publish всех PASS (validate --require-critic, refit под свежую рекламу), finish на всю пачку | `publish-result.json`, `fixer-brief.md` | `fixer=needed` → Task `fn-fixer` |

Поштучные `scout`, `produce`, `publish`, `finish` остались для отладки одного слота.

Штатные ситуации (`no_news`, `feeds_down`, `gemini_down`, `rework_copy`, `rework_design`, `duplicate`, `abort_too_late`, `no_free_minute`) пишутся с `category=expected`: в очередь инцидентов не идут и фиксера не будят. Счётчик — `memory/expected-noise.json`; та же ситуация 3 разных дня за 7 — инцидент `recurring` для фиксера.
