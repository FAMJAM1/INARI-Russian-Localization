#!/usr/bin/env python3
"""Установщик перевода INARI

Загружает ресурсы перевода из GitHub, вшивает
перевод в бандлы игры, сохраняя резервную копию оригиналов
--verify    проверить установленный перевод
--restore   вернуть оригинальные файлы игры из резервной копии
--dry-run   показать план и ничего не менять
"""
from __future__ import annotations

import argparse
import csv
import gc
import hashlib
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path

REPO = "FAMJAM1/INARI-Russian-Localization"
REF = "v1.0.0"
MANIFEST_SHA256 = "f86a59445c3c8cffbb36ae4a4359ce85313b3d4d4bd9e92ea1e5fe117fd35cf5"
INSTALLER_VERSION = "1.0.0"
GAME_DIR_NAME = "INARI Playtest"
DATA_DIR_NAME = "Inari_Data"
UNITY_VERSION = "6000.3.9f1"
UNITYPY_VERSION = "1.25.4"
MIN_PYTHON = (3, 10)

AA = "StreamingAssets/aa"
BUNDLES = AA + "/StandaloneWindows64"
FILES = {
    "data": "data.unity3d",
    "strings": BUNDLES + "/localization-string-tables-english(en)_assets_all.bundle",
    "locales": BUNDLES + "/localization-locales_assets_all.bundle",
    "defaults": BUNDLES + "/defaultlocalgroup_assets_all_2a910c33cf83be4b8ea9dad38826f9d6.bundle",
    "catalog": AA + "/catalog.bin",
}
# catalog с обнулённым crc меняем первым: тогда старые бандлы не отвалятся по CRC
REPLACE_ORDER = ("catalog", "strings", "locales", "defaults", "data")
RESTORE_ORDER = ("strings", "locales", "defaults", "data", "catalog")

TAG_RE = re.compile(r"</?[a-zA-Z][^>]*>|\{[^}]*\}")
VDF_PATH_RE = re.compile(r'"path"\s+"((?:[^"\\]|\\.)*)"')

CLOSE_HINT = 8682060227334775227
ICON_X = 276.0
NEXT_TAB_KEY = 2021
NEXT_TAB_KEY_ORIGINAL_X = -420.0
NEXT_TAB_KEY_PATCHED_X = -450.0
TEMPLATE_OBJECT = -6253315322091068997
ATLAS_SIZE = 2048

# (имя, сцена, TMP, BossProfileText, внешняя ссылка, исходный текст,
#  кегль, центр rect в логическом канвасе 800x450, нижняя координата по Y)
ITEMS = [
    ("aki_name", "level4", 5687, 5696, 4, "Aki\n", 117.71, 261.8, 155.97),
    ("aki_title", "level4", 5688, 5751, 4, "Guardian", 32.0, 110.7, 140.77),
    ("kanae_name", "level3", 2575, 2637, 7, "Kanae", 117.71, 565.0, 136.7),
    ("kanae_title", "level3", 2574, 2699, 7, "Princess", 32.0, 613.6, 194.4),
]

UnityPy = None
Image = None


class InstallError(RuntimeError):
    pass


