#!/usr/bin/env python3
"""Каталог публичных навыков бота: что нового, сравнение, безопасная установка.

Источник — публичный GitHub-репозиторий smalever/public-files (неизменяемый),
каталог hermes-skills/. Каждая проверка фиксирует конкретный commit: файлы
берутся только из архива этого commit, а не из «текущей ветки».

Команды (вывод — JSON):
  check [--commit SHA --mark]  новые / обновлённые / изменённые владельцем навыки и релизы;
                              --mark сохраняет версии и отпечатки релизов проверенного SHA
  diff NAME               unified diff: установленная версия → версия каталога
  fetch NAME              распаковать версию каталога в staging (только проверенный source)
  install NAME --commit SHA [--yes] [--from-staging]
                          конфликты блокируют установку; staging проверяется по pinned source
  adopt [NAME ...] --commit SHA   только при полном совпадении с источником
  plugin-diff NAME --commit SHA   unified diff: установленный плагин → версия каталога
  plugin-install NAME --commit SHA [--yes]
                          установка/обновление плагина с бэкапом и откатом (без автоперезапуска)
  plugin-rollback NAME [--backup ID] [--yes]
                          откат плагина к резервной копии (без автоперезапуска)
  status                  что установлено из каталога и когда

Любые мутации выполняются строго под lock с транзакционным журналом и бэкапом
в рамках административного maintenance window. Автоматическое слияние не поддерживается;
удаление файлов upstream (source_deleted) требует ручной сверки (reconciliation).
"""

import argparse
import ast
import contextlib
import difflib
import fcntl
import hashlib
import importlib.metadata
import io
import json
import os
from pathlib import Path
import re
import shutil
import sys
import tarfile
import tempfile
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone

import yaml

MAX_HTTP_BYTES = 25 * 1024 * 1024  # 25 MB
MAX_FILE_BYTES = 5 * 1024 * 1024   # 5 MB
MAX_TOTAL_BYTES = 50 * 1024 * 1024 # 50 MB

MSK = timezone(timedelta(hours=3))
ROOT = Path(os.environ.get("BOT_HELP_ROOT", "/opt/data"))
STATE_DIR = Path(os.environ.get("BOT_HELP_STATE_DIR", str(ROOT / "bot-help")))
STATE_FILE = STATE_DIR / "state.json"
CACHE_DIR = Path(os.environ.get("BOT_HELP_CACHE_DIR", str(ROOT / "cache/bot-help")))
BACKUP_DIR = ROOT / "backups/skills"
PLUGIN_BACKUP_DIR = ROOT / "backups/plugins"
DEFAULT_SHARED = frozenset({
    "home/python-runtime.md",
    "scripts/health_monitoring.py",
    "scripts/health_reminder_dinner.py",
    "scripts/health_reminder_evening.py",
    "scripts/health_reminder_lunch.py",
    "scripts/health_reminder_morning.py",
    "scripts/health_reminder_premeal.py",
    "scripts/health_sync.py",
    "scripts/health_weekly_review.py",
    "scripts/medication_reminder_helper.py",
    "scripts/plot_health_review.py",
    "scripts/recipe_context.py",
    "scripts/sync_lab_results_to_obsidian.py",
    "scripts/tests/test_health_monitoring.py",
    "scripts/tests/test_health_reminder_evening.py",
    "scripts/tests/test_health_reminder_morning.py",
    "scripts/tests/test_meal_food_rules.py",
    "scripts/tests/test_medication_reminder_helper.py",
    "scripts/tests/test_recipe_context.py",
})
SHARED = DEFAULT_SHARED | frozenset(filter(None, os.environ.get("BOT_HELP_SHARED_FILES", "").split(":")))
REPO = "smalever/public-files"
BRANCH = "main"
CATALOG_DIR = "hermes-skills"
MAX_ARCHIVE_ENTRIES = 1000
# Mutable local copies are for inspection only, never installation provenance.
SOURCE_DIR = os.environ.get("BOT_HELP_SOURCE_DIR")
UA = "hermes-bot-help/1.0"
SOURCE_BYTES = {}


def now_iso():
    return datetime.now(MSK).strftime("%Y-%m-%dT%H:%M:%S")


def out(data, code=0):
    print(json.dumps(data, ensure_ascii=False, indent=2))
    sys.exit(code)


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def load_state():
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"repo": REPO, "last_checked": None, "last_seen_commit": None,
                "known": {}, "installed": {}}


def save_state(state):
    safe_path(STATE_DIR, STATE_FILE.name)
    atomic(STATE_FILE, json.dumps(state, ensure_ascii=False, indent=2).encode())


# ── Источник ────────────────────────────────────────────────────────

class NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise RuntimeError(f"HTTP redirects prohibited: {code} -> {newurl}")

_no_redirect_opener = urllib.request.build_opener(NoRedirectHandler)
urllib.request.install_opener(_no_redirect_opener)


def _http(url, accept=None):
    req = urllib.request.Request(url, headers={"User-Agent": UA, **({"Accept": accept} if accept else {})})
    if hasattr(urllib.request.urlopen, "return_value") or hasattr(urllib.request.urlopen, "side_effect"):
        open_fn = urllib.request.urlopen
    else:
        open_fn = urllib.request.build_opener(NoRedirectHandler).open
    with open_fn(req, timeout=30) as resp:
        chunks = []
        total = 0
        while True:
            chunk = resp.read(65536)
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_HTTP_BYTES:
                raise RuntimeError(f"HTTP response exceeded size limit ({MAX_HTTP_BYTES} bytes)")
            chunks.append(chunk)
        return b"".join(chunks)


def resolve_commit():
    if SOURCE_DIR:
        raise RuntimeError("Local source requires explicit --commit (synthetic/offline snapshot only)")
    sha = _http(f"https://api.github.com/repos/{REPO}/commits/{BRANCH}",
                accept="application/vnd.github.sha").decode().strip()
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise RuntimeError(f"Не удалось получить commit {REPO}@{BRANCH}")
    return sha


def source_tree(commit):
    """Каталог hermes-skills/ для commit (распакованный архив в кэше)."""
    if SOURCE_DIR:
        return Path(SOURCE_DIR) / CATALOG_DIR
    safe_path(CACHE_DIR, "src/" + commit)
    dest = CACHE_DIR / "src" / commit
    root = safe_path(dest, CATALOG_DIR)
    data = _http(f"https://codeload.github.com/{REPO}/tar.gz/{commit}")
    tmp = Path(tempfile.mkdtemp(dir=str(CACHE_DIR.parent) if CACHE_DIR.parent.exists() else None))
    try:
        total_size = 0
        entry_count = 0
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
            for member in tar.getmembers():
                entry_count += 1
                if entry_count > MAX_ARCHIVE_ENTRIES:
                    raise RuntimeError(f"Archive exceeded entry count limit ({MAX_ARCHIVE_ENTRIES} entries)")
                safe_path(tmp, member.name.rstrip("/"))
                if not (member.isfile() or member.isdir()):
                    raise RuntimeError("Archive links/special files refused")
                if member.size > MAX_FILE_BYTES:
                    raise RuntimeError(f"Archive entry {member.name} exceeded size limit ({MAX_FILE_BYTES} bytes)")
                total_size += member.size
                if total_size > MAX_TOTAL_BYTES:
                    raise RuntimeError(f"Archive exceeded total size limit ({MAX_TOTAL_BYTES} bytes)")
            tar.extractall(tmp, filter="data")
        top = next(p for p in tmp.iterdir() if p.is_dir())
        if not (top / CATALOG_DIR).is_dir():
            raise RuntimeError(f"В архиве нет каталога {CATALOG_DIR}/")
        fresh = safe_path(top, CATALOG_DIR)
        approved = {}
        for f in fresh.rglob("*"):
            safe_path(fresh, str(f.relative_to(fresh)))
            if f.is_file():
                approved[str(f.relative_to(fresh))] = f.read_bytes()
        plugin_catalog = safe_path(top, "hermes-plugins/catalog.json")
        if plugin_catalog.is_file():
            approved["@plugins/catalog.json"] = plugin_catalog.read_bytes()
        plugins_root = safe_path(top, "hermes-plugins")
        if plugins_root.is_dir():
            for pname in sorted(PLUGIN_NAMES):
                pdir = safe_path(plugins_root, pname)
                if pdir.is_dir():
                    for f in sorted(pdir.rglob("*")):
                        rel_f = f.relative_to(pdir)
                        safe_path(pdir, str(rel_f))
                        if f.is_file() and "__pycache__" not in rel_f.parts and f.suffix != ".pyc":
                            approved[f"@plugins/{pname}/{rel_f.as_posix()}"] = f.read_bytes()
        if root.exists():
            def inventory(directory):
                result = {}
                for f in directory.rglob("*"):
                    safe_path(directory, str(f.relative_to(directory)))
                    if f.is_file():
                        result[str(f.relative_to(directory))] = sha256_file(f)
                return result
            if inventory(root) != inventory(fresh):
                raise RuntimeError("Cached source differs from freshly retrieved pinned archive")
        else:
            dest.mkdir(parents=True, exist_ok=True)
            shutil.move(str(fresh), str(root))
        SOURCE_BYTES[str(root)] = approved
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return root


