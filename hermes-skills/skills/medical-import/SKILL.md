---
name: medical-import
description: "Use when the owner sends a medical PDF or photo to import."
version: 4.3.0
author: Viktor Filatov (smalever), Hermes Agent
license: CC-BY-4.0
metadata:
  hermes:
    tags: [medical, vision, sqlite, confirmation]
    related_skills: [health-tracker, pdf-documents]
---

# Импорт медицинского документа

Единственный допустимый путь записи анализов и заключений в `health.db`. Контекст БД и Obsidian — в `health-tracker`.

Перед первым запуском собственного Python, диагностикой или тестами прочитай файловым инструментом `/opt/data/home/python-runtime.md`. До работы с БД загрузи `health-tracker`; до изменения Obsidian — `notes-vault` и `/notes/AGENTS.md`. Cross-skill references читай файловым инструментом из `/opt/data/skills-custom/health/health-tracker/references/`: `document-dedup-check.md` для шага 1, `vision-ocr-pitfalls.md` для фотографий и PNG-страниц резервного разбора.

## Workflow

1. **Источник и дубль.** Найди путь к исходному файлу: для входящих PDF и фото из Telegram плагин `telegram-multimodal` передаёт его в маркере `[document '<name>' saved at: <path>]` или `[image '<name>' saved at: <path>]` (файлы лежат в `/opt/data/cache/documents/` или `/opt/data/cache/images/`). Для локального файла используй переданный путь. Проверь, не дубль ли документ, по `health-tracker/references/document-dedup-check.md`.
2. **Распознавание.**
   - **Входящие PDF и фото из Telegram:** опирайся на текст, уже распознанный плагином `telegram-multimodal` (единая настройка `auxiliary.telegram_multimodal.model`); отдельной модели или повторной отправки PDF не требуется. Для фото при сомнительных/мелких фрагментах сверься с оригиналом по пути из маркера через `vision_analyze` и правила `vision-ocr-pitfalls.md`.
   - **Локальный PDF (не из Telegram) или сбой/превышение лимита плагина:** используй навык `pdf-documents` (`pdf_prepare.py` постранично: извлечение текста или рендер в PNG → `vision_analyze` с учётом `vision-ocr-pitfalls.md`).
3. **Черновик.** По распознанному тексту собери JSON для `lab` (анализы) или `doctor` (заключение) по схеме ниже. Покажи владельцу: дату, лабораторию/врача, все значения с единицами и референсами либо полный текст заключения; отдельно отметь неразборчивые и неуверенные поля. Ничего не угадывай и не используй старую БД как эталон. Если дата документа отсутствует или нечитаема, покажи имя файла и распознанный заголовок документа и запроси дату у владельца — до получения даты `YYYY-MM-DD` импорт блокирован.
4. Сохрани JSON-черновик в `/workspace/draft.json`. Это ещё не импорт и не подтверждение.
5. **Preview:**

```bash
PY=/opt/data/home/.venv/bin/python
CLI=/opt/data/skills-custom/health/health-tracker/scripts/medical_import.py
$PY $CLI lab --source /path/to/original.pdf --metadata-json /workspace/draft.json --dry-run
```

   Для заключения — `doctor` вместо `lab`. В `--source` передай путь к исходному файлу (из маркера кэша или `/workspace`; симлинки и файлы внутри `/opt/data/personal/health/documents/` отклоняются).
6. **Подтверждение черновика.** Покажи черновик и preview владельцу; после его явного одобрения выполни ту же команду с `--confirm`. Это содержательное подтверждение импорта, не повторный вопрос о разрешении записи. Для нового документа бэкап и хостовый снимок не нужны; исправление/замена истории — отдельная процедура из `health-tracker`.
7. Успех — только статус `created` или `duplicate`. Для `created` достаточно receipt, если CLI гарантирует проверку document ID и всех связанных строк после commit; повторные SELECT и запуск общего integrity-check тогда не нужны. Если такой гарантии нет, receipt неполон или результат неизвестен — проверь точный document ID и связанные строки read-only; не повторяй импорт вслепую.
8. Автоматическая синхронизация Obsidian отключена: существующий sync повреждает history и «Фокус недели». Данные остаются в `health.db`; отдельный sync пока disabled. Не запускай его после импорта.

## JSON анализов

```json
{"report_date": "YYYY-MM-DD", "lab_name": "Лаборатория", "source_message_id": "optional",
 "results": [{"test_type": "blood", "parameter": "Показатель", "value": 1.2, "unit": "ед",
              "ref_min": 1.0, "ref_max": 2.0, "is_critical": false}]}
```

## JSON заключения

```json
{"report_date": "YYYY-MM-DD", "doctor_name": "Врач", "specialization": "Специализация",
 "conclusion": "Полный подтверждённый текст", "source_message_id": "optional"}
```

## Ограничения

- Никаких ручных INSERT/UPDATE/DELETE из текста модели — только CLI (валидация, SHA-256, дубли, транзакция, read-back).
- Originals хранит CLI в `/opt/data/personal/health/documents/`.
- Исправление/удаление медицинских записей — отдельный точный scope и подтверждение (см. `health-tracker` → «Безопасность данных»).