def need(ok, message):
    if not ok:
        raise InstallError(message)


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(4 * 1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def human_size(n: float) -> str:
    if n < 1024:
        return f"{int(n)} Б"
    if n < 1024 * 1024:
        return f"{n / 1024:.1f} КБ"
    return f"{n / 1024 / 1024:.1f} МБ"


def state_dir() -> Path:
    override = os.environ.get("INARI_RU_STATE")
    if override:
        return Path(override).expanduser()
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / "INARI-RU"
    base = os.environ.get("XDG_DATA_HOME")
    return (Path(base) if base else Path.home() / ".local" / "share") / "inari-ru"


def init_deps():
    global UnityPy, Image
    if sys.version_info < MIN_PYTHON:
        raise InstallError(f"нужен Python {MIN_PYTHON[0]}.{MIN_PYTHON[1]} или новее (сейчас {sys.version.split()[0]})")
    try:
        import UnityPy as unitypy_module
        from PIL import Image as image_module
        from importlib.metadata import PackageNotFoundError, version
    except ImportError as exc:
        raise InstallError(
            f"не найдены зависимости ({exc}). Запустите install.bat / install.sh "
            f"или установите вручную: pip install UnityPy=={UNITYPY_VERSION} \"Pillow>=10\""
        )
    try:
        installed = version("UnityPy")
    except PackageNotFoundError:
        installed = getattr(unitypy_module, "__version__", "?")
    if installed != UNITYPY_VERSION:
        raise InstallError(f"нужна UnityPy {UNITYPY_VERSION}, установлена {installed}. Запустите install.bat / install.sh")
    if not hasattr(image_module, "Resampling"):
        raise InstallError("нужна Pillow 9.1 или новее (нет Image.Resampling)")
    UnityPy = unitypy_module
    Image = image_module


# поиск игры

def steam_roots():
    roots = []
    if os.name == "nt":
        try:
            import winreg
        except ImportError:
            return roots
        keys = (
            (winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam", "SteamPath"),
            (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Valve\Steam", "InstallPath"),
            (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Valve\Steam", "InstallPath"),
        )
        for hive, sub, name in keys:
            try:
                with winreg.OpenKey(hive, sub) as key:
                    roots.append(Path(winreg.QueryValueEx(key, name)[0]))
            except OSError:
                pass
    else:
        home = Path.home()
        roots += [
            home / ".steam" / "steam",
            home / ".steam" / "root",
            home / ".local" / "share" / "Steam",
            home / ".var" / "app" / "com.valvesoftware.Steam" / ".local" / "share" / "Steam",
        ]
    return roots


def library_folders(steam_root: Path):
    libs = [steam_root]
    vdf = steam_root / "steamapps" / "libraryfolders.vdf"
    if vdf.is_file():
        try:
            text = vdf.read_text(encoding="utf-8", errors="replace")
        except OSError:
            text = ""
        for m in VDF_PATH_RE.finditer(text):
            libs.append(Path(m.group(1).replace("\\\\", "\\")))
    return libs


def find_game_dirs():
    found = []
    seen = set()
    for root in steam_roots():
        for lib in library_folders(root):
            game = lib / "steamapps" / "common" / GAME_DIR_NAME
            if (game / DATA_DIR_NAME / "data.unity3d").is_file():
                key = str(game.resolve())
                if key not in seen:
                    seen.add(key)
                    found.append(game)
    return found


def resolve_game(arg):
    if arg:
        p = Path(arg).expanduser()
        if (p / DATA_DIR_NAME / "data.unity3d").is_file():
            return p / DATA_DIR_NAME
        if (p / "data.unity3d").is_file() and (p / "StreamingAssets").is_dir():
            return p
        raise InstallError(f"в {p} нет Inari_Data/data.unity3d")
    found = find_game_dirs()
    if not found:
        raise InstallError(
            "INARI Playtest не найдена в библиотеках Steam. Укажите путь вручную: "
            '--game "путь к папке INARI Playtest"'
        )
    if len(found) > 1:
        print("Найдено несколько копий игры:")
        for i, game in enumerate(found, 1):
            print(f"  {i}. {game}")
        choice = 1
        if sys.stdin.isatty():
            raw = input("Какую использовать? [1] ").strip() or "1"
            if raw.isdigit() and 1 <= int(raw) <= len(found):
                choice = int(raw)
        game = found[choice - 1]
    else:
        game = found[0]
    return game / DATA_DIR_NAME


def check_structure(game_data: Path):
    for key, rel in FILES.items():
        need((game_data / rel).is_file(), f"не найден файл игры: {rel}")
    need((game_data.parent / "Inari.exe").is_file() or (game_data.parent / "Inari.x86_64").is_file(),
         f"папка {game_data.parent} не похожа на INARI Playtest (нет Inari.exe)")


def read_buildid(game_data: Path):
    acf = game_data.parents[2] / "appmanifest_5573140.acf"
    if not acf.is_file():
        return None
    m = re.search(r'"buildid"\s+"(\d+)"', acf.read_text(encoding="utf-8", errors="replace"))
    return m.group(1) if m else None


def inari_running():
    if os.name == "nt":
        try:
            r = subprocess.run(["tasklist", "/FI", "IMAGENAME eq Inari.exe", "/FO", "CSV", "/NH"],
                               capture_output=True, text=True, timeout=15)
            return "inari.exe" in r.stdout.lower()
        except (OSError, subprocess.SubprocessError):
            return False
    for proc in Path("/proc").glob("[0-9]*/cmdline"):
        try:
            args = proc.read_bytes().split(b"\0")
        except OSError:
            continue
        if any(a.replace(b"\\", b"/").rsplit(b"/", 1)[-1].lower() in (b"inari.exe", b"inari.x86_64") for a in args):
            return True
    return False


def confirm(question):
    if not sys.stdin.isatty():
        raise InstallError("нет консоли для подтверждения; запустите с --yes")
    while True:
        ans = input(question + " [y/N] ").strip().lower()
        if ans in ("y", "yes", "д", "да"):
            return True
        if ans in ("", "n", "no", "н", "нет"):
            return False


# ресурсы перевода

def url_get(url: str, timeout=60) -> bytes:
    last = None
    for attempt in range(3):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": f"INARI-RU-installer/{INSTALLER_VERSION}"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except Exception as exc:
            last = exc
            if attempt < 2:
                time.sleep(1 + attempt)
    raise InstallError(f"не удалось скачать {url}: {last}")


def validate_manifest(manifest):
    need(isinstance(manifest, dict), "manifest.json повреждён")
    files = manifest.get("files")
    game = manifest.get("game")
    need(isinstance(files, dict) and isinstance(game, dict), "manifest.json повреждён")
    orig = game.get("original")
    need(isinstance(orig, dict), "manifest.json: нет блока game.original")
    for key, rel in FILES.items():
        entry = orig.get(rel)
        need(isinstance(entry, dict) and "sha256" in entry and "size" in entry,
             f"manifest.json: нет хеша оригинала для {rel}")
    names = ["INARI-perevod-ru.csv", "layout_plan.json"]
    for item in ITEMS:
        names += [f"boss_intro/{item[0]}.png", f"boss_intro/{item[0]}_layer.png"]
    for name in names:
        entry = files.get(name)
        need(isinstance(entry, dict) and "sha256" in entry and "size" in entry, f"manifest.json: нет ресурса {name}")


def load_rows(path: Path):
    by_table = {}
    with path.open(encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f, delimiter=";"):
            ru = (row.get("ru") or "").strip()
            if not ru:
                continue
            by_table.setdefault(row["table"], {})[row["id"].strip()] = ru
    return by_table


class Resources:
    def __init__(self, manifest, root, base_url, cache, ref):
        self.manifest = manifest
        self.root = root
        self.base_url = base_url
        self.cache = cache
        self.ref = ref
        self.version = str(manifest.get("version", "?"))
        self.files = manifest["files"]
        self.game = manifest["game"]
        self._rows = None
        self._plan = None
        self._art = None

    def locate(self, name: str) -> Path:
        entry = self.files.get(name)
        need(entry is not None, f"в manifest.json нет ресурса {name}")
        if self.root is not None:
            path = self.root / name
            need(path.is_file(), f"нет файла ресурса {path}")
        else:
            path = self.cache / name
            if not (path.is_file() and path.stat().st_size == entry["size"] and sha256_file(path) == entry["sha256"]):
                url = self.base_url + "/resources/" + urllib.parse.quote(name, safe="/")
                print(f"  скачиваю {name} ({human_size(entry['size'])})", flush=True)
                data = url_get(url)
                need(len(data) == entry["size"] and sha256_bytes(data) == entry["sha256"],
                     f"ресурс {name} не прошёл проверку целостности (sha256/размер)")
                path.parent.mkdir(parents=True, exist_ok=True)
                tmp = path.with_name(path.name + ".part")
                tmp.write_bytes(data)
                os.replace(tmp, path)
        got = sha256_file(path)
        need(path.stat().st_size == entry["size"] and got == entry["sha256"],
             f"ресурс {name} повреждён: sha256 {got}, ожидался {entry['sha256']}")
        return path

    @property
    def rows(self):
        if self._rows is None:
            self._rows = load_rows(self.locate("INARI-perevod-ru.csv"))
        return self._rows

    @property
    def plan(self):
        if self._plan is None:
            self._plan = json.loads(self.locate("layout_plan.json").read_text(encoding="utf-8"))
        return self._plan

    def prepare_art(self, verbose=False):
        if self._art is None:
            boss_dir = self.locate("boss_intro/aki_name.png").parent
            for item in ITEMS:
                self.locate(f"boss_intro/{item[0]}.png")
                self.locate(f"boss_intro/{item[0]}_layer.png")
            self._art = prepare_art(boss_dir, verbose)
        return self._art


def load_resources(args) -> Resources:
    if args.resources:
        root = Path(args.resources).expanduser().resolve()
        mpath = root / "manifest.json"
        need(mpath.is_file(), f"нет файла {mpath}")
        manifest = json.loads(mpath.read_text(encoding="utf-8"))
        validate_manifest(manifest)
        res = Resources(manifest, root, None, None, "local")
        print(f"Ресурсы перевода: версия {res.version}, папка {root}")
        return res

    ref = args.ref
    need(bool(re.fullmatch(r"[A-Za-z0-9._/-]+", ref)) and ".." not in ref, "недопустимое имя ветки/тега")
    base = (args.base_url or f"https://raw.githubusercontent.com/{REPO}/{ref}").rstrip("/")
    need(base.startswith("https://") or base.startswith("http://"), "адрес источника должен быть http(s)")
    cache = state_dir() / "cache" / (sha256_bytes(base.encode())[:12] + "_" + ref.replace("/", "_"))
    mpath = cache / "manifest.json"
    data = None
    pinned = ref == REF and not MANIFEST_SHA256.startswith("__")
    if mpath.is_file():
        cached = mpath.read_bytes()
        if not pinned or sha256_bytes(cached) == MANIFEST_SHA256:
            data = cached
    if data is None:
        print("Загрузка manifest.json из GitHub...", flush=True)
        try:
            data = url_get(base + "/resources/manifest.json")
        except InstallError as exc:
            raise InstallError(
                f"{exc}\nЕсли репозиторий ещё не опубликован, укажите локальную папку: --resources путь/к/resources"
            )
        if pinned and sha256_bytes(data) != MANIFEST_SHA256:
            raise InstallError(
                "manifest.json в репозитории не совпал с закреплённым в установщике. "
                "Возможно, репозиторий обновлён, а установщик старый - скачайте новый установщик"
            )
        mpath.parent.mkdir(parents=True, exist_ok=True)
        tmp = mpath.with_name("manifest.json.part")
        tmp.write_bytes(data)
        os.replace(tmp, mpath)
    if not pinned:
        print(f"ВНИМАНИЕ: источник {ref} не закреплён в установщике, целостность manifest.json не проверена")
    manifest = json.loads(data.decode("utf-8"))
    validate_manifest(manifest)
    res = Resources(manifest, None, base, cache, ref)
    print(f"Ресурсы перевода: версия {res.version}, источник {base}")
    return res


# копия

def backup_key(game_data: Path) -> str:
    return sha256_bytes(str(game_data.resolve()).encode())[:12]


def backup_dir(game_data: Path) -> Path:
    return state_dir() / "backup" / backup_key(game_data)


def backup_file_path(game_data: Path, rel: str) -> Path:
    return backup_dir(game_data) / "files" / rel


def valid_backup_file(game_data: Path, rel: str, entry: dict) -> bool:
    path = backup_file_path(game_data, rel)
    return path.is_file() and path.stat().st_size == entry["size"] and sha256_file(path) == entry["sha256"]


def read_backup(game_data: Path):
    meta_path = backup_dir(game_data) / "meta.json"
    need(meta_path.is_file(), "резервная копия оригиналов не найдена (перевод не устанавливался этим установщиком)")
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise InstallError(f"файл резервной копии повреждён: {exc}")
    files = meta.get("files") or {}
    for key, rel in FILES.items():
        entry = files.get(rel)
        need(isinstance(entry, dict) and "sha256" in entry, f"в резервной копии нет записи о {rel}")
        path = backup_file_path(game_data, rel)
        need(path.is_file(), f"в резервной копии нет файла {rel}")
        need(path.stat().st_size == entry["size"] and sha256_file(path) == entry["sha256"],
             f"файл резервной копии {rel} повреждён")
    return meta


def ensure_backup(game_data: Path, manifest, originals):
    orig = manifest["game"]["original"]
    meta_path = backup_dir(game_data) / "meta.json"
    meta = {"game_data": str(game_data.resolve()), "created": "", "files": {}}
    if meta_path.is_file():
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except ValueError:
            pass
    meta.setdefault("files", {})
    for key, rel in FILES.items():
        want = orig[rel]
        dest = backup_file_path(game_data, rel)
        if valid_backup_file(game_data, rel, want):
            meta["files"][rel] = want
            continue
        need(originals.get(key), f"оригинал {rel} не найден ни в игре, ни в резервной копии")
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(dest.name + ".part")
        shutil.copy2(game_data / rel, tmp)
        need(tmp.stat().st_size == want["size"] and sha256_file(tmp) == want["sha256"],
             f"файл игры {rel} изменился во время резервного копирования")
        os.replace(tmp, dest)
        meta["files"][rel] = want
    if not meta.get("created"):
        meta["created"] = datetime.now().isoformat(timespec="seconds")
    meta["game_data"] = str(game_data.resolve())
    meta_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_meta = meta_path.with_name("meta.json.part")
    tmp_meta.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp_meta, meta_path)
    return backup_dir(game_data)


# атлас надписей боссов

def prepare_art(folder: Path, verbose=False):
    atlas = Image.new("RGBA", (ATLAS_SIZE, ATLAS_SIZE), (255, 255, 255, 0))
    entries = []
    y = 16
    for i, (name, scene, tmp, binding, ref, old, fs, cx, cy) in enumerate(ITEMS):
        with Image.open(folder / (name + ".png")) as im:
            need("A" in im.getbands(), f"{name}: нет альфа-канала")
            im = im.convert("RGBA")
        bbox = im.getchannel("A").getbbox()
        need(bbox and im.getchannel("A").getextrema()[0] == 0 or (bbox and name == "kanae_title"),
             f"{name}: нет прозрачных пикселей")
        with Image.open(folder / (name + "_layer.png")) as layer:
            need(layer.size == (1600, 900) and "A" in layer.getbands(), f"{name}: неверный позиционированный слой")
            box = layer.getchannel("A").getbbox()
        need(box is not None, f"{name}: пустой позиционированный слой")
        l, t, r, b = box
        # Альфу сжимаем до 2x эталона 1600x900; белый RGB оставляет TMP красить и анимировать
        w, h = 2 * (r - l), 2 * (b - t)
        alpha = im.getchannel("A").crop(bbox).resize((w, h), Image.Resampling.LANCZOS)
        tile = Image.new("RGBA", (w, h), (255, 255, 255, 255))
        tile.putalpha(alpha)
        x = 16
        need(x + w + 16 <= ATLAS_SIZE and y + h + 16 <= ATLAS_SIZE, "атлас надписей переполнен")
        atlas.paste(tile, (x, y))
        # 1600x900 вдвое больше логического канваса
        target_w, target_h = (r - l) / 2, (b - t) / 2
        target_cx = (l + r) / 4
        target_cy = 450 - (t + b) / 4
        dx, dy = target_cx - cx, target_cy - cy
        # У EmojiOne пустой FaceInfo, TMP берёт ascent/высоту глифа текущего шрифта
        # Hoshiko: ascent 409.5, pointSize 546, ортографический UI
        scale = target_h / (fs * (409.5 / 546.0))
        # Геометрическое выравнивание центрирует меш спрайта, отступы двигают только текст
        margin = dict(x=max(2 * dx, 0.0), y=max(-2 * dy, 0.0), z=max(-2 * dx, 0.0), w=max(2 * dy, 0.0))
        entries.append(dict(index=i, name=name, scene=scene, tmp=tmp, binding=binding, ref=ref, old=old, fs=fs,
                            rect=(x, ATLAS_SIZE - y - h, w, h), scale=scale, margin=margin, box=box))
        if verbose:
            print(f"  {name}: bbox={box}; логический={target_w:g}x{target_h:g}; "
                  f"сдвиг=({dx:.2f},{dy:.2f}); масштаб={scale:.5f}", flush=True)
        y += h + 16
    return atlas, entries


# общие помощники UnityPy 

def clone(objects, source_id, new_id):
    src = objects[source_id]
    obj = type(src)(assets_file=src.assets_file, reader=src.reader, path_id=new_id,
                    type_id=src.type_id, serialized_type=src.serialized_type, class_id=src.class_id,
                    type=src.type, byte_start=src.byte_start, byte_size=src.byte_size,
                    is_destroyed=src.is_destroyed, is_stripped=src.is_stripped, data=src.get_raw_data())
    objects[new_id] = obj
    return obj


def objects_hash(f):
    # правки UnityPy лежат в .data, а get_raw_data отдаёт старый буфер
    return {pid: hashlib.sha256(o.data if o.data is not None else o.get_raw_data()).digest()
            for pid, o in f.objects.items()}


def indexed_files(env):
    result = {}
    for o in env.objects:
        f = o.assets_file
        need(f.name not in result or result[f.name] is f, f"повтор имени serialized-файла: {f.name}")
        result[f.name] = f
    return result


# вшивание переводов и вёрстки

def patch_strings(src: Path, dst: Path, rows):
    env = UnityPy.load(str(src))
    stats = {}
    seen_tables = set()
    for obj in env.objects:
        if obj.type.name != "MonoBehaviour":
            continue
        tt = obj.read_typetree()
        name = tt.get("m_Name", "")
        table = name.rsplit("_", 1)[0]
        if table not in rows:
            continue
        seen_tables.add(table)
        want = rows[table]
        done = bad = 0
        for e in tt["m_TableData"]:
            key = str(e["m_Id"])
            if key not in want:
                continue
            new = want[key]
            if sorted(TAG_RE.findall(e["m_Localized"] or "")) != sorted(TAG_RE.findall(new)):
                bad += 1
            e["m_Localized"] = new
            done += 1
        stats[table] = (done, len(want) - done, bad)
        if done:
            obj.save_typetree(tt)
    missing_tables = [t for t in rows if t not in seen_tables]
    need(not missing_tables, "в бандле строк нет таблиц: " + ", ".join(missing_tables))
    lost = [t for t, (done, missing, bad) in stats.items() if missing]
    need(not lost, "не все ключи перевода нашлись в бандле: " + ", ".join(lost))
    bad = [t for t, (done, missing, n) in stats.items() if n]
    need(not bad, "не совпали теги разметки в таблицах: " + ", ".join(bad))
    out = env.file.save(packer="lz4")
    dst.write_bytes(out)
    del env
    gc.collect()
    return stats


def patch_locales(src: Path, dst: Path):
    env = UnityPy.load(str(src))
    changed = 0
    for obj in env.objects:
        if obj.type.name != "MonoBehaviour":
            continue
        tt = obj.read_typetree()
        if tt.get("m_Name") != "English (en)":
            continue
        tt["m_Name"] = "Русский"
        tt["m_LocaleName"] = "Русский"
        obj.save_typetree(tt)
        changed += 1
    need(changed == 1, f"локаль English (en): найдено записей {changed}, ожидалась 1")
    out = env.file.save(packer="lz4")
    dst.write_bytes(out)
    del env
    gc.collect()


def patch_defaults(src: Path, dst: Path, plan):
    env = UnityPy.load(str(src))
    before = sorted((o.path_id, o.type.name) for o in env.objects)
    doc_hits = {name: 0 for name in plan}
    for o in env.objects:
        if o.type.name != "MonoBehaviour":
            continue
        try:
            tt = o.read_typetree()
        except Exception:
            continue
        name = tt.get("m_Name") if isinstance(tt, dict) else None
        if name not in plan:
            continue
        refs = {r["rid"]: r for r in tt["references"]["RefIds"]}
        hits = 0
        for pi, page in enumerate(tt["popup"]["pages"]):
            for e in page["elements"]:
                r = refs.get(e["rid"])
                if not r:
                    continue
                d = r["data"]
                for ch in plan[name]:
                    if ch["page"] != pi or not (d.get("id") or "").startswith(ch.get("id") or "\0"):
                        continue
                    if ch.get("sx"):
                        d["size"]["x"] = float(ch["sx"])
                    if ch.get("sy"):
                        d["size"]["y"] = float(ch["sy"])
                    if ch.get("dy"):
                        d["center"]["y"] = d["center"]["y"] + float(ch["dy"])
                    ov = d.setdefault("overrides", {})
                    if ch.get("fs1"):
                        ov["fontSize"] = True
                        ov["fontSizeValue"] = float(ch["fs1"])
                        if ov.get("shrink"):
                            ov["minFontSizeValue"] = min(ov.get("minFontSizeValue") or 99, float(ch["fs1"]))
                    if ch.get("ls"):
                        ov["lineSpacing"] = True
                        ov["lineSpacingValue"] = (float(ch["ls"]) - 1.0) * 100.0
                    hits += 1
        doc_hits[name] += hits
        if hits:
            o.save_typetree(tt)
    for doc, entries in plan.items():
        need(doc_hits[doc] == len(entries), f"вёрстка {doc}: применено правок {doc_hits[doc]} из {len(entries)}")

    hint = [o for o in env.objects if o.path_id == CLOSE_HINT]
    need(hint, "CloseHint не найден в бандле интерфейса")
    image_rt = None
    for c in hint[0].read().m_Component:
        if c.component.type.name in ("Transform", "RectTransform"):
            tr = c.component.read()
            for ch in tr.m_Children:
                cg = ch.read().m_GameObject.read()
                if getattr(cg, "m_Name", "") == "Image":
                    image_rt = ch
                    break
    need(image_rt is not None, "иконка Image в CloseHint не найдена")
    readers = [o for o in env.objects if o.path_id == image_rt.path_id]
    need(len(readers) == 1, "неоднозначная иконка CloseHint")
    tt = readers[0].read_typetree()
    old = tt["m_AnchoredPosition"]["x"]
    need(abs(old - 248.75) < 1.0, f"неожиданная позиция иконки CloseHint: {old}")
    tt["m_AnchoredPosition"]["x"] = ICON_X
    readers[0].save_typetree(tt)

    out = env.file.save(packer="lz4")
    dst.write_bytes(out)
    del env
    gc.collect()
    env = UnityPy.load(str(dst))
    after = sorted((o.path_id, o.type.name) for o in env.objects)
    del env
    gc.collect()
    need(after == before, "после пересборки интерфейса набор объектов изменился")


def crc_targets():
    return [Path(FILES["strings"]).name, Path(FILES["locales"]).name, Path(FILES["defaults"]).name]


def find_crc_offset(data: bytes, bundle_name: str):
    """Смещения поля crc записи бандла в catalog.bin по хешу из его внутреннего имени

    Размер бандла в каталоге остаётся build-time и после пересборки не совпадает
    с файлом, поэтому ищем по Hash128: внутреннее имя <база>_<hash>.bundle даёт
    hashId -> {nameId, crc, size, commonId}, проверяем, что nameId смотрит на
    32-символьную hex-строку
    """
    base = bundle_name[:-len(".bundle")] if bundle_name.endswith(".bundle") else bundle_name
    tail = re.search(r"_([0-9a-f]{32})$", base)
    if tail:
        hb = tail.group(1).encode()
    else:
        pat = re.compile(re.escape(base.encode()) + rb"_([0-9a-f]{32})\.bundle")
        m = pat.search(data)
        if not m:
            return []
        hb = m.group(1)
    hash_bytes = bytes.fromhex(hb.decode())
    hits = []
    q = data.find(hash_bytes)
    while q >= 0:
        ptr = struct.pack("<I", q)
        p = data.find(ptr)
        while p >= 0:
            if p + 16 <= len(data):
                nameid = struct.unpack_from("<I", data, p + 4)[0]
                size = struct.unpack_from("<I", data, p + 12)[0]
                if 0 < size < 1 << 31 and 4 <= nameid <= len(data) - 32:
                    ln = struct.unpack_from("<I", data, nameid - 4)[0]
                    if ln == 32 and all(c in b"0123456789abcdef" for c in data[nameid:nameid + 32]):
                        hits.append(p + 8)
            p = data.find(ptr, p + 1)
        q = data.find(hash_bytes, q + 1)
    return hits


def patch_catalog(src: Path, dst: Path):
    data = bytearray(src.read_bytes())
    for name in crc_targets():
        hits = find_crc_offset(bytes(data), name)
        need(len(hits) == 1, f"catalog.bin: записей для {name} найдено {len(hits)}")
        old = struct.unpack_from("<I", data, hits[0])[0]
        struct.pack_into("<I", data, hits[0], 0)
        print(f"  crc {name}: {old:08x} -> 0")
    dst.write_bytes(bytes(data))


def verify_resources_objects(f, ids, atlas_img):
    tid, mid, aid = ids
    obs = f.objects
    t = obs[tid].read()
    m = obs[mid].read()
    raw = obs[aid].get_raw_data()
    need(t.m_Name == "INARI_RU_Atlas" and t.m_Width == ATLAS_SIZE and t.m_Height == ATLAS_SIZE,
         "атлас надписей: неожиданные имя или размер")
    need(t.image.convert("RGBA").tobytes() == atlas_img.tobytes(), "атлас надписей: пиксели не совпали")
    need(struct.unpack_from("<iq", raw, 136) == (0, mid) and struct.unpack_from("<iq", raw, 148) == (0, tid),
         "атлас надписей: ссылки не совпали")
    need(m.m_Name == "INARI_RU_Material" and any(
        n == "_MainTex" and e.m_Texture.m_PathID == tid and e.m_Texture.m_FileID == 0
        for n, e in m.m_SavedProperties.m_TexEnvs), "материал надписей: ссылка на атлас не совпала")


def patch_data(src: Path, dst: Path, template_src: Path, atlas_img, entries):
    env = UnityPy.load(str(src))
    benv = UnityPy.load(str(template_src))
    node = next(o for o in benv.objects if o.path_id == TEMPLATE_OBJECT)._get_typetree_node()
    files = indexed_files(env)
    res = files["resources.assets"]
    obs = res.objects
    need(res.unity_version == UNITY_VERSION, f"неожиданная версия Unity в data.unity3d: {res.unity_version}")
    src_raw = obs[1665].get_raw_data()
    need(len(src_raw) == 2944 and src_raw[32:40] == b"EmojiOne", "неожиданный формат шрифта EmojiOne")
    need(struct.unpack_from("<iq", src_raw, 136) == (0, 22) and struct.unpack_from("<iq", src_raw, 148) == (0, 76),
         "неожиданные ссылки атласа EmojiOne")
    need(all(struct.unpack_from("<I", src_raw, p)[0] == 16 for p in (160, 652, 1680)),
         "неожиданные размеры таблиц атласа EmojiOne")
    trees = {}
    for e in entries:
        f = files[e["scene"]]
        tr = f.objects[e["tmp"]].read_typetree(nodes=node)
        need(tr["m_text"] == e["old"] and tr["m_spriteAsset"]["m_PathID"] == 0 and tr["m_isRichText"] == 1,
             f"неожиданный или уже пропатченный TMP {e['name']} (ожидался оригинал)")
        need(abs(tr["m_fontSize"] - e["fs"]) < 0.01 and tr["m_fontAsset"]["m_PathID"] == 5342,
             "неожиданный шрифт TMP")
        need(f.externals[e["ref"] - 1].path.endswith("resources.assets"), "ссылка на resources.assets не совпала")
        raw = f.objects[e["binding"]].get_raw_data()
        need(len(raw) == 60 and raw[12] == 1 and struct.unpack_from("<iq", raw, 32) == (0, e["tmp"])
             and struct.unpack_from("<iq", raw, 16) == (1, 2173), "неожиданный BossProfileText")
        trees[e["name"]] = tr

    changed = ("resources.assets", "level3", "level4", "level2")
    before = {n: objects_hash(files[n]) for n in changed}
    inventory = {n: set(f.objects) for n, f in files.items()}

    tab = files["level2"].objects[NEXT_TAB_KEY]
    rt = tab.read()
    need(abs(rt.m_AnchoredPosition.x - NEXT_TAB_KEY_ORIGINAL_X) < 0.01,
         f"NextTabKey x={rt.m_AnchoredPosition.x}, ожидалось {NEXT_TAB_KEY_ORIGINAL_X}")
    rt.m_AnchoredPosition.x = NEXT_TAB_KEY_PATCHED_X
    rt.save()
    del rt
    tid = max(obs) + 1
    mid = tid + 1
    aid = tid + 2
    tex = clone(obs, 76, tid).read()
    tex.m_Name = "INARI_RU_Atlas"
    tex.set_image(atlas_img, target_format=4, mipmap_count=1)
    tex.save()
    mat = clone(obs, 22, mid).read()
    mat.m_Name = "INARI_RU_Material"
    matched = 0
    for name, entry in mat.m_SavedProperties.m_TexEnvs:
        if name == "_MainTex":
            entry.m_Texture.m_FileID = 0
            entry.m_Texture.m_PathID = tid
            matched += 1
    need(matched == 1, "в материале не найден _MainTex")
    mat.save()
    header = bytearray(src_raw[:160])
    header[32:40] = b"INARI_RU"
    struct.pack_into("<iq", header, 136, 0, mid)
    struct.pack_into("<iq", header, 148, 0, tid)
    chars = bytearray(struct.pack("<I", 4))
    glyphs = bytearray(struct.pack("<I", 4))
    for e in entries:
        i = e["index"]
        name = e["name"].encode("ascii")
        x, y, w, h = e["rect"]
        chars.extend(struct.pack("<IIIfI", 2, 0xE000 + i, i, e["scale"], len(name)))
        chars.extend(name)
        chars.extend(b"\0" * ((-len(chars)) % 4))
        glyphs.extend(struct.pack("<I5f4ifiiiq", i, float(w), float(h), 0.0, h * 0.9, float(w), x, y, w, h, 1.0, 0, 0, 0, 0))
    clone(obs, 1665, aid).set_raw_data(bytes(header + chars + glyphs + struct.pack("<II", 0, 0)))
    for e in entries:
        f = files[e["scene"]]
        tr = trees[e["name"]]
        tr["m_text"] = f"<sprite={e['index']} tint=1>"
        tr["m_spriteAsset"] = {"m_FileID": e["ref"], "m_PathID": aid}
        tr["m_HorizontalAlignment"] = 32
        tr["m_VerticalAlignment"] = 4096
        tr["m_margin"] = e["margin"]
        tr["m_TextWrappingMode"] = 0
        tr["m_overflowMode"] = 0
        tr["m_enableAutoSizing"] = 0
        f.objects[e["tmp"]].save_typetree(tr, nodes=node)
        binding = f.objects[e["binding"]]
        b = bytearray(binding.get_raw_data())
        b[12] = 0
        binding.set_raw_data(bytes(b))
    expected = {n: objects_hash(files[n]) for n in changed}
    for n in changed:
        diff = {p for p, d in before[n].items() if expected[n].get(p) != d}
        if n == "level2":
            allowed = {NEXT_TAB_KEY}
        else:
            allowed = {e[k] for e in entries if e["scene"] == n for k in ("tmp", "binding")}
        need(diff == allowed, f"{n}: неожиданные изменения {diff} вместо {allowed}")
        extra = set(expected[n]) - set(before[n])
        need(extra == ({tid, mid, aid} if n == "resources.assets" else set()),
             f"{n}: неожиданные новые объекты {extra}")
    inventory["resources.assets"] |= {tid, mid, aid}
    print(f"  новые объекты resources.assets: {tid}, {mid}, {aid}", flush=True)

    blob = env.file.save(packer="original")
    del env, benv, files, trees
    gc.collect()
    dst.write_bytes(blob)
    del blob
    gc.collect()

    test = UnityPy.load(str(dst))
    tf = indexed_files(test)
    need({n: set(f.objects) for n, f in tf.items()} == inventory, "набор объектов в пересобранном data.unity3d не совпал")
    for n in changed:
        need(objects_hash(tf[n]) == expected[n], f"{n}: хеши объектов не совпали после пересборки")
    verify_resources_objects(tf["resources.assets"], (tid, mid, aid), atlas_img)
    del tf, test
    gc.collect()
    return tid, mid, aid


# проверка установленного

def verify_strings_file(path: Path, rows):
    env = UnityPy.load(str(path))
    found = {}
    for obj in env.objects:
        if obj.type.name != "MonoBehaviour":
            continue
        tt = obj.read_typetree()
        table = tt.get("m_Name", "").rsplit("_", 1)[0]
        if table not in rows:
            continue
        for e in tt["m_TableData"]:
            key = str(e["m_Id"])
            if key in rows[table]:
                found.setdefault(table, {})[key] = e["m_Localized"]
    del env
    gc.collect()
    problems = []
    for table, want in rows.items():
        got = found.get(table, {})
        missing = [k for k in want if k not in got]
        diff = [k for k in want if k in got and got[k] != want[k]]
        if missing:
            problems.append(f"{table}: не найдено строк {len(missing)}")
        if diff:
            problems.append(f"{table}: строк с другим текстом {len(diff)}")
    return problems


def verify_locales_file(path: Path):
    env = UnityPy.load(str(path))
    en = ko = None
    for obj in env.objects:
        if obj.type.name != "MonoBehaviour":
            continue
        tt = obj.read_typetree()
        code = (tt.get("m_Identifier") or {}).get("m_Code")
        if code == "en":
            en = tt
        elif code == "ko":
            ko = tt
    del env
    gc.collect()
    problems = []
    if en is None:
        problems.append("локаль с кодом en не найдена")
    elif en.get("m_Name") != "Русский" or en.get("m_LocaleName") != "Русский":
        problems.append(f"локаль en называется {en.get('m_Name')!r}/{en.get('m_LocaleName')!r}, ожидалось 'Русский'")
    if ko is None:
        problems.append("локаль с кодом ko не найдена")
    return problems


def verify_defaults_file(path: Path, plan):
    env = UnityPy.load(str(path))
    problems = []
    hits = {name: 0 for name in plan}
    for o in env.objects:
        if o.type.name != "MonoBehaviour":
            continue
        try:
            tt = o.read_typetree()
        except Exception:
            continue
        name = tt.get("m_Name") if isinstance(tt, dict) else None
        if name not in plan:
            continue
        refs = {r["rid"]: r for r in tt["references"]["RefIds"]}
        for pi, page in enumerate(tt["popup"]["pages"]):
            for e in page["elements"]:
                r = refs.get(e["rid"])
                if not r:
                    continue
                d = r["data"]
                for ch in plan[name]:
                    if ch["page"] != pi or not (d.get("id") or "").startswith(ch.get("id") or "\0"):
                        continue
                    hits[name] += 1
                    label = f"{name} p{pi} {ch.get('element')}"
                    if ch.get("sx") and abs(d["size"]["x"] - float(ch["sx"])) > 0.01:
                        problems.append(f"{label}: ширина {d['size']['x']}, ожидалось {ch['sx']}")
                    if ch.get("sy") and abs(d["size"]["y"] - float(ch["sy"])) > 0.01:
                        problems.append(f"{label}: высота {d['size']['y']}, ожидалось {ch['sy']}")
                    ov = d.get("overrides") or {}
                    if ch.get("fs1") and (not ov.get("fontSize") or abs(ov.get("fontSizeValue", 0) - float(ch["fs1"])) > 0.01):
                        problems.append(f"{label}: кегль overrides не {ch['fs1']}")
                    if ch.get("ls") and (not ov.get("lineSpacing")
                                         or abs(ov.get("lineSpacingValue", 0) - (float(ch["ls"]) - 1.0) * 100.0) > 0.01):
                        problems.append(f"{label}: lineSpacing overrides не {ch['ls']}")
    for doc, entries in plan.items():
        if hits[doc] != len(entries):
            problems.append(f"вёрстка {doc}: найдено правок {hits[doc]} из {len(entries)}")
    hint = [o for o in env.objects if o.path_id == CLOSE_HINT]
    if not hint:
        problems.append("CloseHint не найден")
    else:
        x = None
        for c in hint[0].read().m_Component:
            if c.component.type.name in ("Transform", "RectTransform"):
                tr = c.component.read()
                for ch in tr.m_Children:
                    cg = ch.read().m_GameObject.read()
                    if getattr(cg, "m_Name", "") == "Image":
                        readers = [o for o in env.objects if o.path_id == ch.path_id]
                        if readers:
                            x = readers[0].read_typetree()["m_AnchoredPosition"]["x"]
        if x is None or abs(x - ICON_X) > 0.01:
            problems.append(f"иконка CloseHint: x={x}, ожидалось {ICON_X}")
    del env
    gc.collect()
    return problems


def verify_catalog_file(path: Path):
    data = path.read_bytes()
    problems = []
    for name in crc_targets():
        hits = find_crc_offset(data, name)
        if len(hits) != 1:
            problems.append(f"записей для {name} в catalog.bin: {len(hits)}")
        elif struct.unpack_from("<I", data, hits[0])[0] != 0:
            problems.append(f"crc для {name} не обнулён")
    return problems


def verify_data_file(path: Path, template_path: Path, atlas_img, entries):
    env = UnityPy.load(str(path))
    benv = UnityPy.load(str(template_path))
    node = next(o for o in benv.objects if o.path_id == TEMPLATE_OBJECT)._get_typetree_node()
    files = indexed_files(env)
    res = files["resources.assets"]
    problems = []
    if res.unity_version != UNITY_VERSION:
        problems.append(f"версия Unity {res.unity_version}, ожидалась {UNITY_VERSION}")
    aid = mid = tid = None
    for pid, o in res.objects.items():
        try:
            if o.type.name == "Texture2D":
                if o.peek_name() == "INARI_RU_Atlas":
                    tid = pid
            elif o.type.name == "Material":
                if o.peek_name() == "INARI_RU_Material":
                    mid = pid
            elif o.type.name == "MonoBehaviour":
                raw = o.get_raw_data()
                if len(raw) > 40 and raw[32:40] == b"INARI_RU":
                    aid = pid
        except Exception:
            continue
    if None in (tid, mid, aid):
        problems.append("служебные объекты атласа надписей не найдены (data.unity3d не пропатчен)")
    else:
        try:
            verify_resources_objects(res, (tid, mid, aid), atlas_img)
        except InstallError as exc:
            problems.append(str(exc))
    for e in entries:
        f = files[e["scene"]]
        try:
            tr = f.objects[e["tmp"]].read_typetree(nodes=node)
        except Exception as exc:
            problems.append(f"{e['name']}: TMP не читается: {exc}")
            continue
        want_text = f"<sprite={e['index']} tint=1>"
        if tr.get("m_text") != want_text:
            problems.append(f"{e['name']}: текст TMP {tr.get('m_text')!r}, ожидалось {want_text!r}")
        if aid is not None and tr.get("m_spriteAsset", {}).get("m_PathID") != aid:
            problems.append(f"{e['name']}: TMP не ссылается на атлас надписей")
        if tr.get("m_HorizontalAlignment") != 32 or tr.get("m_VerticalAlignment") != 4096:
            problems.append(f"{e['name']}: выравнивание TMP не геометрическое")
        raw = f.objects[e["binding"]].get_raw_data()
        if len(raw) != 60 or raw[12] != 0:
            problems.append(f"{e['name']}: BossProfileText не отключён (байт 12 = {raw[12] if len(raw) > 12 else '?'})")
    try:
        x = files["level2"].objects[NEXT_TAB_KEY].read().m_AnchoredPosition.x
        if abs(x - NEXT_TAB_KEY_PATCHED_X) > 0.01:
            problems.append(f"кнопка E: NextTabKey x={x}, ожидалось {NEXT_TAB_KEY_PATCHED_X}")
    except Exception as exc:
        problems.append(f"кнопка E: не читается NextTabKey: {exc}")
    del env, benv, files
    gc.collect()
    return problems


def verify_installed(game_data: Path, res: Resources, verbose=False):
    problems = []
    sections = []

    def run(title, fn):
        try:
            found = fn()
        except Exception as exc:
            found = [f"ошибка: {exc}"]
        sections.append((title, found))
        problems.extend(found)

    run("Строки перевода", lambda: verify_strings_file(game_data / FILES["strings"], res.rows))
    run("Название локали", lambda: verify_locales_file(game_data / FILES["locales"]))
    plan = res.plan
    run("Вёрстка журнала и иконка CloseHint", lambda: verify_defaults_file(game_data / FILES["defaults"], plan))
    run("CRC в catalog.bin", lambda: verify_catalog_file(game_data / FILES["catalog"]))
    atlas_img, entries = res.prepare_art(verbose=False)
    run("Представления боссов и кнопка E",
        lambda: verify_data_file(game_data / FILES["data"], game_data / FILES["defaults"], atlas_img, entries))
    if verbose:
        for title, found in sections:
            print(("  OK   " if not found else "  СБОЙ ") + title)
            for line in found:
                print("         " + line)
    return problems


# режимы

def check_space(game_data: Path, manifest):
    data_size = (game_data / FILES["data"]).stat().st_size
    need_free = data_size * 3 + 100 * 1024 * 1024
    free = shutil.disk_usage(game_data).free
    need(free >= need_free,
         f"недостаточно места на диске игры: свободно {human_size(free)}, нужно около {human_size(need_free)}")
    backup_need = sum(e["size"] for e in manifest["game"]["original"].values())
    sdir = state_dir()
    sdir.mkdir(parents=True, exist_ok=True)
    free_state = shutil.disk_usage(sdir).free
    need(free_state >= backup_need + 50 * 1024 * 1024,
         f"недостаточно места для резервной копии в {sdir}: свободно {human_size(free_state)}, "
         f"нужно около {human_size(backup_need + 50 * 1024 * 1024)}")


def cmd_install(args):
    if args.dry_run:
        print("[dry-run] файлы игры не изменяются")
    game_data = resolve_game(args.game)
    init_deps()
    res = load_resources(args)
    print(f"Игра: {game_data.parent}")
    check_structure(game_data)
    if inari_running():
        raise InstallError("INARI Playtest запущена. Закройте игру и повторите")
    manifest = res.manifest
    orig = manifest["game"]["original"]

    snapshot = {}
    originals = {}
    for key, rel in FILES.items():
        p = game_data / rel
        h = sha256_file(p)
        snapshot[key] = (h, p.stat().st_size)
        originals[key] = h == orig[rel]["sha256"] and p.stat().st_size == orig[rel]["size"]

    buildid = read_buildid(game_data)
    expected_build = str(manifest["game"].get("buildid", "?"))
    if buildid:
        print(f"Версия игры: Steam build {buildid}" + ("" if buildid == expected_build else f" (установщик проверен на build {expected_build})"))
    else:
        print("Версия игры: appmanifest не найден, проверка по хешам файлов")

    all_original = all(originals.values())
    if all_original:
        state = "clean"
        print("Файлы игры совпадают с оригинальными - установка с нуля")
    else:
        problems = verify_installed(game_data, res)
        if not problems and not args.reinstall:
            print(f"Перевод уже установлен (версия ресурсов {res.version})")
            print("Повторная установка не требуется. Переустановить заново: --reinstall, проверить: --verify")
            if not (backup_dir(game_data) / "meta.json").is_file():
                print("Резервная копия оригиналов не найдена: восстановить оригиналы можно через Steam: "
                      "Свойства -> Установленные файлы -> Проверить целостность файлов")
            return 0
        missing = [FILES[k] for k in FILES
                   if not originals[k] and not valid_backup_file(game_data, FILES[k], orig[FILES[k]])]
        if missing:
            raise InstallError(
                "файлы игры не совпадают с оригинальными и их нет в резервной копии:\n  " + "\n  ".join(missing)
                + "\nПохоже, игра обновлена или файлы изменены. Восстановите оригиналы "
                  "(Steam -> Свойства -> Установленные файлы -> Проверить целостность файлов) и повторите установку"
            )
        state = "reinstall"
        print("Найдена предыдущая установка или резервная копия - пересоберу файлы из оригиналов")

    if args.dry_run:
        print("Будут изменены файлы:")
        for key in REPLACE_ORDER:
            print(f"  {FILES[key]}" + ("" if originals[key] else "  (из резервной копии)"))
        print(f"Резервная копия оригиналов: {backup_dir(game_data)}")
        print("dry-run завершён, ничего не записано")
        return 0

    if not args.yes and not confirm("Установить русский перевод в игру? Оригиналы будут сохранены в резервной копии"):
        print("Отменено")
        return 1

    check_space(game_data, manifest)
    bdir = ensure_backup(game_data, manifest, originals)
    print("Резервная копия оригиналов:", bdir)
    print("Подготовка надписей боссов...")
    atlas_img, entries = res.prepare_art(verbose=True)

    targets = {key: game_data / rel for key, rel in FILES.items()}
    temps = {key: t.with_name(t.name + ".inari-ru.tmp") for key, t in targets.items()}
    for p in temps.values():
        p.unlink(missing_ok=True)
    try:
        sources = {key: backup_file_path(game_data, rel) for key, rel in FILES.items()}
        print("Сборка бандла строк...", flush=True)
        stats = patch_strings(sources["strings"], temps["strings"], res.rows)
        total = sum(v[0] for v in stats.values())
        print(f"  вшито строк: {total} в {len(stats)} таблицах")
        problems = verify_strings_file(temps["strings"], res.rows)
        need(not problems, "проверка бандла строк: " + "; ".join(problems))

        print("Сборка локали...", flush=True)
        patch_locales(sources["locales"], temps["locales"])
        problems = verify_locales_file(temps["locales"])
        need(not problems, "проверка локали: " + "; ".join(problems))

        print("Сборка вёрстки журнала и интерфейса...", flush=True)
        patch_defaults(sources["defaults"], temps["defaults"], res.plan)
        problems = verify_defaults_file(temps["defaults"], res.plan)
        need(not problems, "проверка вёрстки: " + "; ".join(problems))

        print("Правка catalog.bin...", flush=True)
        patch_catalog(sources["catalog"], temps["catalog"])
        problems = verify_catalog_file(temps["catalog"])
        need(not problems, "проверка catalog.bin: " + "; ".join(problems))

        print("Сборка data.unity3d (надписи боссов и кнопка E, это самый долгий шаг)...", flush=True)
        patch_data(sources["data"], temps["data"], sources["defaults"], atlas_img, entries)

        if inari_running():
            raise InstallError("INARI Playtest запущена. Закройте игру и повторите")
        for key in REPLACE_ORDER:
            target = targets[key]
            p = target
            need(p.is_file(), f"пропал файл {p}")
            need((sha256_file(p), p.stat().st_size) == snapshot[key],
                 f"файл {FILES[key]} изменился во время установки; ничего не заменено")
        for key in REPLACE_ORDER:
            target = targets[key]
            shutil.copymode(target, temps[key])
            os.replace(temps[key], target)
            print("  заменён", FILES[key])
        temps.clear()
        print("Готово: русский перевод установлен")
        print("Резервная копия оригиналов:", bdir)
        print("Шрифты, DLL и сохранения не изменялись")
        return 0
    finally:
        for p in temps.values():
            try:
                p.unlink(missing_ok=True)
            except OSError:
                pass


def cmd_restore(args):
    game_data = resolve_game(args.game)
    print(f"Игра: {game_data.parent}")
    check_structure(game_data)
    if inari_running():
        raise InstallError("INARI Playtest запущена. Закройте игру и повторите")
    meta = read_backup(game_data)
    print("Резервная копия:", backup_dir(game_data), f"от {meta.get('created', '?')}")
    if args.dry_run:
        print("Будут восстановлены:", ", ".join(FILES[k] for k in RESTORE_ORDER))
        print("dry-run завершён, ничего не записано")
        return 0
    if not args.yes and not confirm("Вернуть оригинальные файлы игры из резервной копии?"):
        print("Отменено")
        return 1
    need_free = sum(e["size"] for e in meta["files"].values()) + 20 * 1024 * 1024
    free = shutil.disk_usage(game_data).free
    need(free >= need_free, f"недостаточно места: свободно {human_size(free)}, нужно {human_size(need_free)}")
    temps = {}
    try:
        for key, rel in FILES.items():
            target = game_data / rel
            tmp = target.with_name(target.name + ".inari-ru.tmp")
            tmp.unlink(missing_ok=True)
            shutil.copy2(backup_file_path(game_data, rel), tmp)
            entry = meta["files"][rel]
            need(tmp.stat().st_size == entry["size"] and sha256_file(tmp) == entry["sha256"],
                 f"копия {rel} повреждена при восстановлении")
            temps[key] = tmp
        if inari_running():
            raise InstallError("INARI Playtest запущена. Закройте игру и повторите")
        for key in RESTORE_ORDER:
            target = game_data / FILES[key]
            shutil.copymode(target, temps[key])
            os.replace(temps[key], target)
            print("  восстановлен", FILES[key])
        temps.clear()
        print("Готово: оригинальные файлы игры восстановлены")
        print("Сохранения и настройки не менялись")
        return 0
    finally:
        for p in temps.values():
            try:
                p.unlink(missing_ok=True)
            except OSError:
                pass


def cmd_verify(args):
    game_data = resolve_game(args.game)
    init_deps()
    res = load_resources(args)
    print(f"Игра: {game_data.parent}")
    check_structure(game_data)
    print(f"Проверка перевода (версия ресурсов {res.version}):", flush=True)
    problems = verify_installed(game_data, res, verbose=True)
    if problems:
        print("НАЙДЕНЫ ПРОБЛЕМЫ:")
        for line in problems:
            print("  -", line)
        return 1
    print("Всё на месте: перевод установлен и проверен")
    return 0


def parse_args(argv):
    ap = argparse.ArgumentParser(
        description="Установщик русского перевода INARI Playtest (Steam, Windows / Linux Proton)")
    ap.add_argument("--game", help="папка игры INARI Playtest или Inari_Data")
    ap.add_argument("--resources", help="локальная папка resources вместо загрузки с GitHub")
    ap.add_argument("--ref", default=REF, help=f"ветка или тег GitHub (по умолчанию {REF})")
    ap.add_argument("--base-url", help="свой базовый URL вместо raw.githubusercontent.com")
    ap.add_argument("--dry-run", action="store_true", help="проверить и показать план, ничего не меняя")
    ap.add_argument("--reinstall", action="store_true", help="пересобрать файлы из резервной копии оригиналов")
    ap.add_argument("--restore", action="store_true", help="вернуть оригинальные файлы игры")
    ap.add_argument("--verify", action="store_true", help="проверить установленный перевод")
    ap.add_argument("--yes", "-y", action="store_true", help="не задавать вопросов")
    ap.add_argument("--version", action="version", version=f"inari_ru_install {INSTALLER_VERSION}")
    return ap.parse_args(argv)


def main(argv=None):
    args = parse_args(sys.argv[1:] if argv is None else argv)
    try:
        if args.restore and args.verify:
            raise InstallError("--restore и --verify вместе не используются")
        if args.restore:
            return cmd_restore(args)
        if args.verify:
            return cmd_verify(args)
        return cmd_install(args)
    except InstallError as exc:
        print("\nОШИБКА:", exc, file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nПрервано пользователем", file=sys.stderr)
        return 130
    except Exception as exc:
        if os.environ.get("INARI_RU_DEBUG"):
            raise
        print("\nНЕПРЕДВИДЕННАЯ ОШИБКА:", repr(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