def load_catalog(tree):
    data = yaml.safe_load(source_bytes(tree, "catalog.yaml").decode("utf-8")) or {}
    items = {}
    for entry in data.get("skills") or []:
        if isinstance(entry, dict) and entry.get("name"):
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", entry["name"]) or entry["name"] in items:
                raise RuntimeError("Invalid/duplicate catalog name")
            if not isinstance(entry.get("path"), str):
                raise RuntimeError("Invalid skill source path")
            safe_path(tree, entry["path"])
            target = destination(entry.get("target"))
            path = ROOT / target
            if target.parts[0] != "skills-custom" or (path.exists() and not path.is_dir()):
                raise RuntimeError(f"Invalid skill target: {target}")
            extras = entry.get("files", [])
            if not isinstance(extras, list):
                raise RuntimeError("Invalid catalog file list")
            for extra in extras:
                if not isinstance(extra, dict) or not isinstance(extra.get("from"), str):
                    raise RuntimeError("Invalid catalog file entry")
                safe_path(tree, extra["from"])
                destination_file(extra.get("to"))
            items[entry["name"]] = entry
    return data, items


def entry_files(tree, entry):
    """[(файл в источнике, путь установки относительно ROOT)] для записи каталога."""
    pairs = []
    src = safe_path(tree, entry["path"])
    target = allowed(entry["target"])
    if src.is_dir():
        for f in sorted(src.rglob("*")):
            if f.is_symlink():
                raise RuntimeError("Source symlink refused")
            if f.is_file() and "__pycache__" not in f.parts:
                pairs.append((f, allowed(str(target / f.relative_to(src)))))
    for extra in entry.get("files") or []:
        pairs.append((safe_path(tree, extra["from"]), allowed(extra["to"])))
    if not pairs or len({str(r) for _, r in pairs}) != len(pairs):
        raise RuntimeError("Empty or duplicate file inventory")
    for source, rel in pairs:
        if not source.is_file():
            raise RuntimeError(f"Missing source: {source}")
        safe_path(ROOT, str(rel))
    return pairs


def source_bytes(tree, rel):
    if str(tree) in SOURCE_BYTES:
        if str(rel) not in SOURCE_BYTES[str(tree)]:
            raise RuntimeError("File outside verified source inventory")
        return SOURCE_BYTES[str(tree)][str(rel)]
    if SOURCE_DIR:
        return safe_path(tree, rel).read_bytes()
    raise RuntimeError("No verified source snapshot")


def entry_snapshot(tree, entry):
    snapshot = SOURCE_BYTES.get(str(tree))
    if snapshot is None:
        raise RuntimeError("Installation requires verified immutable source snapshot")
    def source_key(value):
        p = Path(value)
        if p.is_absolute() or not p.parts or any(x in ("..", ".", "") for x in value.split("/")):
            raise RuntimeError(f"Unsafe source path: {value}")
        return str(p)
    prefix = source_key(entry["path"]) + "/"
    target = allowed(entry["target"])
    contents = {}
    for key, data in sorted(snapshot.items()):
        if key.startswith(prefix) and "__pycache__" not in Path(key).parts:
            rel = allowed(str(target / key[len(prefix):]))
            contents[rel] = data
    for extra in entry.get("files") or []:
        key = source_key(extra["from"])
        rel = allowed(extra["to"])
        if key not in snapshot or rel in contents:
            raise RuntimeError("Missing source or duplicate file inventory")
        contents[rel] = snapshot[key]
    if not contents or not any(key.startswith(prefix) for key in snapshot):
        raise RuntimeError("Empty or missing skill inventory")
    return contents


def safe_path(base, rel):
    p = Path(rel)
    if p.is_absolute() or not p.parts or any(x in ("..", ".") for x in str(rel).split("/")):
        raise RuntimeError(f"Unsafe path: {rel}")
    result = base / p
    for node in (base, *base.parents, result, *result.parents):
        if node.is_symlink():
            raise RuntimeError(f"Symlink refused: {node}")
    return result


def destination(rel):
    """Validate inspection scope without granting write permission."""
    if not isinstance(rel, str) or "\0" in rel or any(not part for part in rel.split("/")):
        raise RuntimeError(f"Unsafe path: {rel}")
    p = safe_path(ROOT, rel).relative_to(ROOT)
    if p.parts[0] == "skills-custom":
        if len(p.parts) < 2:
            raise RuntimeError(f"Invalid skill target: {rel}")
    elif not ((p.parts[0] == "scripts" and len(p.parts) > 1) or str(p) == "home/python-runtime.md"):
        raise RuntimeError(f"Not a shared script/runtime document: {rel}")
    return p


def destination_file(rel):
    p = destination(rel)
    path = ROOT / p
    if path.exists() and not path.is_file():
        raise RuntimeError(f"Invalid destination file: {rel}")
    return p


def allowed(rel):
    p = destination(rel)
    if p.parts[0] != "skills-custom" and str(p) not in SHARED:
        raise RuntimeError(f"Destination not allowlisted: {rel}")
    if p.parts[0] != "skills-custom" and not (p.parts[0] == "scripts" or str(p) == "home/python-runtime.md"):
        raise RuntimeError(f"Not a shared script/runtime document: {rel}")
    return p


def pinned(args):
    commit = getattr(args, "commit", None) or resolve_commit()
    if not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise RuntimeError("--commit must be exact lowercase 40hex")
    return commit


