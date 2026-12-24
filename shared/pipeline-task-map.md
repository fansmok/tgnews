# Карта выпуска

| Шаг | Исполнитель | Что делает | Результат |
|-----|-------------|------------|-----------|
| day | `pipeline.py day --compact` | Проверяет окружение, рекламу, переносы, расписание и пробуждения | При batch передаёт batch_id и slots, при idle конец |
| prepare | `pipeline.py prepare --compact --batch-id <id>` | Резерв, отбор, исходник, текст с гербами и репликой, проверка черновика без Kie | ready, approved, needs_copy или skipped |
| copy | fn-copy только при сбое Gemini | По copy-brief.md заполняет недостающие copy.json и/или voice.json | after_copy проверяет и собирает пост |
| critic | fn-critic на каждый ready | Проверяет текст и исходник. APPROVE_TEXT запускает подготовку обложки. Затем проверяет финальное изображение с новым кодом версии | PASS, REJECT или REWORK до двух раз, для замены один |
| release | `pipeline.py release --compact --batch-id <id>` | Повторно проверяет оба PASS, рекламу и доставку, ищет замены | При replacements вернуться к copy/critic и снова release. После завершения одна сводка |
| finish | Скрипт в составе release | Собирает инциденты, аудит и очищает старые прогоны | Только при fixer=needed запустить fn-fixer по fixer-brief.md |

Планы отдельных запусков лежат в `memory/batches/<id>.json`. Старый интерфейс без обоих флагов использует `memory/day-plan.json`. Поштучные scout, produce, publish и finish оставлены для ручной отладки.

Штатные ситуации no_news, feeds_down, gemini_down, rework_copy, rework_design, duplicate, abort_too_late и no_free_minute пишутся как expected. Три разных дня за семь в `memory/expected-noise.json` создают инцидент recurring.
