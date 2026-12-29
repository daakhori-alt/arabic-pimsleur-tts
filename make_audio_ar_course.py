#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
make_audio_ar_course.py — озвучка курса «Арабский (MSA) по Пимслеру» (Termux / Linux).

Источник текста: один или несколько HTML-файлов курса (arabic_course.html,
arabic_course_2.html, arabic_course_3.html …) с блоком <script id="course">:
{"start":11,"lessons":[{"t":"Тема","p":[["арабский","русский"], ...]}, ...]}.
Номера уроков сквозные: start + порядковый номер (1–10, 11–20, 21–30).
Каждый HTML озвучивается в свою подпапку: <out>/arabic_course_2/ и т. д.

Для каждого урока делает mp3 в нужных режимах (--mode):
  ar     — только арабский (слушаете и повторяете в паузах);
  ar_ru  — арабский + русский диктор («Как сказать: …?» → пауза → ответ);
  listen — только арабский, каждая фраза один раз, минимальные паузы (для прослушивания).

Структура урока (как в оригинальном скрипте для хинди):
  1) весь разговор целиком;
  2) каждая фраза: медленно → обратная сборка кусками с конца → целиком;
     после неё вспоминание фраз на 1, 3 и 7 назад (растущий интервал);
  3) повторение всех фраз с конца;
  4) разговор ещё раз.

БЕЗОПАСНОСТЬ ЧУЖИХ ФАЙЛОВ:
  * временные файлы — только в подпапке  <TMP>/ac/  и только  ac__*;
  * удаляются лишь собственные ac__* файлы из этой подпапки;
  * готовые файлы: ac_L11_ar.mp3, ac_L11_ar_ru.mp3, ac_course_ar.mp3 …
    существующий файл не перезаписывается (без --force);
  * mp3: моно, 24 кГц, 32 кбит/с; запись через *.part и переименование.

Установка в Termux (один раз):
  pkg update && pkg install python ffmpeg
  pip install edge-tts

Примеры (из папки, где лежат этот файл и arabic_course.html):
  python make_audio_ar_course.py --dry-run                       # все arabic_course*.html
  python make_audio_ar_course.py arabic_course_2.html arabic_course_3.html
  python make_audio_ar_course.py --lessons 11-13 --mode ar_ru
  python make_audio_ar_course.py --mode listen --join              # прослушивание всех трёх курсов
  python make_audio_ar_course.py --join          # + файл на весь HTML