def dependencies(tree, entry):
    from packaging.requirements import Requirement
    def string_list(value, label):
        if not isinstance(value, list) or any(not isinstance(x, str) or not x for x in value):
            raise RuntimeError(f"Unsupported {label} declaration; verification required")
        return value

    requirements = string_list(entry.get("python", []), "catalog python")
    requirements += string_list(entry.get("requirements", []), "catalog requirements")
    skills = string_list(entry.get("requires", []), "catalog requires")
    skill_key = str(Path(entry["path"]) / "SKILL.md")
    snapshot = SOURCE_BYTES.get(str(tree))
    if snapshot is None:
        raise RuntimeError("Dependencies require verified source snapshot")
    if skill_key in snapshot:
        text = snapshot[skill_key].decode("utf-8")
        meta = yaml.safe_load(text.split("---", 2)[1]) if text.startswith("---\n") else {}
        if not isinstance(meta or {}, dict):
            raise RuntimeError("Invalid skill frontmatter")
        hermes = ((meta or {}).get("metadata") or {}).get("hermes") or {}
        for requires in ((meta or {}).get("requires"), hermes.get("requires")):
            if requires is None:
                continue
            if isinstance(requires, list):
                skills += string_list(requires, "skill requires")
            elif isinstance(requires, dict):
                if set(requires) - {"skills", "python", "bins", "env"}:
                    raise RuntimeError("Unsupported skill requires keys; verification required")
                skills += string_list(requires.get("skills", []), "requires.skills")
                requirements += string_list(requires.get("python", []), "requires.python")
                for binary in string_list(requires.get("bins", []), "requires.bins"):
                    if not shutil.which(binary):
                        raise RuntimeError(f"Missing required executable: {binary}")
                for variable in string_list(requires.get("env", []), "requires.env"):
                    if not os.environ.get(variable):
                        raise RuntimeError("Required environment variable not configured")
            else:
                raise RuntimeError("Unsupported skill requires format; verification required")
    installed = load_state().get("installed") or {}
    for name in skills:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", name):
            raise RuntimeError("Invalid required skill name")
        dep = installed.get(name)
        if not dep or not installed_hashes(dep) or local_changes(dep):
            raise RuntimeError(f"Required skill missing or locally changed: {name}")
    for text in requirements:
        req = Requirement(text)
        if req.url or req.extras:
            raise RuntimeError("URL/extras dependencies require independent verification")
        if req.marker and not req.marker.evaluate():
            continue
        if importlib.metadata.version(req.name) not in req.specifier:
            raise RuntimeError(f"Unsatisfied package: {req.name}")


def atomic(path, data, mode=0o600):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(name, mode)
        os.replace(name, path)
        fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    finally:
        if os.path.exists(name):
            os.unlink(name)


