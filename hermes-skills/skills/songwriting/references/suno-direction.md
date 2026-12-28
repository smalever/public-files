# Режиссура и промптинг для Suno

Справочник для финальной сборки трека в Suno: стиль, исключения, режиссёрские ремарки под разные жанры, русская фонетика и работа с длинными текстами.

---

Используй справочник по выбору пользователя. Подготовка промпта сама по себе не разрешает отправку текста, аудио или настроек во внешний сервис.

## 1. Конструктор `Style of Music`

Описывать не просто ярлык жанра, а **звуковую картину и динамическую дугу трека**. Без имён артистов и торговых марок — описывать само звучание.

Формула:
1. **Жанр и фактура** (можно смешивать два контрастных, например `dark folk trip-hop`, `cinematic blues-rock`).
2. **Темп и такт** (`78 BPM, 6/8 slow sway` или `112 BPM, 4/4 driving post-punk`).
3. **Инструменты и продакшн** (конкретные тембры: `warm felt piano`, `dry punchy drums`, `analog synth bass`, `raw live room sound`).
4. **Вокальная персона** (не просто `male vocals`, а характер: `weathered Russian baritone, intimate close-mic raspy delivery, subtle grit, emotionally restrained in verses, raw belted intensity in chorus`).
5. **Динамическая дуга** (`Starts sparse with solo acoustic guitar and spoken-word intimacy, builds tension with low cello and muted kick, erupts in the final chorus with full band and backing harmonies, ends stripped back to a single fading chord`).

### `Exclude Styles` и настройки
- В `Exclude Styles` явно отсекать лишнее, куда Suno любит скатываться в выбранном жанре (например: `autotune, EDM drop, glossy pop, hyper-compressed vocals, cheerful major pop, trap hi-hats`).
- Если пользователь предоставил настройки собственного трека, используй их как отправную точку: `Style of Music`, `Exclude Styles` и доступные ползунки. Не заимствуй узнаваемую мелодию или хук из чужого референса.

---

## 2. Режиссёрские ремарки в `[квадратных скобках]`

Односложные теги (`[Sad]`, `[Emotional]`, `[Gritty]`) на длинных треках дают ровный монотонный бубнёж. Вместо них перед блоками ставить **одну ёмкую режиссёрскую ремарку** (действие голоса + динамика + инструмент).

Примеры под разные жанры:
- **Длинный речитатив / spoken word / трип-хоп:**
  `[Verse 1: close-mic low spoken delivery over sparse dark piano, drums muted]`
  `[Verse 2: kick and deep bass enter, voice tighter, slight rasp on last line]`
  `[Bridge: beat drops out completely, raw whispered confession, single sustained cello note]`
- **Баллада / романс / акустика:**
  `[Verse 1: intimate soft baritone, fingerpicked acoustic guitar, unhurried phrasing]`
  `[Chorus: voice opens up, warm strings swell, sustained melodic notes]`
  `[Outro: instruments fade to solo piano, fragile half-whisper, long silence]`
- **Русский рок / пост-панк / гранж:**
  `[Verse 1: dry deadpan vocals, driving bassline and tight snare, restrained tension]`
  `[Pre-Chorus: guitars build distortion, vocal climbs in pitch]`
  `[Chorus: explosive full-band crash, raw strained vocals, anthemic energy]`
- **Блюз / джаз-нуар:**
  `[Verse 1: smoky laid-back vocal behind the beat, brushed drums, upright bass]`
  `[Instrumental Break: weeping muted trumpet solo, slow 6/8 groove]`
- **Неофолк / эпика:**
  `[Verse 1: steady storytelling vocal, low frame drum and acoustic strumming]`
  `[Final Chorus: deep backing choir joins, heavy tribal percussion, soaring climax]`

Правила ремарок:
- Не противоречить себе в одном блоке (`[Whispered]` + `[Explosive]` вместе сбивают модель).
- Не перегружать блок тегами — одна связная режиссёрская фраза работает лучше пяти разрозненных ярлыков.
- **Смена подачи внутри длинного блока:** дели по естественным границам фразы; добавляй новую ремарку там, где меняются динамика, ритм или состав инструментов.
- Вставлять короткие инструментальные передышки (`[Short Instrumental Pause]`, `[4-bar Piano Interlude]`) между тяжёлыми смысловыми блоками, чтобы трек дышал.

---

## 3. Русская фонетика для Suno

AI-вокалист не читает смысл — он озвучивает текст по написанию. Ошибки произношения потом «впекаются» в трек, поэтому править их до генерации:

- **`ё` всегда явно** — иначе Suno читает как `е` и ломает рифму/смысл.
- **Числа и аббревиатуры писать словами:** `24/7` → `двадцать четыре на семь`, `МЧС` → `эм-че-эс`.
- **Паузы и интонация:** многоточие `...` даёт драматическую паузу; тире `—` фиксирует резкий смысловой стык; пустая строка между строфами даёт музыкальный вдох.
- **Усиление и протяжка:** `КАПС` на ключевом слове повышает напор/громкость; растяжка гласной (`не-е-ет`, `да-а-а`) подсказывает длинную ноту — использовать точечно, не злоупотреблять.
- **Спорные ударения и омографы** (например, *за́мок / замо́к*): при необходимости отмечай ударные гласные комбинирующим знаком `U+0301`. Проверяй длину уже после разметки: знак добавляет кодовую точку.

---

## 4. Лимиты и Extend

- **Точный подсчёт:** сначала проверь текущие ограничения выбранного режима для Lyrics и Style of Music. Считай весь текст, ремарки и переносы строк; оставь небольшой запас.
- **Если чуть не влезает:** сжимать формулировки `[ремарок]`, не трогая ни одного слова песни.
- **Если не влезает даже со сжатыми ремарками:** не резать текст — разделить на два шага через **Extend**:
  1. Найти естественную границу (после припева, инструментального проигрыша или смены части).
  2. На шаге Extend сохранить тот же `Style of Music` (или явно описать переход динамики во второй части), чтобы стиль и голос не поплыли на стыке.
