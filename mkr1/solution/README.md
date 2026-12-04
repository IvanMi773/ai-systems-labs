# journal-ocr (MKR1 solution)

Скрипт, який перетворює фотографії рукописних сторінок у Markdown-нотатки Obsidian.

- бере всі фото з теки-вхідної скриньки, які ще не оброблялись (sha256 + стан),
- розпізнає рукописний текст мультимодальною моделлю **Gemini** через **OpenCode Console** (модель за замовчуванням `gemini-3.8-flash`),
- пише нотатку у vault з YAML-frontmatter, статусом `unreviewed` і попередженням, якщо в тексті є `[?]`,
- переносить оброблене фото в `_done/`, невдале — в `_failed/`, надсилає нотифікацію (Termux),
- веде лог прогонів із вартістю у `~/.local/state/journal-ocr/runs.jsonl`.

Рішення одного рівня (Prompt/AI API): один запит на сторінку з суворим OCR-промптом.

## Вимоги

- Python 3.9+ (використовується лише стандартна бібліотека — нічого ставити через pip не треба).
- POSIX-система: Linux, macOS або Android/Termux. На Windows — через WSL (скрипт використовує `fcntl` для блокування від паралельних запусків).
- Ключ OpenCode Console: https://opencode.ai/console
- Обсидіан (або будь-яка тека — нотатки це звичайні `.md`).

## Налаштування (спільне)

Конфігурація читається з `~/.config/journal-ocr/env` (рядки `KEY=VALUE`, можна з `export`), потім зі змінних середовища; змінні середовища мають пріоритет.

```bash
mkdir -p ~/.config/journal-ocr
cp env.example ~/.config/journal-ocr/env
chmod 600 ~/.config/journal-ocr/env
$EDITOR ~/.config/journal-ocr/env
```

| Змінна | Обов'язкова | За замовчуванням | Призначення |
|---|---|---|---|
| `OPENCODE_API_KEY` | так | — | ключ OpenCode Console |
| `OPENCODE_MODEL` | ні | `gemini-3.8-flash` | id моделі |
| `OPENCODE_URL` | ні | `https://opencode.ai/inference/openai/v1/chat/completions` | endpoint |
| `JOURNAL_INBOX` | так* | `/storage/emulated/0/Pictures/Journal-Inbox` | тека, яку скануємо |
| `OBSIDIAN_VAULT` | так | — | корінь vault |
| `JOURNAL_NOTES_DIR` | ні | `Inbox/Journal` | підтека для нотаток |
| `MAX_PAGES_PER_RUN` | ні | `10` | ліміт сторінок за прогін |
| `DAILY_PAGE_CAP` | ні | `100` | денний ліміт сторінок |

\* на десктопі шлях за замовчуванням — андроїдний, тому його треба задати явно.

Перевірка конфігурації:

```bash
python3 main.py check
```

## Десктоп (Linux / macOS / WSL)

```bash
mkdir -p ~/Pictures/Journal-Inbox
# у ~/.config/journal-ocr/env:
#   JOURNAL_INBOX=$HOME/Pictures/Journal-Inbox
#   OBSIDIAN_VAULT=$HOME/Documents/obsidian-vault

python3 main.py check
python3 main.py scan --dry-run                    # що буде оброблено
python3 main.py scan --only path/to/photo.jpg     # одна сторінка, для перевірки
python3 main.py scan                              # усе з черги
```

Cron, наприклад кожні 15 хвилин:

```cron
*/15 * * * * /usr/bin/python3 /path/to/solution/main.py scan >> $HOME/.local/state/journal-ocr/cron.log 2>&1
```

## Android / Termux

```bash
pkg install python termux-api
termux-setup-storage        # дати доступ до Pictures

mkdir -p ~/.config/journal-ocr
cp env.example ~/.config/journal-ocr/env && chmod 600 ~/.config/journal-ocr/env
# у env на телефоні:
#   OBSIDIAN_VAULT=/storage/shared/Documents/obsidian-vault
#   JOURNAL_INBOX=/storage/emulated/0/Pictures/Journal-Inbox

python3 main.py check
python3 main.py scan
```

Нотифікації про результат надсилаються через `termux-notification` (пакет `termux-api`); якщо його немає, скрипт просто тихо пропускає нотифікацію.

Автозапуск — один із двох варіантів:

1. `termux-job-scheduler` (Android, переживає перезавантаження):

   ```bash
   cat > ~/bin/journal-ocr.sh <<'EOF'
   #!/data/data/com.termux/files/usr/bin/bash
   mkdir -p ~/.local/state/journal-ocr
   exec >>~/.local/state/journal-ocr/cron.log 2>&1
   termux-wake-lock
   python3 ~/path/to/solution/main.py scan
   termux-wake-unlock
   EOF
   chmod +x ~/bin/journal-ocr.sh
   termux-job-scheduler --script ~/bin/journal-ocr.sh --period-ms 900000 --persisted true
   ```

2. `termux-services` + `cronie` (класичний crontab):

   ```bash
   pkg install termux-services cronie
   # повністю перезапустити Termux, щоб з'явився $SVDIR
   sv-enable crond && sv up crond
   crontab -e   # */15 * * * * $HOME/bin/journal-ocr.sh
   ```

## Повторна обробка невдалих сторінок

Сторінка, яка не вдалася 3 прогони поспіль, переноситься в `JOURNAL_INBOX/_failed/` і більше не обробляється. Щоб повернути її в чергу:

```bash
python3 main.py retry
python3 main.py scan
```

`retry` повертає файли з `_failed/` у вхідну теку, чистить їхній стан (щоб не спрацював захист від дублікатів) і скидає лічильники спроб для сторінок, що ще чекають у черзі.

## Де що лежить

| Шлях | Що це |
|---|---|
| `$OBSIDIAN_VAULT/Inbox/Journal/YYYY-MM-DD HHMMSS.md` | готові нотатки |
| `$JOURNAL_INBOX/_done/YYYY-MM/` | оброблені оригінали |
| `$JOURNAL_INBOX/_failed/YYYY-MM/` | сторінки, що не вдалося розпізнати |
| `~/.local/state/journal-ocr/state.json` | стан: sha256 → нотатка, лічильники спроб, денний ліміт |
| `~/.local/state/journal-ocr/runs.jsonl` | історія прогонів: файли, вартість, помилки |
| `~/.local/state/journal-ocr/cron.log` | stdout/stderr, якщо запускається з cron |

## Обмеження

- Формати: JPEG, PNG, WebP, GIF. HEIC з iPhone треба конвертувати.
- Один файл = одна сторінка; PDF не підтримується.
- Файли більші за 18 MiB відхиляються (попередньо зменшуйте).
- Розпізнавання недетерміноване: інколи модель відповідає «міркуваннями» замість тексту. Скрипт це детектує, робить один повторний запит із жорсткішим промптом, а якщо не допомогло — не пише нотатку, а переносить сторінку в `_failed/`.
- Нотатки створюються зі статусом `unreviewed`: текст слід звіряти з оригіналом, особливо місця, позначені `[?]`.

## Типові помилки

| Симптом | Причина |
|---|---|
| `HTTP 401` | невірний `OPENCODE_API_KEY` |
| `HTTP 402` | закінчились кошти на OpenCode Console |
| `HTTP 404` | модель не існує / не включена |
| `HTTP 403` | у ключа немає доступу до моделі |
| `content_filter` / сторінка в `_failed` | відмова фільтрів; перевірте сторінку вручну |