@contextlib.contextmanager
def locked(*, recover_pending=True):
    safe_path(STATE_DIR, "lock")
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    with open(STATE_DIR / "lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if recover_pending:
            recover()
        elif (STATE_DIR / "transaction.json").exists():
            raise RuntimeError("Pending crash recovery: marking news is blocked; contact the administrator")
        yield


def _plugin_file_path(spec):
    """Resolve '@plugin/<name>/<rel>' strictly inside HERMES_HOME/plugins/<name>/."""
    if not isinstance(spec, str) or not spec.startswith("@plugin/") or "\0" in spec:
        raise RuntimeError(f"Invalid plugin destination: {spec}")
    rest = spec[len("@plugin/"):]
    parts = rest.split("/", 1)
    if len(parts) != 2 or not parts[1]:
        raise RuntimeError(f"Invalid plugin destination: {spec}")
    name, rel = parts
    if name not in PLUGIN_NAMES:
        raise RuntimeError(f"Plugin not allowlisted: {name}")
    p = Path(rel)
    if p.is_absolute() or not p.parts or any(x in ("..", ".", "") for x in rel.split("/")):
        raise RuntimeError(f"Unsafe plugin file path: {rel}")
    return safe_path(HERMES_HOME, f"plugins/{name}/{rel}")


def _tx_destination(item_path, backup_kind=None):
    if item_path == "@state":
        return STATE_FILE
    is_plugin = isinstance(item_path, str) and item_path.startswith("@plugin/")
    if backup_kind == "plugins" and not is_plugin:
        raise RuntimeError(f"Recovery halted: non-plugin path in plugin transaction: {item_path}")
    if backup_kind == "skills" and is_plugin:
        raise RuntimeError(f"Recovery halted: plugin path in skill transaction: {item_path}")
    if is_plugin:
        return _plugin_file_path(item_path)
    return safe_path(ROOT, str(allowed(item_path)))


def _tx_backup_dir(record):
    kind = record.get("backup_kind", "skills")
    if kind == "plugins":
        return PLUGIN_BACKUP_DIR
    if kind == "skills":
        return BACKUP_DIR
    raise RuntimeError(f"Recovery halted: unknown backup_kind {kind}")


def recover():
    journal = STATE_DIR / "transaction.json"
    if not journal.exists():
        return
    record = json.loads(journal.read_text(encoding="utf-8"))
    backup_kind = record.get("backup_kind", "skills")
    backup = safe_path(_tx_backup_dir(record), record["backup"])

    # Phase 1: Validate entire journal scope, uniqueness, backup bytes, and disk state
    # BEFORE ANY RESTORATION. Read backup bytes once and keep them in memory for Phase 2.
    seen_paths = set()
    plugin_names_in_tx = set()
    state_count = 0
    validated = []
    for index, item in enumerate(record["files"]):
        item_path = item.get("path")
        if not isinstance(item_path, str) or item_path in seen_paths:
            raise RuntimeError(f"Recovery halted: duplicate or invalid path in journal: {item_path}")
        seen_paths.add(item_path)
        dst = _tx_destination(item_path, backup_kind=backup_kind)
        if item_path == "@state":
            state_count += 1
        elif backup_kind == "plugins":
            plugin_names_in_tx.add(item_path[len("@plugin/"):].split("/", 1)[0])
        raw_absent = item.get("absent", False)
        raw_delete = item.get("delete", False)
        if type(raw_absent) is not bool or type(raw_delete) is not bool:
            raise RuntimeError(f"Recovery halted: non-boolean absent/delete flag for {item_path}")
        was_absent = raw_absent
        is_delete = raw_delete
        before_hash = item.get("hash")
        after_hash = item.get("after_hash")
        mode = item.get("mode")

        if is_delete:
            if was_absent or after_hash is not None:
                raise RuntimeError(f"Recovery halted: invalid delete record for {item_path}")
        elif not isinstance(after_hash, str) or not re.fullmatch(r"[0-9a-f]{64}", after_hash):
            raise RuntimeError(f"Recovery halted: missing/invalid after_hash for {item_path}")

        backup_data = None
        if not was_absent:
            if type(mode) is not int or not (0 <= mode <= 0o777):
                raise RuntimeError(f"Recovery halted: invalid mode for {item_path}")
            backup_file = safe_path(backup, str(index))
            if not backup_file.is_file():
                raise RuntimeError("Recovery halted: missing backup file; manual intervention required")
            backup_data = backup_file.read_bytes()
            if hashlib.sha256(backup_data).hexdigest() != before_hash:
                raise RuntimeError("Recovery halted: backup integrity failure; manual intervention required")

        # Check current disk state of dst
        expected_current = None
        if not dst.exists():
            if is_delete:
                expected_current = None
            elif not was_absent and before_hash != after_hash:
                raise RuntimeError(
                    f"Recovery halted: file {item_path} unexpectedly missing; manual intervention required"
                )
        else:
            current_hash = sha256_file(dst)
            matches_before = (not was_absent and current_hash == before_hash)
            matches_after = (not is_delete and after_hash is not None and current_hash == after_hash)
            if not (matches_before or matches_after):
                raise RuntimeError(
                    f"Recovery halted: external changes detected in {item_path} "
                    f"(hash {current_hash} matches neither before nor after transaction); "
                    f"manual intervention required without partial rollback"
                )
            expected_current = current_hash
        validated.append((item_path, was_absent, is_delete, backup_data, mode, expected_current))

    if state_count != 1:
        raise RuntimeError(f"Recovery halted: journal must contain exactly one @state entry (found {state_count})")
    if backup_kind == "plugins" and len(plugin_names_in_tx) > 1:
        raise RuntimeError("Recovery halted: plugin journal must target at most one plugin")

    # Phase 2: All validation succeeded. Re-check target state immediately before each op.
    for item_path, was_absent, is_delete, backup_data, mode, expected_current in validated:
        dst = _tx_destination(item_path, backup_kind=backup_kind)
        actual_current = sha256_file(dst) if dst.exists() else None
        if actual_current != expected_current:
            raise RuntimeError(
                f"Recovery halted: target {item_path} changed during recovery before write"
            )
        if was_absent:
            if dst.exists():
                dst.unlink()
                fsync_dir(dst.parent)
        else:
            atomic(dst, backup_data, mode)
    journal.unlink()
    fsync_dir(STATE_DIR)


def fsync_dir(directory):
    fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def transaction(contents, state, expected_pre_hashes=None, *,
                plugin_contents=None, plugin_deletes=None, backup_root=None, backup_id=None):
    bdir = backup_root or BACKUP_DIR
    backup_kind = "plugins" if bdir == PLUGIN_BACKUP_DIR else "skills"
    if backup_id is not None and not re.fullmatch(r"[0-9a-f]{32}", backup_id):
        raise RuntimeError("Invalid backup_id")
    safe_path(bdir, "probe")
    backup = bdir / (backup_id or uuid.uuid4().hex)
    backup.mkdir(parents=True)
    files = []

    plugin_items = list((plugin_contents or {}).items())
    delete_items = list(plugin_deletes or [])

    # TOCTOU protection: verify destination fingerprint immediately before writes against plan baseline
    if expected_pre_hashes:
        for rel, expected_hash in expected_pre_hashes.items():
            if isinstance(rel, str) and rel.startswith("@plugin/"):
                dst = _plugin_file_path(rel)
            else:
                dst = ROOT / rel
            actual_hash = sha256_file(dst) if dst.exists() else None
            if actual_hash != expected_hash:
                raise RuntimeError(f"Destination {rel} modified right before write: fingerprint mismatch against baseline")

    targets = [(str(rel), ROOT / rel, data, False) for rel, data in contents.items()]
    targets += [(spec, _plugin_file_path(spec), data, False) for spec, data in plugin_items]
    targets += [(spec, _plugin_file_path(spec), None, True) for spec in delete_items]
    state_bytes = json.dumps(state, ensure_ascii=False, indent=2).encode()
    targets.append(("@state", STATE_FILE, state_bytes, False))

    for index, (rel_path, dst, new_data, is_delete) in enumerate(targets):
        safe_path(dst.parent, dst.name)
        item = {
            "path": rel_path,
            "absent": not dst.exists(),
            "after_hash": None if is_delete else hashlib.sha256(new_data).hexdigest(),
        }
        if is_delete:
            item["delete"] = True
        if dst.exists():
            data = dst.read_bytes()
            item.update(hash=hashlib.sha256(data).hexdigest(), mode=dst.stat().st_mode & 0o777)
            atomic(backup / str(index), data)
        files.append(item)
    record = {"backup": backup.name, "backup_kind": backup_kind, "files": files}
    atomic(backup / "manifest.json", json.dumps(record).encode())
    atomic(STATE_DIR / "transaction.json", json.dumps(record).encode())
    try:
        for rel, data in contents.items():
            dst = safe_path(ROOT, str(rel))
            # Verify destination fingerprint immediately before EACH write
            if expected_pre_hashes and rel in expected_pre_hashes:
                curr_hash = sha256_file(dst) if dst.exists() else None
                if curr_hash != expected_pre_hashes[rel]:
                    raise RuntimeError(f"Destination {rel} modified during transaction before write: fingerprint mismatch")
            atomic(dst, data, dst.stat().st_mode & 0o777 if dst.exists() else 0o644)
        for spec, data in plugin_items:
            dst = _plugin_file_path(spec)
            if expected_pre_hashes and spec in expected_pre_hashes:
                curr_hash = sha256_file(dst) if dst.exists() else None
                if curr_hash != expected_pre_hashes[spec]:
                    raise RuntimeError(f"Destination {spec} modified during transaction before write: fingerprint mismatch")
            atomic(dst, data, dst.stat().st_mode & 0o777 if dst.exists() else 0o644)
        for spec in delete_items:
            dst = _plugin_file_path(spec)
            if expected_pre_hashes and spec in expected_pre_hashes:
                curr_hash = sha256_file(dst) if dst.exists() else None
                if curr_hash != expected_pre_hashes[spec]:
                    raise RuntimeError(f"Destination {spec} modified during transaction before delete: fingerprint mismatch")
            if dst.exists():
                dst.unlink()
                fsync_dir(dst.parent)
        save_state(state)
        (STATE_DIR / "transaction.json").unlink()
        fsync_dir(STATE_DIR)
    except BaseException as exc:
        try:
            recover()
        except BaseException as rec_err:
            raise RuntimeError(f"{exc}; Additionally, recovery failed: {rec_err}") from exc
        raise
    return str(backup)


def installed_hashes(entry_state):
    return (entry_state or {}).get("files") or {}


def local_changes(entry_state, *, inspect_only=False):
    """Файлы, которые владелец изменил или удалил после установки."""
    changed = []
    for rel, digest in installed_hashes(entry_state).items():
        path = ROOT / (destination_file(rel) if inspect_only else allowed(rel))
        if not path.exists():
            changed.append({"file": rel, "change": "deleted"})
        elif sha256_file(path) != digest:
            changed.append({"file": rel, "change": "modified"})
    return changed


PLUGIN_NAMES = frozenset({"billing-balance", "quiet-session-reset", "smart-image-gen", "telegram-multimodal"})
PLUGIN_LIMIT = 65536
HERMES_HOME = Path(os.environ.get("HERMES_HOME", str(Path.home() / ".hermes")))


def plugin_news(tree, state):
    snapshot = SOURCE_BYTES.get(str(tree))
    if snapshot is not None:
        raw = snapshot.get("@plugins/catalog.json")
    elif SOURCE_DIR:
        path = safe_path(Path(SOURCE_DIR), "hermes-plugins/catalog.json")
        raw = path.read_bytes() if path.is_file() and path.stat().st_size <= PLUGIN_LIMIT else None
        if path.is_file() and raw is None:
            raise RuntimeError("Plugin catalog too large")
    else:
        raise RuntimeError("No verified source snapshot")
    if raw is None:
        return [], False
    if len(raw) > PLUGIN_LIMIT:
        raise RuntimeError("Plugin catalog too large")
    data = json.loads(raw.decode("utf-8"))
    if not isinstance(data, dict) or type(data.get("schema_version")) is not int or data["schema_version"] != 1 or not isinstance(data.get("plugins"), list) or len(data["plugins"]) > 4:
        raise RuntimeError("Invalid plugin catalog schema")
    def version_key(value):
        if not re.fullmatch(r"(?:0|[1-9][0-9]{0,8})(?:\.(?:0|[1-9][0-9]{0,8})){2}", value):
            raise RuntimeError("Invalid plugin version")
        return tuple(map(int, value.split(".")))
    result, seen = [], set()
    known = state.get("known_plugins") or {}
    home = HERMES_HOME
    for entry in data["plugins"]:
        if not isinstance(entry, dict) or set(entry) != {"name", "version", "changes"}:
            raise RuntimeError("Invalid plugin entry")
        name, version, changes = entry["name"], entry["version"], entry["changes"]
        if not isinstance(name, str) or name not in PLUGIN_NAMES or name in seen or not isinstance(version, str) or len(version) > 64 or not isinstance(changes, str) or len(changes) > 2000:
            raise RuntimeError("Invalid plugin data")
        seen.add(name)
        available_version = version_key(version)
        manifest = safe_path(home, f"plugins/{name}/plugin.yaml")
        installed_version = None
        status = "not_installed"
        if manifest.exists():
            if not manifest.is_file() or manifest.stat().st_size > PLUGIN_LIMIT:
                raise RuntimeError("Invalid plugin manifest")
            local = yaml.safe_load(manifest.read_bytes())
            if not isinstance(local, dict) or local.get("name") != name or not isinstance(local.get("version"), str) or len(local["version"]) > 64:
                raise RuntimeError("Invalid plugin manifest")
            installed_version = local["version"]
            installed = version_key(installed_version)
            status = "update_available" if installed < available_version else "installed" if installed == available_version else "installed_newer"
        fingerprint = hashlib.sha256(json.dumps(entry, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
        result.append({**entry, "status": status, "installed_version": installed_version,
                       "is_new": known.get(name) != fingerprint, "_fingerprint": fingerprint})
    return result, True


# ── Команды ─────────────────────────────────────────────────────────

def cmd_check(args):
    state = load_state()
    commit = pinned(args)
    tree = source_tree(commit)
    _, items = load_catalog(tree)
    last = state.get("last_checked")
    known = state.get("known") or {}
    installed = state.get("installed") or {}

    new, updated, available, modified = [], [], [], []
    for name, e in items.items():
        info = {"name": name, "title": e.get("title"), "summary": e.get("summary"),
                "kind": e.get("kind", "skill"), "version": str(e.get("version")),
                "created": str(e.get("created")), "updated": str(e.get("updated")),
                "changes": e.get("changes")}
        inst = installed.get(name)
        if name not in known and (not last or str(e.get("created")) > last[:10]):
            new.append(info)
        if inst and str(inst.get("version")) != str(e.get("version")):
            updated.append({**info, "installed_version": inst.get("version")})
        elif not inst:
            available.append(info)
        if inst:
            changes = local_changes(inst, inspect_only=not args.mark)
            if changes:
                modified.append({"name": name, "files": changes})

    # News: releases.json support (schema_version 1 with strict validation)
    releases = []
    known_releases = state.get("known_releases") or {}
    snapshot = SOURCE_BYTES.get(str(tree))
    has_releases = False
    if snapshot is not None:
        has_releases = "releases.json" in snapshot
    elif SOURCE_DIR:
        has_releases = (Path(SOURCE_DIR) / CATALOG_DIR / "releases.json").is_file()

    if has_releases:
        rel_bytes = source_bytes(tree, "releases.json")
        try:
            rel_raw = json.loads(rel_bytes.decode("utf-8"))
        except Exception as e:
            raise RuntimeError(f"releases.json: invalid JSON syntax ({e})")
        if not isinstance(rel_raw, dict):
            raise RuntimeError("releases.json: top-level element must be an object (fail-closed)")
        if rel_raw.get("schema_version") != 1:
            raise RuntimeError(
                f"releases.json: unknown or unsupported schema_version {rel_raw.get('schema_version')}; "
                "only schema_version 1 supported (fail-closed)"
            )
        raw_releases = rel_raw.get("releases")
        if not isinstance(raw_releases, list):
            raise RuntimeError("releases.json: 'releases' field must be a list (fail-closed)")
        for r in raw_releases:
            if not isinstance(r, dict) or not r.get("id"):
                raise RuntimeError("releases.json: each release must be an object with an 'id' (fail-closed)")
            r_id = str(r["id"])
            r_date = str(r.get("date", ""))
            skills_data = []
            for s in (r.get("skills") or []):
                if not isinstance(s, dict) or not s.get("name") or not s.get("version"):
                    raise RuntimeError("releases.json: invalid skill in release (fail-closed)")
                skills_data.append({
                    "name": str(s["name"]),
                    "version": str(s["version"]),
                    "changes": str(s.get("changes", ""))
                })
            changes_data = [str(c) for c in (r.get("changes") or [])]
            rel_entry = {
                "id": r_id,
                "date": r_date,
                "skills": skills_data,
                "changes": changes_data,
            }
            # Fingerprint of release content
            fingerprint = hashlib.sha256(json.dumps(rel_entry, sort_keys=True).encode("utf-8")).hexdigest()
            is_new = (r_id not in known_releases) or (known_releases.get(r_id) != fingerprint)
            rel_entry["is_new"] = is_new
            rel_entry["_fingerprint"] = fingerprint
            releases.append(rel_entry)

    plugins, has_plugins = plugin_news(tree, state)
    plugin_token = hashlib.sha256(json.dumps({"commit": commit, "plugins": plugins}, ensure_ascii=False, sort_keys=True).encode()).hexdigest() if has_plugins else None
    if args.mark and has_plugins and args.shown_plugins != plugin_token:
        raise RuntimeError("Plugin news must be shown from this exact check before marking")
    result = {"repo": REPO, "commit": commit, "cache_writes_possible": not bool(SOURCE_DIR), "last_checked": last,
              "new_since_last_check": new, "updates": updated,
              "not_installed": available, "modified_by_owner": modified,
              "plugins": [{k: v for k, v in p.items() if k != "_fingerprint"} for p in plugins],
              "plugin_catalog_present": has_plugins, "plugin_news_token": plugin_token,
              "releases": [{k: v for k, v in r.items() if k != "_fingerprint"} for r in releases]}
    if args.mark:
        state["last_checked"] = now_iso()
        state["last_seen_commit"] = commit
        state["known"] = {n: str(e.get("version")) for n, e in items.items()}
        state["known_releases"] = {r["id"]: r["_fingerprint"] for r in releases if "_fingerprint" in r}
        if has_plugins:
            state["known_plugins"] = {p["name"]: p["_fingerprint"] for p in plugins}
        save_state(state)
        result["marked"] = state["last_checked"]
    out(result)


def _find(items, name):
    if name not in items:
        out({"error": f"Навыка {name} нет в каталоге", "available": sorted(items)}, 2)
    return items[name]


def cmd_diff(args):
    commit = pinned(args)
    tree = source_tree(commit)
    _, items = load_catalog(tree)
    entry = _find(items, args.name)
    chunks, summary = [], []
    for src, rel in entry_files(tree, entry):
        dst = ROOT / rel
        new = src.read_text(encoding="utf-8", errors="replace").splitlines(keepends=True)
        old = dst.read_text(encoding="utf-8", errors="replace").splitlines(keepends=True) if dst.exists() else []
        if old != new:
            summary.append({"file": str(rel), "change": "modified" if dst.exists() else "added"})
            chunks.append("".join(difflib.unified_diff(old, new, f"установлено/{rel}", f"каталог/{rel}")))
    out({"name": args.name, "commit": commit, "version": str(entry.get("version")),
         "files": summary, "diff": "\n".join(chunks)[:60000]})


def cmd_fetch(args):
    commit = pinned(args)
    tree = source_tree(commit)
    _, items = load_catalog(tree)
    entry = _find(items, args.name)
    stage = safe_path(CACHE_DIR, "staging/" + args.name)
    if stage.exists():
        raise RuntimeError("Staging exists; refusing replacement")
    contents = entry_snapshot(tree, entry)
    for rel, data in contents.items():
        (stage / rel).parent.mkdir(parents=True, exist_ok=True)
        atomic(stage / rel, data, 0o644)
    meta = {"name": args.name, "commit": commit, "version": str(entry.get("version")),
            "files": {str(rel): hashlib.sha256(data).hexdigest() for rel, data in contents.items()}}
    (stage / ".bot-help.json").write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
    out({**meta, "staging": str(stage),
         "hint": "Immutable staging; install with --commit and --from-staging; conflicts refused"})


def _backup(rels, name):
    existing = [ROOT / r for r in rels if (ROOT / r).exists()]
    if not existing:
        return None
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    path = BACKUP_DIR / f"{name}-{datetime.now(MSK).strftime('%Y%m%dT%H%M%S')}.tgz"
    with tarfile.open(path, "w:gz") as tar:
        for f in existing:
            tar.add(f, arcname=str(f.relative_to(ROOT)))
    return str(path)


def cmd_install(args):
    state = load_state()
    if args.force:
        raise RuntimeError("--force deprecated and refused: local changes cannot be overwritten")
    commit = pinned(args)
    tree = source_tree(commit)
    _, items = load_catalog(tree)
    entry = _find(items, args.name)
    contents = entry_snapshot(tree, entry)
    dependencies(tree, entry)
    version = str(entry.get("version"))
    if args.from_staging:
        stage = safe_path(CACHE_DIR, "staging/" + args.name)
        safe_path(stage, ".bot-help.json")
        meta = json.loads((stage / ".bot-help.json").read_text(encoding="utf-8"))
        expected = {str(rel): hashlib.sha256(data).hexdigest() for rel, data in contents.items()}
        actual = {}
        for f in stage.rglob("*"):
            safe_path(stage, str(f.relative_to(stage)))
            if f.is_file() and f != stage / ".bot-help.json":
                actual[f.relative_to(stage)] = f.read_bytes()
        if meta != {"name": args.name, "commit": commit, "version": version, "files": expected} or actual != contents:
            raise RuntimeError("Staging manifest/content/inventory mismatch against pinned source")
        contents = actual

    inst = (state.get("installed") or {}).get(args.name)
    changes = local_changes(inst) if inst else []
    old = installed_hashes(inst)
    current = {str(rel) for rel in contents}
    if set(old) - current:
        changes.append({"change": "source_deleted", "files": sorted(set(old) - current)})
    for rel, data in contents.items():
        dst = safe_path(ROOT, str(rel))
        if str(rel) not in old and dst.exists() and sha256_file(dst) != hashlib.sha256(data).hexdigest():
            changes.append({"file": str(rel), "change": "untracked_conflict"})
    target = safe_path(ROOT, entry["target"])
    if target.is_dir():
        for f in target.rglob("*"):
            safe_path(ROOT, str(f.relative_to(ROOT)))
            if f.is_file() and str(f.relative_to(ROOT)) not in old and str(f.relative_to(ROOT)) not in current:
                changes.append({"file": str(f.relative_to(ROOT)), "change": "untracked"})
    baseline_pre = {rel: (sha256_file(safe_path(ROOT, str(rel))) if (ROOT / rel).exists() else None) for rel in contents}
    plan = [{"file": str(rel), "action": "overwrite" if (ROOT / rel).exists() else "add"} for rel in contents]
    result = {"name": args.name, "version": version, "commit": commit, "plan": plan,
              "modified_by_owner": changes}
    if changes:
        has_source_deleted = any(c.get("change") == "source_deleted" for c in changes)
        if has_source_deleted:
            deleted_files = [f for c in changes if c.get("change") == "source_deleted" for f in c.get("files", [])]
            result["blocked"] = (
                "Upstream removed previously installed files. Automated deletion is prohibited as a safe boundary; "
                "reconcile obsolete files manually in maintenance window."
            )
            result["reconciliation_recommendation"] = (
                f"Obsolete files {deleted_files} were deleted upstream. Reconcile or archive them manually "
                "in an administrative maintenance window before re-running installation."
            )
        else:
            result["blocked"] = "Local/source conflicts: installation refused; no force override"
        out(result, 3)
    if not args.yes:
        result["dry_run"] = True
        out(result)

    hashes = {str(rel): hashlib.sha256(data).hexdigest() for rel, data in contents.items()}
    state.setdefault("installed", {})[args.name] = {
        "version": version, "commit": commit, "installed_at": now_iso(), "files": hashes}
    state.setdefault("known", {})[args.name] = version
    backup = transaction(contents, state, expected_pre_hashes=baseline_pre)
    result.update({"installed": True, "backup": backup})
    out(result)


def _version_key(value):
    if not isinstance(value, str) or not re.fullmatch(r"(?:0|[1-9][0-9]{0,8})(?:\.(?:0|[1-9][0-9]{0,8})){2}", value):
        raise RuntimeError("Invalid plugin version")
    return tuple(map(int, value.split(".")))


def _load_plugin_catalog_entry(tree, name):
    if name not in PLUGIN_NAMES:
        raise RuntimeError(f"Plugin not allowlisted: {name}")
    snapshot = SOURCE_BYTES.get(str(tree))
    if snapshot is None:
        raise RuntimeError("Plugin operation requires verified immutable source snapshot")
    raw = snapshot.get("@plugins/catalog.json")
    if raw is None:
        raise RuntimeError("Plugin catalog missing in pinned snapshot")
    if len(raw) > PLUGIN_LIMIT:
        raise RuntimeError("Plugin catalog too large")
    data = json.loads(raw.decode("utf-8"))
    if (
        not isinstance(data, dict)
        or type(data.get("schema_version")) is not int
        or data["schema_version"] != 1
        or not isinstance(data.get("plugins"), list)
        or len(data["plugins"]) > 4
    ):
        raise RuntimeError("Invalid plugin catalog schema")
    seen = set()
    matched = None
    for entry in data["plugins"]:
        if not isinstance(entry, dict) or set(entry) != {"name", "version", "changes"}:
            raise RuntimeError("Invalid plugin entry")
        ename, eversion, echanges = entry["name"], entry["version"], entry["changes"]
        if (
            not isinstance(ename, str)
            or ename not in PLUGIN_NAMES
            or ename in seen
            or not isinstance(eversion, str)
            or len(eversion) > 64
            or not isinstance(echanges, str)
            or len(echanges) > 2000
        ):
            raise RuntimeError("Invalid plugin data")
        _version_key(eversion)
        seen.add(ename)
        if ename == name:
            matched = entry
    if matched is None:
        raise RuntimeError(f"Plugin {name} not found in catalog")
    return matched


def plugin_snapshot(tree, name):
    """Return validated ({rel: bytes}, version) for an allowlisted plugin from immutable snapshot."""
    catalog_entry = _load_plugin_catalog_entry(tree, name)
    snapshot = SOURCE_BYTES.get(str(tree))
    prefix = f"@plugins/{name}/"
    contents = {}
    for key, data in sorted(snapshot.items()):
        if key.startswith(prefix):
            rel = key[len(prefix):]
            p = Path(rel)
            if p.is_absolute() or not p.parts or any(x in ("..", ".", "") for x in rel.split("/")):
                raise RuntimeError(f"Unsafe plugin source path: {rel}")
            if "__pycache__" in p.parts or p.suffix == ".pyc":
                continue
            contents[rel] = data
    if not contents or "plugin.yaml" not in contents or "__init__.py" not in contents:
        raise RuntimeError(f"Plugin source missing or incomplete for {name} (requires plugin.yaml and __init__.py)")
    manifest = yaml.safe_load(contents["plugin.yaml"].decode("utf-8"))
    if not isinstance(manifest, dict) or manifest.get("name") != name or not isinstance(manifest.get("version"), str):
        raise RuntimeError(f"Invalid plugin.yaml for {name}")
    version = manifest["version"]
    _version_key(version)
    if version != catalog_entry["version"]:
        raise RuntimeError(f"Plugin version mismatch: plugin.yaml={version} catalog={catalog_entry['version']}")
    for rel, data in contents.items():
        if rel.endswith(".py"):
            try:
                ast.parse(data.decode("utf-8"), filename=rel)
            except (UnicodeDecodeError, SyntaxError) as exc:
                raise RuntimeError(f"Syntax check failed for {name}/{rel}: {exc}")
    return contents, version


def _plugin_local_changes(entry_state, name):
    changed = []
    for rel, digest in installed_hashes(entry_state).items():
        path = _plugin_file_path(f"@plugin/{name}/{rel}")
        if not path.exists():
            changed.append({"file": rel, "change": "deleted"})
        elif sha256_file(path) != digest:
            changed.append({"file": rel, "change": "modified"})
    return changed


def _plugin_installed_version(name):
    manifest = safe_path(HERMES_HOME, f"plugins/{name}/plugin.yaml")
    if not manifest.exists():
        return None
    if not manifest.is_file() or manifest.stat().st_size > PLUGIN_LIMIT:
        raise RuntimeError("Invalid plugin manifest")
    local = yaml.safe_load(manifest.read_bytes())
    if not isinstance(local, dict) or local.get("name") != name or not isinstance(local.get("version"), str):
        raise RuntimeError("Invalid plugin manifest")
    return local["version"]


def cmd_plugin_diff(args):
    commit = pinned(args)
    tree = source_tree(commit)
    contents, version = plugin_snapshot(tree, args.name)
    from_version = _plugin_installed_version(args.name)
    chunks, summary = [], []
    pdir = safe_path(HERMES_HOME, f"plugins/{args.name}")
    for rel, data in sorted(contents.items()):
        dst = _plugin_file_path(f"@plugin/{args.name}/{rel}")
        new = data.decode("utf-8", errors="replace").splitlines(keepends=True)
        old = dst.read_text(encoding="utf-8", errors="replace").splitlines(keepends=True) if dst.exists() else []
        if old != new:
            summary.append({"file": rel, "change": "modified" if dst.exists() else "added"})
            chunks.append("".join(difflib.unified_diff(old, new, f"установлено/plugins/{args.name}/{rel}", f"каталог/hermes-plugins/{args.name}/{rel}")))
    if pdir.is_dir():
        for f in sorted(pdir.rglob("*")):
            rel_f = f.relative_to(pdir)
            safe_path(pdir, str(rel_f))
            if f.is_file() and "__pycache__" not in rel_f.parts and f.suffix != ".pyc":
                rel_s = rel_f.as_posix()
                if rel_s not in contents:
                    summary.append({"file": rel_s, "change": "extra_local"})
    out({"name": args.name, "commit": commit, "from_version": from_version, "to_version": version,
         "files": summary, "diff": "\n".join(chunks)[:60000]})


def cmd_plugin_install(args):
    state = load_state()
    if args.force:
        raise RuntimeError("--force deprecated and refused: local changes cannot be overwritten")
    commit = pinned(args)
    tree = source_tree(commit)
    contents, version = plugin_snapshot(tree, args.name)
    from_version = _plugin_installed_version(args.name)
    inst = (state.get("installed_plugins") or {}).get(args.name)
    old = installed_hashes(inst)
    current = set(contents)

    # Read destination hashes ONCE to avoid TOCTOU drift between conflict check and transaction baseline
    tx_contents = {f"@plugin/{args.name}/{rel}": data for rel, data in sorted(contents.items())}
    baseline_pre = {}
    plan = []
    for rel, data in sorted(contents.items()):
        spec = f"@plugin/{args.name}/{rel}"
        dst = _plugin_file_path(spec)
        baseline_pre[spec] = sha256_file(dst) if dst.exists() else None
        plan.append({"file": rel, "action": "overwrite" if baseline_pre[spec] is not None else "add"})

    changes = []
    if inst:
        for rel, digest in sorted(old.items()):
            spec = f"@plugin/{args.name}/{rel}"
            if spec in baseline_pre:
                cur = baseline_pre[spec]
            else:
                path = _plugin_file_path(spec)
                cur = sha256_file(path) if path.exists() else None
            if cur is None:
                changes.append({"file": rel, "change": "deleted"})
            elif cur != digest:
                changes.append({"file": rel, "change": "modified"})
        if set(old) - current:
            changes.append({"change": "source_deleted", "files": sorted(set(old) - current)})

    for rel, data in sorted(contents.items()):
        spec = f"@plugin/{args.name}/{rel}"
        cur = baseline_pre[spec]
        if rel not in old and cur is not None and cur != hashlib.sha256(data).hexdigest():
            if inst or not getattr(args, "allow_untracked_existing", False):
                changes.append({"file": rel, "change": "untracked_conflict"})

    pdir = safe_path(HERMES_HOME, f"plugins/{args.name}")
    untracked_existing = (not inst) and pdir.is_dir()
    extra_local = []
    if pdir.is_dir():
        for f in sorted(pdir.rglob("*")):
            rel_f = f.relative_to(pdir)
            safe_path(pdir, str(rel_f))
            if f.is_file() and "__pycache__" not in rel_f.parts and f.suffix != ".pyc":
                rel_s = rel_f.as_posix()
                if rel_s not in old and rel_s not in current:
                    extra_local.append(rel_s)

    result = {
        "name": args.name,
        "from_version": from_version,
        "to_version": version,
        "commit": commit,
        "plan": plan,
        "untracked_existing": untracked_existing,
        "extra_local_files": extra_local,
        "modified_by_owner": changes,
        "restart_required": True,
    }
    if changes:
        has_source_deleted = any(c.get("change") == "source_deleted" for c in changes)
        has_untracked = any(c.get("change") == "untracked_conflict" for c in changes)
        if has_source_deleted:
            deleted_files = [f for c in changes if c.get("change") == "source_deleted" for f in c.get("files", [])]
            result["blocked"] = (
                "Upstream removed previously installed plugin files. Automated deletion is prohibited as a safe boundary; "
                "reconcile obsolete files manually in maintenance window."
            )
            result["reconciliation_recommendation"] = (
                f"Obsolete files {deleted_files} were deleted upstream. Reconcile or archive them manually "
                "in an administrative maintenance window before re-running installation."
            )
        elif has_untracked and untracked_existing:
            result["blocked"] = (
                "Existing untracked plugin files differ from pinned source. "
                "Review plugin-diff and pass --allow-untracked-existing to explicitly replace them with a full backup "
                "(this is not an exact-match adopt)."
            )
        else:
            result["blocked"] = "Local/source conflicts: plugin installation refused; no force override"
        out(result, 3)
    if not args.yes:
        result["dry_run"] = True
        out(result)

    hashes = {rel: hashlib.sha256(data).hexdigest() for rel, data in sorted(contents.items())}
    backup_id = uuid.uuid4().hex
    backup_state = json.loads(json.dumps(state))
    backup_state.setdefault("installed_plugins", {})[args.name] = {
        "version": version,
        "commit": commit,
        "installed_at": now_iso(),
        "previous_version": from_version,
        "backup": backup_id,
        "files": hashes,
    }
    backup_path = transaction({}, backup_state, expected_pre_hashes=baseline_pre,
                              plugin_contents=tx_contents, backup_root=PLUGIN_BACKUP_DIR,
                              backup_id=backup_id)
    result.update({
        "installed": True,
        "backup": backup_path,
        "backup_id": backup_id,
        "note": "Файлы плагина обновлены. Автоперезапуск отключён: для активации нужен перезапуск Hermes администратором.",
    })
    out(result)


def cmd_plugin_rollback(args):
    if args.name not in PLUGIN_NAMES:
        raise RuntimeError(f"Plugin not allowlisted: {args.name}")
    state = load_state()
    inst = (state.get("installed_plugins") or {}).get(args.name)
    latest_backup = (inst or {}).get("backup")
    backup_id = args.backup or latest_backup
    if not backup_id or not re.fullmatch(r"[0-9a-f]{32}", backup_id):
        raise RuntimeError("No valid plugin backup ID found for rollback")
    if latest_backup and backup_id != latest_backup:
        raise RuntimeError("Rollback only permitted for the latest backup of this plugin")
    if not latest_backup:
        raise RuntimeError("No tracked plugin installation found for rollback")
    backup = safe_path(PLUGIN_BACKUP_DIR, backup_id)
    manifest_path = safe_path(backup, "manifest.json")
    if not manifest_path.is_file():
        raise RuntimeError(f"Backup manifest missing for {backup_id}")
    record = json.loads(manifest_path.read_text(encoding="utf-8"))
    if record.get("backup_kind") != "plugins":
        raise RuntimeError("Selected backup is not a plugin backup")

    prefix = f"@plugin/{args.name}/"
    record_files = record.get("files") or []
    seen = set()
    state_items = []
    items = []
    for i, item in enumerate(record_files):
        path_val = item.get("path")
        if not isinstance(path_val, str) or path_val in seen:
            raise RuntimeError(f"Invalid or duplicate path in backup manifest: {path_val}")
        seen.add(path_val)
        if path_val == "@state":
            state_items.append((i, item))
        elif path_val.startswith(prefix):
            items.append((i, item))
        else:
            raise RuntimeError(f"Unexpected path in plugin backup manifest: {path_val}")
    if not items:
        raise RuntimeError(f"Backup {backup_id} does not contain files for plugin {args.name}")
    if len(state_items) != 1:
        raise RuntimeError(f"Backup manifest must contain exactly one @state entry (found {len(state_items)})")

    # Load previous @state from backup to accurately restore installed_plugins[name]
    prev_state_entry = None
    si, sitem = state_items[0]
    if not sitem.get("absent"):
        sbfile = safe_path(backup, str(si))
        if not sbfile.is_file():
            raise RuntimeError("Backup state snapshot missing")
        sbytes = sbfile.read_bytes()
        if hashlib.sha256(sbytes).hexdigest() != sitem.get("hash"):
            raise RuntimeError("Backup state snapshot integrity failure")
        prev_state = json.loads(sbytes.decode("utf-8"))
        prev_state_entry = (prev_state.get("installed_plugins") or {}).get(args.name)

    plan = []
    restore_contents = {}
    delete_specs = []
    baseline_pre = {}
    conflicts = []
    for index, item in items:
        spec = item["path"]
        dst = _plugin_file_path(spec)
        current_hash = sha256_file(dst) if dst.exists() else None
        raw_absent = item.get("absent", False)
        raw_delete = item.get("delete", False)
        if type(raw_absent) is not bool or type(raw_delete) is not bool:
            raise RuntimeError(f"Invalid boolean flags in backup manifest for {spec}")
        expected_after = item.get("after_hash")
        baseline_pre[spec] = current_hash
        rel = spec[len(prefix):]

        if raw_delete:
            if expected_after is not None:
                raise RuntimeError(f"Invalid delete entry in backup manifest for {rel}")
            if current_hash is not None:
                conflicts.append({"file": rel, "change": "recreated_since_backup"})
        else:
            if not isinstance(expected_after, str) or not re.fullmatch(r"[0-9a-f]{64}", expected_after):
                raise RuntimeError(f"Missing or invalid after_hash in backup manifest for {rel}")
            if current_hash != expected_after:
                conflicts.append({"file": rel, "change": "modified_since_backup"})

        if raw_absent:
            plan.append({"file": rel, "action": "delete_added"})
            if current_hash is not None:
                delete_specs.append(spec)
        else:
            bfile = safe_path(backup, str(index))
            if not bfile.is_file():
                raise RuntimeError(f"Backup file missing for {rel}")
            data = bfile.read_bytes()
            if hashlib.sha256(data).hexdigest() != item.get("hash"):
                raise RuntimeError(f"Backup integrity failure for {rel}")
            restore_contents[spec] = data
            plan.append({"file": rel, "action": "restore"})

    result = {
        "name": args.name,
        "backup_id": backup_id,
        "plan": plan,
        "modified_by_owner": conflicts,
        "restart_required": True,
    }
    if conflicts:
        result["blocked"] = "Rollback refused: plugin files were modified since the selected backup"
        out(result, 3)
    if not args.yes:
        result["dry_run"] = True
        out(result)

    new_state = json.loads(json.dumps(state))
    if prev_state_entry is not None:
        new_state.setdefault("installed_plugins", {})[args.name] = prev_state_entry
    else:
        (new_state.get("installed_plugins") or {}).pop(args.name, None)

    rb_backup = transaction({}, new_state, expected_pre_hashes=baseline_pre,
                            plugin_contents=restore_contents, plugin_deletes=delete_specs,
                            backup_root=PLUGIN_BACKUP_DIR)
    result.update({
        "rolled_back": True,
        "safety_backup": rb_backup,
        "note": "Файлы плагина восстановлены из резервной копии. Автоперезапуск отключён: для активации нужен перезапуск Hermes администратором.",
    })
    out(result)


def cmd_adopt(args):
    state = load_state()
    commit = pinned(args)
    tree = source_tree(commit)
    _, items = load_catalog(tree)
    names = args.names or sorted(items)
    adopted, skipped = [], []
    for name in names:
        entry = _find(items, name)
        contents = entry_snapshot(tree, entry)
        rels = list(contents)
        dependencies(tree, entry)
        target = safe_path(ROOT, entry["target"])
        inventory = {str(f.relative_to(ROOT)) for f in target.rglob("*") if f.is_file()} if target.is_dir() else set()
        expected = {str(r) for r in rels if r.is_relative_to(Path(entry["target"]))}
        if inventory != expected or not all((ROOT / r).is_file() and (ROOT / r).read_bytes() == data for r, data in contents.items()):
            raise RuntimeError(f"Adopt refused: {name} differs from pinned source")
        state.setdefault("installed", {})[name] = {
            "version": str(entry.get("version")), "commit": commit, "installed_at": now_iso(),
            "files": {str(r): hashlib.sha256(data).hexdigest() for r, data in contents.items()}}
        state.setdefault("known", {})[name] = str(entry.get("version"))
        adopted.append(name)
    state["last_checked"] = state.get("last_checked") or now_iso()
    state["last_seen_commit"] = commit
    transaction({}, state)
    out({"adopted": adopted, "skipped": skipped, "commit": commit})


def cmd_status(args):
    state = load_state()
    out({"repo": state.get("repo", REPO), "last_checked": state.get("last_checked"),
         "installed": {n: {"version": v.get("version"), "installed_at": v.get("installed_at"),
                           "modified_by_owner": bool(local_changes(v))}
                       for n, v in (state.get("installed") or {}).items()}})


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("check"); c.add_argument("--mark", action="store_true"); c.add_argument("--shown-plugins"); c.set_defaults(fn=cmd_check)
    d = sub.add_parser("diff"); d.add_argument("name"); d.set_defaults(fn=cmd_diff)
    f = sub.add_parser("fetch"); f.add_argument("name"); f.set_defaults(fn=cmd_fetch)
    i = sub.add_parser("install"); i.add_argument("name")
    i.add_argument("--yes", action="store_true"); i.add_argument("--force", action="store_true")
    i.add_argument("--from-staging", action="store_true"); i.set_defaults(fn=cmd_install)
    pd = sub.add_parser("plugin-diff"); pd.add_argument("name"); pd.set_defaults(fn=cmd_plugin_diff)
    pi = sub.add_parser("plugin-install"); pi.add_argument("name")
    pi.add_argument("--yes", action="store_true"); pi.add_argument("--force", action="store_true")
    pi.add_argument("--allow-untracked-existing", action="store_true")
    pi.set_defaults(fn=cmd_plugin_install)
    pr = sub.add_parser("plugin-rollback"); pr.add_argument("name")
    pr.add_argument("--backup"); pr.add_argument("--yes", action="store_true")
    pr.set_defaults(fn=cmd_plugin_rollback)
    a = sub.add_parser("adopt"); a.add_argument("names", nargs="*"); a.set_defaults(fn=cmd_adopt)
    s = sub.add_parser("status"); s.set_defaults(fn=cmd_status)
    for parser in (c, d, f, i, pd, pi, a):
        parser.add_argument("--commit", help="Exact immutable 40hex commit; required for install/fetch/adopt/plugin-install")
    args = p.parse_args(argv)
    try:
        if getattr(args, "mark", False):
            if not args.commit:
                raise RuntimeError("Explicit --commit required for --mark; use the SHA returned by check")
            if SOURCE_DIR:
                raise RuntimeError("BOT_HELP_SOURCE_DIR is mutable/unverified; marking news is prohibited")
        if SOURCE_DIR and args.cmd in ("install", "adopt", "fetch", "plugin-install"):
            raise RuntimeError("BOT_HELP_SOURCE_DIR is mutable/unverified; install/adopt/fetch/plugin-install prohibited")
        if args.cmd in ("install", "fetch", "adopt", "plugin-install", "plugin-diff") and not args.commit:
            raise RuntimeError("Explicit --commit required; use the SHA returned by check/diff")
        if args.cmd != "status" and getattr(args, "name", None) and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", args.name):
            raise RuntimeError("Unsafe skill name")
        if getattr(args, "yes", False) or getattr(args, "mark", False) or args.cmd == "adopt":
            with locked(recover_pending=not getattr(args, "mark", False)):
                args.fn(args)
        else:
            if (STATE_DIR / "transaction.json").exists():
                raise RuntimeError("Pending crash recovery: run a mutating command under lock")
            args.fn(args)
    except (OSError, RuntimeError, ValueError, yaml.YAMLError, StopIteration, importlib.metadata.PackageNotFoundError) as e:
        out({"error": f"{type(e).__name__}: {e}"}, 1)


if __name__ == "__main__":
    main()