"""
import argparse
import asyncio
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

# ----------------------------------------------------------------------------
# Настройки (можно менять)
# ----------------------------------------------------------------------------
PREFIX = "ac__"          # префикс ВСЕХ временных файлов
SUBDIR = "ac"            # подпапка внутри --tmp
OUT_PREFIX = "ac_"       # префикс итоговых файлов
DEFAULT_HTML = "arabic_course.html"

# имя голоса edge-tts, скорость, высота тона
# MSA: ar-SA-HamedNeural (саудовский мужской)
AR_VOICE = ("ar-SA-HamedNeural", "+0%", "+0Hz")      # мужской MSA
AR_SLOW = "-22%"                                        # скорость для разбора по кускам
RU_VOICE = ("ru-RU-DmitryNeural", "+0%", "+0Hz")        # диктор (мужской)

AFTER_SPEECH = 0.30  # короткая пауза после каждой озвученной реплики
LISTEN_PAUSE = 0.4   # доп. пауза между фразами в режиме listen (вместе с AFTER_SPEECH ≈ 0.7 с)
JOBS = 2             # меньше параллельных запросов — реже блокировка сервиса
RETRIES = 5
COOLDOWN = 25        # сек отдыха перед повторным проходом по неудавшимся фразам


# ----------------------------------------------------------------------------
# Текст курса и логика урока
# ----------------------------------------------------------------------------
def load(path):
    """Возвращает список (номер_урока, урок). Номер = start + индекс (start есть в файлах 2 и 3)."""
    html = Path(path).read_text(encoding="utf-8")
    m = re.search(r'<script id="course"[^>]*>(.*?)</script>', html, re.S)
    if not m:
        sys.exit(f'В {path} нет блока <script id="course">')
    d = json.loads(m.group(1))
    start = int(d.get("start") or 1)
    return [(start + i, L) for i, L in enumerate(d["lessons"])]


def gap(t, lo=2.0, hi=9.0):
    """Пауза на повторение, растёт с длиной фразы."""
    return min(hi, lo + 0.1 * len(t))


def pieces(ar):
    """Обратная сборка: с конца фразы к началу, по клаузам и по словам.
    Учитываем арабскую и обычную пунктуацию."""
    clauses = [c.strip() for c in re.split(r"[,،؟!?!]", ar) if c.strip()]
    out = []
    for c in reversed(clauses):
        w = c.split()
        if len(w) >= 4:
            for f in (0.4, 0.7):
                n = max(1, round(len(w) * f))
                if n < len(w):
                    out.append(" ".join(w[-n:]))
        out.append(c)
    full = " ".join(clauses)
    out = [p for i, p in enumerate(out) if p not in out[:i]]
    if len(clauses) == 1 and out and out[-1] == full:
        out.pop()
    return out


class Rec:
    """Записывает шаги урока: ('say', lang, text, slow) и ('pause', sec)."""

    def __init__(self):
        self.steps = []

    def say(self, lang, text, slow=False):
        self.steps.append(("say", lang, text, bool(slow)))

    def pause(self, s):
        self.steps.append(("pause", round(float(s), 1)))


def lesson(v, n, L, bi):
    P = L["p"]
    ar = lambda t, s=False: (v.say("ar", t, s), None)[1]
    ru = lambda t: v.say("ru", t)
    ask = lambda r: ru("Как сказать: " + r.rstrip(".!?") + "?")

    if bi:
        ru(f"Урок {n}. {L['t']}. Сначала послушайте весь разговор.")
    for h, _ in P:
        ar(h)
        v.pause(0.8)

    for k, (h, r) in enumerate(P):
        v.pause(1.2)
        if bi:
            ru(f"Фраза {k + 1}. {r}")
        ar(h, True)
        v.pause(gap(h))
        for p in pieces(h):
            ar(p, True)
            v.pause(gap(p))
        ar(h)
        v.pause(gap(h))
        # вспоминание прошлых фраз с растущим интервалом
        for back in (1, 3, 7):
            j = k - back
            if j >= 0:
                if bi:
                    ask(P[j][1])
                    v.pause(gap(P[j][0], 3.0, 10.0))
                ar(P[j][0])
                v.pause(gap(P[j][0]))

    v.pause(1.5)
    if bi:
        ru("Повторение. Отвечайте до того, как услышите ответ.")
    for h, r in reversed(P):
        if bi:
            ask(r)
            v.pause(gap(h, 4.0, 11.0))
        ar(h)
        v.pause(gap(h))
    if bi:
        ru("Послушайте разговор ещё раз.")
    for h, r in P:
        ar(h)
        v.pause(1.0)
        if bi:
            ru(r)
            v.pause(0.5)
    if bi:
        ru(f"Урок {n} окончен.")


def listen_lesson(v, L):
    """Режим «прослушивание»: только арабский, каждая фраза один раз, минимальные паузы."""
    for h, _ in L["p"]:
        v.say("ar", h)
        v.pause(LISTEN_PAUSE)


def build_steps(n, L, mode):
    rec = Rec()
    if mode == "listen":
        listen_lesson(rec, L)
    else:
        lesson(rec, n, L, mode == "ar_ru")
    return rec.steps


def estimate_seconds(steps):
    t = 0.0
    for s in steps:
        if s[0] == "pause":
            t += s[1]
        else:
            _, lang, text, slow = s
            per = 0.075 if lang == "ar" else 0.065
            t += (0.4 + per * len(text)) * (1.25 if slow else 1.0) + AFTER_SPEECH
    return t


# ----------------------------------------------------------------------------
# Синтез и сборка
# ----------------------------------------------------------------------------
def voice_for(lang, slow):
    if lang == "ru":
        return RU_VOICE
    name, rate, pitch = AR_VOICE
    return (name, AR_SLOW if slow else rate, pitch)


def tmp_name(lang, slow, text):
    voice, rate, pitch = voice_for(lang, slow)
    h = hashlib.sha1(f"{lang}|{voice}|{rate}|{pitch}|{text}".encode("utf-8")).hexdigest()[:14]
    return f"{PREFIX}{lang}_{h}.mp3"


async def real_synth(text, lang, slow, dest: Path):
    import edge_tts  # импорт здесь, чтобы --dry-run работал без установки
    voice, rate, pitch = voice_for(lang, slow)
    part = dest.with_name(dest.name + ".part")
    last = None
    for attempt in range(1, RETRIES + 1):
        try:
            comm = edge_tts.Communicate(text, voice, rate=rate, pitch=pitch)
            await comm.save(str(part))
            if part.exists() and part.stat().st_size > 0:
                os.replace(part, dest)
                return
            raise RuntimeError("пустой файл")
        except Exception as e:
            last = e
            if part.exists():
                part.unlink()   # наш собственный .part
            await asyncio.sleep(min(30, 2 ** attempt))
    raise RuntimeError(f"не удалось озвучить «{text[:30]}…»: {last}")


def run(cmd):
    r = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if r.returncode != 0:
        raise RuntimeError("ffmpeg: " + r.stderr.decode("utf-8", "replace")[-400:])


def silence(work: Path, seconds: float) -> Path:
    ms = int(round(seconds * 1000))
    path = work / f"{PREFIX}sil_{ms}ms.mp3"
    if not path.exists() or path.stat().st_size == 0:
        part = path.with_name(path.name + ".part")
        run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i",
             "anullsrc=r=24000:cl=mono", "-t", f"{ms / 1000:.3f}", "-c:a", "libmp3lame",
             "-b:a", "32k", "-f", "mp3", str(part)])
        os.replace(part, path)
    return path


def concat(files, out_final: Path, work: Path, tag: str, copy=False):
    lst = work / f"{PREFIX}list__{tag}.txt"
    with open(lst, "w", encoding="utf-8") as f:
        for p in files:
            q = str(Path(p).resolve()).replace("'", "'\\''")
            f.write(f"file '{q}'\n")
    part = out_final.with_name(out_final.name + ".part")
    codec = ["-c", "copy"] if copy else ["-c:a", "libmp3lame", "-b:a", "32k", "-ar", "24000", "-ac", "1"]
    try:
        run(["ffmpeg", "-y", "-loglevel", "error", "-f", "concat", "-safe", "0",
             "-i", str(lst), *codec, "-f", "mp3", str(part)])
        os.replace(part, out_final)
    finally:
        if part.exists():
            part.unlink()
        if lst.exists():
            lst.unlink()


async def synth_all(tasks, jobs, label):
    todo = {}
    for text, lang, slow, dest in tasks:
        if not (dest.exists() and dest.stat().st_size > 0):
            todo[dest] = (text, lang, slow, dest)
    todo = list(todo.values())
    if not todo:
        print(f"    {label}: всё уже озвучено (кэш)")
        return
    sem = asyncio.Semaphore(jobs)
    done = 0
    failed = []

    async def one(t):
        nonlocal done
        async with sem:
            try:
                await real_synth(*t)
                done += 1
                print(f"\r    {label}: озвучено {done}/{len(todo)}", end="", flush=True)
            except Exception as e:
                failed.append((t, e))
            await asyncio.sleep(0.3)   # небольшая пауза между запросами

    await asyncio.gather(*[one(t) for t in todo])
    print()

    # догоняем неудавшиеся: после отдыха, по одной
    for rnd in (1, 2):
        if not failed:
            break
        print(f"    не удалось {len(failed)} фраз — отдых {COOLDOWN} с и повтор (проход {rnd}/2)")
        await asyncio.sleep(COOLDOWN)
        again, failed = failed, []
        for t, _ in again:
            try:
                await real_synth(*t)
                done += 1
                print(f"\r    {label}: озвучено {done}/{len(todo)}", end="", flush=True)
            except Exception as e:
                failed.append((t, e))
            await asyncio.sleep(1.0)
        print()
    if failed:
        t, e = failed[0]
        raise RuntimeError(f"не озвучено фраз: {len(failed)}; например «{t[0][:40]}»: {e}")


def check_deps():
    problems = []
    if not shutil.which("ffmpeg"):
        problems.append("не найден ffmpeg  →  pkg install ffmpeg")
    try:
        import edge_tts  # noqa: F401
    except ImportError:
        problems.append("не найден edge-tts  →  pip install edge-tts")
    if problems:
        print("Не хватает:\n  " + "\n  ".join(problems), file=sys.stderr)
        sys.exit(2)


def parse_range(s):
    """'1-3,12,21-22' -> множество номеров (None = все)."""
    if not s:
        return None
    r = set()
    for part in s.split(","):
        a, _, b = part.partition("-")
        r.update(range(int(a), int(b or a) + 1))
    return r


def default_out():
    shared = Path.home() / "storage" / "shared"
    if shared.is_dir():
        return shared / "Download" / "arabic_course"
    return Path.cwd() / "audio_ac"


def fmt_min(sec):
    return f"≈{sec / 60:.0f} мин"


def find_htmls(given):
    if given:
        return [Path(g) for g in given]
    found = sorted(Path(".").glob("arabic_course*.html"))
    return found


def main(argv=None):
    ap = argparse.ArgumentParser(description="Озвучка курса арабского (MSA) (Termux), несколько HTML за один запуск")
    ap.add_argument("html", nargs="*",
                    help="HTML-файлы курса; без аргументов — все arabic_course*.html в текущей папке")
    ap.add_argument("--mode", choices=["ar", "ar_ru", "listen", "both", "all"], default="both",
                    help="ar — только арабский с паузами на повтор; ar_ru — с русским диктором; "
                         "listen — только арабский, минимальные паузы, для прослушивания; "
                         "both = ar + ar_ru (по умолчанию); all = ar + ar_ru + listen")
    ap.add_argument("--listen-pause", type=float, default=None,
                    help="доп. пауза между фразами в режиме listen, сек (по умолчанию 0.4)")
    ap.add_argument("--lessons", help="номера уроков сквозные, например 1-3 или 11,25 (по умолчанию все)")
    ap.add_argument("--join", action="store_true",
                    help="дополнительно склеить уроки каждого файла в один mp3 на весь файл")
    ap.add_argument("--tmp", default="./tmp",
                    help="общая временная папка; скрипт работает ТОЛЬКО в <tmp>/ac/")
    ap.add_argument("--out", default=None,
                    help="корневая папка для готовых mp3 (внутри — по подпапке на каждый HTML)")
    ap.add_argument("--force", action="store_true", help="перезаписать СВОИ ранее созданные ac_*.mp3")
    ap.add_argument("--keep-tmp", action="store_true", help="не удалять свои временные файлы ac__*")
    ap.add_argument("--dry-run", action="store_true", help="только показать план")
    ap.add_argument("--jobs", type=int, default=JOBS)
    args = ap.parse_args(argv)

    htmls = find_htmls(args.html)
    if not htmls:
        print("Не найдены HTML-файлы курса (arabic_course*.html). Укажите их в команде.", file=sys.stderr)
        return 1
    for h in htmls:
        if not h.is_file():
            print(f"Нет файла: {h}", file=sys.stderr)
            return 1
    wanted = parse_range(args.lessons)
    modes = {"both": ["ar", "ar_ru"], "all": ["ar", "ar_ru", "listen"]}.get(args.mode, [args.mode])
    if args.listen_pause is not None:
        global LISTEN_PAUSE
        LISTEN_PAUSE = max(0.0, args.listen_pause)

    out_root = Path(args.out).expanduser() if args.out else default_out()
    tmp_root = Path(args.tmp).expanduser()
    work = tmp_root / SUBDIR

    if tmp_root.is_dir():
        foreign = [p for p in tmp_root.iterdir() if p.name != SUBDIR and not p.name.startswith(PREFIX)]
        print(f"Временная папка: {tmp_root}  (чужих файлов: {len(foreign)} — не трогаю)")
    else:
        print(f"Временная папка: {tmp_root}  (будет создана)")
    print(f"Рабочая подпапка: {work}")
    print(f"Готовые файлы:   {out_root}/<имя html>/\n")

    # ---- план: (папка, номер урока, режим) -> (шаги, путь, тема) ----
    groups = []   # [(html, out_dir, [(n, mode, steps, outp, title)])]
    for h in htmls:
        out_dir = out_root / h.stem
        items = []
        for n, L in load(h):
            if wanted is not None and n not in wanted:
                continue
            for m in modes:
                steps = build_steps(n, L, m)
                items.append((n, m, steps, out_dir / f"{OUT_PREFIX}L{n:02d}_{m}.mp3", L["t"]))
        groups.append((h, out_dir, items))

    total = 0.0
    for h, out_dir, items in groups:
        print(f"== {h.name}  →  {out_dir}")
        if not items:
            print("   (нет уроков с такими номерами)")
        for n, m, steps, outp, title in items:
            est = estimate_seconds(steps)
            total += est
            state = "есть → пропуск" if outp.exists() and not args.force else \
                    ("есть → перезапись (--force)" if outp.exists() else "новый")
            print(f"  урок {n:2d} {m:<5} {fmt_min(est):>8}  {outp.name}  [{state}]  {title}")
        if args.join:
            print("  + файлы на весь курс: " + ", ".join(f"{OUT_PREFIX}course_{m}.mp3" for m in modes))
    print(f"\nВсего звука: {fmt_min(total)} ({total / 3600:.1f} ч)")
    if args.dry_run:
        print("(dry-run: ничего не создано)")
        return 0

    check_deps()
    work.mkdir(parents=True, exist_ok=True)

    ok = fail = skipped = 0
    failed_list = []
    for h, out_dir, items in groups:
        if not items:
            continue
        out_dir.mkdir(parents=True, exist_ok=True)
        print(f"\n=== {h.name} ===")
        file_fail = 0
        for n, m, steps, outp, title in items:
            if outp.exists() and not args.force:
                skipped += 1
                continue
            print(f"[урок {n}] {m}: {title}")
            tasks, files = [], []
            gap_sil = silence(work, AFTER_SPEECH)
            for s in steps:
                if s[0] == "pause":
                    files.append(silence(work, s[1]))
                else:
                    _, lang, text, slow = s
                    dest = work / tmp_name(lang, slow, text)
                    tasks.append((text, lang, slow, dest))
                    files += [dest, gap_sil]
            try:
                asyncio.run(synth_all(tasks, args.jobs, "озвучка"))
                concat(files, outp, work, f"{h.stem}_L{n:02d}_{m}")
                print(f"    готово: {outp.name}")
                ok += 1
            except Exception as e:
                print(f"    ОШИБКА: {e}", file=sys.stderr)
                fail += 1
                file_fail += 1
                failed_list.append(f"{h.name}: урок {n} {m}")

        if args.join and file_fail == 0:
            for m in modes:
                parts = [outp for (n, mm, _, outp, _) in items if mm == m]
                final = out_dir / f"{OUT_PREFIX}course_{m}.mp3"
                if parts and all(p.exists() for p in parts) and (not final.exists() or args.force):
                    try:
                        concat(parts, final, work, f"{h.stem}_course_{m}", copy=True)
                        print(f"Склеено: {final}")
                    except Exception as e:
                        print(f"ОШИБКА склейки {final.name}: {e}", file=sys.stderr)
                        fail += 1

    if fail == 0 and not args.keep_tmp:
        # удаляем только свои ac__* файлы из <tmp>/ac/
        for p in work.glob(PREFIX + "*"):
            if p.is_file():
                p.unlink()

    print(f"\nГотово: {ok}, пропущено (уже есть): {skipped}, с ошибкой: {fail}")
    if failed_list:
        print("Не получились (запустите ту же команду ещё раз — готовое не переделывается):")
        for x in failed_list:
            print("  -", x)
    return 0 if fail == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
