#!/usr/bin/env python3
"""journal-ocr — scan a Termux photo inbox, OCR via OpenCode Console, write Obsidian notes.

  python3 main.py scan                 # what the cron job runs
  python3 main.py scan --dry-run       # list what would be processed
  python3 main.py scan --only 1.jpg    # one file, for testing
  python3 main.py check                # config / path sanity check
  python3 main.py retry                # requeue everything in _failed/

Configuration comes from KEY=VALUE lines in ~/.config/journal-ocr/env, then from the
environment itself:

  OPENCODE_API_KEY   key from https://opencode.ai/console        (required)
  OPENCODE_MODEL     model id                                   (default gemini-3.8-flash)
  OPENCODE_URL       inference endpoint override
  JOURNAL_INBOX      photo inbox   (default /storage/emulated/0/Pictures/Journal-Inbox)
  OBSIDIAN_VAULT     vault root                                  (required)
  JOURNAL_NOTES_DIR  vault subfolder for notes                  (default Inbox/Journal)
"""

from __future__ import annotations

import argparse
import base64
import fcntl
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

HOME = Path.home()
STATE_DIR = HOME / ".local" / "state" / "journal-ocr"
STATE_FILE = STATE_DIR / "state.json"
RUN_LOG = STATE_DIR / "runs.jsonl"
LOCK_FILE = STATE_DIR / "lock"

ENV_FILE = Path(os.environ.get("JOURNAL_OCR_ENV", HOME / ".config" / "journal-ocr" / "env"))

DEFAULT_URL = "https://opencode.ai/inference/openai/v1/chat/completions"
DEFAULT_MODEL = "gemini-3.8-flash"
TIMEOUT_S = 180
MAX_TOKENS = 8192
MAX_BYTES = 18 * 1024 * 1024  # bigger photos tend to be rejected by the gateway

PROMPT = (
    "Transcribe this handwritten page verbatim, in whatever language it is written "
    "(Ukrainian, English, or a mix).\n"
    "- Output plain text only: no markdown, no commentary, no invented headings.\n"
    "- Keep the original spelling, punctuation and line breaks.\n"
    "- Do not correct, complete, translate or paraphrase anything.\n"
    "- If a word or part of a word is illegible, put [?] there. Never guess.\n"
    "- Copy dates and numbers exactly as written, including leading zeros.\n"
    "- Pre-printed form labels (ЧИСЛО, МІСЯЦЬ, РІК, weekday abbreviations, a time "
    "scale, etc.) are not handwritten text: skip them, transcribe only what was "
    "written by hand.\n"
    "- If the layout is ambiguous, pick the literal reading and continue. Do not "
    "deliberate, explain, ask questions or comment on the image.\n"
    "- Reply with the transcription alone, starting on the first line."
)

SYSTEM = (
    "You are a strict OCR engine. Transcribe the handwritten text in the image "
    "exactly as written. Output only the transcription: never analyze the image, "
    "ask questions, explain your choices, or add commentary."
)

RETRY_PROMPT = (
    "Your previous reply was an analysis of the page, not a transcription. That is "
    "wrong. This is an OCR task: output only the transcribed text, starting "
    "immediately with the first line. No analysis, no questions, no layout "
    "comments.\n\n" + PROMPT
)

_REASONING = re.compile(
    r"(?i)\b(?:wait|hmm|let'?s|let me|the user|i should|i need to|we need to|"
    r"transkribus|transcription task|that would include|does the page|"
    r"is it on its own line|what if|obviously|let'?s look)\b"
)


def looks_like_reasoning(text: str) -> bool:
    """True when the model narrated its deliberation instead of transcribing."""
    hits = len(_REASONING.findall(text))
    if hits >= 2:
        return True
    if hits >= 1 and text.count("?") >= 3:
        return True
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    return sum(1 for ln in lines if ln.endswith("?")) >= 3

MIME = {
    ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
    ".webp": "image/webp", ".gif": "image/gif",
}
CAMERA_NAME = re.compile(r"^(\d{8})[_-](\d{6})")


def load_env_file(path: Path, override: bool = False) -> None:
    if not path.is_file():
        return
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        key = key.strip()
        if key.startswith("export "):
            key = key[7:].strip()
        if override:
            os.environ[key] = val.strip().strip("'\"")
        else:
            os.environ.setdefault(key, val.strip().strip("'\""))


load_env_file(ENV_FILE)

INBOX = Path(os.environ.get("JOURNAL_INBOX", "/storage/emulated/0/Pictures/Journal-Inbox"))
VAULT_RAW = os.environ.get("OBSIDIAN_VAULT", "").strip()
VAULT = Path(VAULT_RAW).expanduser() if VAULT_RAW else None
NOTES_DIR = os.environ.get("JOURNAL_NOTES_DIR", "Inbox/Journal")

MAX_PER_RUN = int(os.environ.get("MAX_PAGES_PER_RUN", "10"))
DAILY_CAP = int(os.environ.get("DAILY_PAGE_CAP", "100"))
RUN_BUDGET_S = float(os.environ.get("RUN_BUDGET_S", "480"))
MIN_AGE_S = 30


class Fatal(Exception):
    """Would repeat for every file: bad key, no credits, wrong model. Abort the run."""


class Transient(Exception):
    """Network/5xx/429: retry this file, then give up on it."""


def log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def model_name() -> str:
    return os.environ.get("OPENCODE_MODEL") or DEFAULT_MODEL


# ---------------------------------------------------------------- state

def load_state() -> dict:
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text("utf-8"))
        except (OSError, json.JSONDecodeError) as e:
            log(f"state unreadable, starting fresh: {e}")
    return {"notes": {}, "attempts": {}, "daily": {}}


def save_state(state: dict) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1), "utf-8")
    os.replace(tmp, STATE_FILE)


def pages_today(state: dict) -> dict:
    day = state.setdefault("daily", {})
    today = datetime.now().strftime("%Y-%m-%d")
    if day.get("day") != today:
        day.clear()
        day.update({"day": today, "pages": 0})
    return day


# ---------------------------------------------------------------- input

def iter_candidates(only: Path | None):
    if only is not None:
        yield Path(only)
        return
    now = time.time()
    for p in sorted(INBOX.iterdir()):
        if not p.is_file() or p.name.startswith("."):
            continue
        if p.suffix.lower() not in MIME:
            continue
        st = p.stat()
        if st.st_size == 0 or now - st.st_mtime < MIN_AGE_S:
            continue
        yield p


def sha256_of(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def photo_time(p: Path) -> datetime:
    m = CAMERA_NAME.match(p.stem)
    if m:
        try:
            return datetime.strptime(m.group(1) + m.group(2), "%Y%m%d%H%M%S")
        except ValueError:
            pass
    return datetime.fromtimestamp(p.stat().st_mtime)


def inside_inbox(p: Path) -> bool:
    try:
        p.resolve().relative_to(INBOX.resolve())
        return True
    except (ValueError, OSError):
        return False


# ---------------------------------------------------------------- transport

def post_json(url: str, payload: dict, key: str) -> dict:
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        method="POST",
        headers={
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "journal-ocr/1.0",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_S) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")
        msg = body
        try:
            err = json.loads(body)
            detail = err.get("error")
            msg = (detail.get("message") if isinstance(detail, dict) else detail) \
                or err.get("message") or body
        except ValueError:
            pass
        if exc.code in (429, 500, 502, 503, 504):
            raise Transient(f"HTTP {exc.code}: {msg[:300]}") from exc
        hint = {
            400: "request rejected (does this model accept image input?)",
            401: "bad or missing OPENCODE_API_KEY",
            402: "out of credits in OpenCode Console",
            403: "key has no access to this model",
            404: "model not found or not enabled in Console",
        }.get(exc.code, "request failed")
        raise Fatal(f"HTTP {exc.code} — {hint}: {msg[:300]}") from exc
    except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
        raise Transient(f"network: {exc}") from exc


def _request(url: str, payload: dict, key: str) -> dict:
    last: Exception | None = None
    for attempt in (1, 2, 3):
        try:
            return post_json(url, payload, key)
        except Transient as exc:
            last = exc
            if attempt < 3:
                wait = 2 ** attempt
                log(f"  retry {attempt}/3 in {wait}s ({exc})")
                time.sleep(wait)
    raise Transient(str(last))


def _extract(body: dict, model: str) -> tuple[str, dict]:
    if not isinstance(body, dict):
        raise Fatal("response is not a JSON object")
    if body.get("error"):
        err = body["error"]
        raise Fatal(f"gateway error: {err.get('message') if isinstance(err, dict) else err}")

    choices = body.get("choices") or []
    if not choices:
        raise Fatal(f"no choices in response: {json.dumps(body)[:300]}")
    choice = choices[0]
    finish = choice.get("finish_reason")
    content = (choice.get("message") or {}).get("content")
    if isinstance(content, list):
        content = "".join(p.get("text", "") for p in content
                          if isinstance(p, dict) and p.get("type", "text") == "text")
    text = (content or "").strip()
    if not text:
        if finish == "content_filter":
            raise Transient("model refused (content_filter)")
        raise Transient(f"empty transcription (finish_reason={finish})")
    if finish in ("length", "max_tokens"):
        log("  warning: hit token limit, output may be truncated")

    usage = body.get("usage") or {}
    return text, {"model": body.get("model", model), "cost": usage.get("cost")}


def call_model(img: Path, model: str, key: str, url: str) -> tuple[str, dict]:
    raw = img.read_bytes()
    if len(raw) > MAX_BYTES:
        raise Fatal(f"{img.name} is {len(raw) // (1 << 20)} MiB, "
                    f"over the {MAX_BYTES // (1 << 20)} MiB guard; downscale it first")
    blob = base64.b64encode(raw).decode("ascii")
    total_cost = 0.0

    def attempt(prompt: str) -> tuple[str, dict]:
        nonlocal total_cost
        payload = {
            "model": model,
            "messages": [
                {"role": "system", "content": SYSTEM},
                {"role": "user", "content": [
                    {"type": "text", "text": prompt},
                    {"type": "image_url",
                     "image_url": {"url": f"data:{MIME[img.suffix.lower()]};base64,{blob}"}},
                ]},
            ],
            "temperature": 0,
            "max_tokens": MAX_TOKENS,
        }
        text, meta = _extract(_request(url, payload, key), model)
        if isinstance(meta.get("cost"), (int, float)):
            total_cost += meta["cost"]
        return text, meta

    text, meta = attempt(PROMPT)
    if looks_like_reasoning(text):
        log("  output looks like model reasoning, retrying with a stricter prompt")
        text, meta = attempt(RETRY_PROMPT)
        if looks_like_reasoning(text):
            raise Transient("model replied with analysis instead of a transcription")
    return text, {**meta, "cost": total_cost}


# ---------------------------------------------------------------- output

def yaml_str(s: str) -> str:
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def write_note(img: Path, sha: str, text: str, meta: dict) -> Path:
    dt = photo_time(img)
    folder = VAULT / NOTES_DIR
    folder.mkdir(parents=True, exist_ok=True)

    base = dt.strftime("%Y-%m-%d %H%M%S")
    note = folder / f"{base}.md"
    if note.exists():
        note = folder / f"{base} ({sha[:8]}).md"

    lines = [
        "---",
        f"date: {dt:%Y-%m-%d}",
        f'time: "{dt:%H:%M:%S}"',
        f"source: {yaml_str(img.name)}",
        f'sha256: "{sha}"',
        f"ocr: opencode/{meta.get('model') or model_name()}",
        "pages: 1",
        "status: unreviewed",
        "tags:",
        "  - journal",
        "  - scan",
        "---",
        "",
    ]

    body = text or "_(no text detected)_"
    n_bad = body.count("[?]")
    if n_bad:
        body = (f"> [!warning] {n_bad} illegible spot(s) marked [?]\n"
                "> Check against the original.\n\n" + body)

    tmp = folder / f".{note.name}.tmp"
    tmp.write_text("\n".join(lines) + body + "\n", "utf-8")
    os.replace(tmp, note)
    return note


def archive(img: Path, sha: str, kind: str, dt: datetime) -> Path:
    sub = "_failed" if kind == "failed" else "_done"
    target_dir = INBOX / sub / dt.strftime("%Y-%m")
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / f"{sha[:8]}_{img.name}"
    if target.exists():
        target = target_dir / f"{sha[:8]}_{img.stem}-{int(time.time())}{img.suffix}"
    os.replace(img, target)
    return target


def notify(title: str, body: str) -> None:
    try:
        subprocess.run(
            ["termux-notification", "--title", title, "--content", body],
            timeout=10, check=False, capture_output=True,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        pass


# ---------------------------------------------------------------- commands

def cmd_check() -> int:
    key = os.environ.get("OPENCODE_API_KEY", "").strip()
    ok = True
    checks = [
        ("env file", True, f"{ENV_FILE} " + ("found" if ENV_FILE.is_file() else "missing")),
        ("api key", bool(key), "OPENCODE_API_KEY " + ("set" if key else "MISSING")),
        ("model", True, model_name()),
        ("inbox", INBOX.is_dir(), str(INBOX)),
        ("vault", VAULT is not None and VAULT.is_dir(), str(VAULT)),
    ]
    for label, good, detail in checks:
        log(f"{'ok  ' if good else 'FAIL'} {label}: {detail}")
        ok = ok and good

    if not INBOX.is_dir() and str(INBOX).startswith("/storage/"):
        log("hint: run `termux-setup-storage` and grant access to Pictures")
    if INBOX.is_dir():
        n = sum(1 for p in INBOX.iterdir() if p.is_file() and p.suffix.lower() in MIME)
        log(f"ok   inbox: {n} image(s) at top level")
    if VAULT is not None and VAULT.is_dir():
        log(f"ok   notes go to: {VAULT / NOTES_DIR}")
    return 0 if ok else 2


def cmd_retry() -> int:
    failed_dir = INBOX / "_failed"
    state = load_state()
    state.setdefault("notes", {})
    state.setdefault("attempts", {})

    moved = 0
    if failed_dir.is_dir():
        for src in sorted(p for p in failed_dir.rglob("*") if p.is_file()):
            if src.suffix.lower() not in MIME:
                continue
            sha = sha256_of(src)
            entry = state["notes"].get(sha)
            if entry and entry.get("status") == "ok":
                log(f"skip {src.name}: already recorded as ok")
                continue
            state["notes"].pop(sha, None)
            state["attempts"].pop(sha, None)

            name = src.name[len(sha[:8]) + 1:] if src.name.startswith(sha[:8] + "_") else src.name
            target = INBOX / name
            n = 2
            while target.exists():
                target = INBOX / f"{Path(name).stem}-retry-{n}{Path(name).suffix}"
                n += 1
            os.replace(src, target)
            moved += 1
            log(f"requeued {src.relative_to(failed_dir)} -> {target.name}")

    # give images still waiting in the inbox a fresh 3-attempt budget
    if INBOX.is_dir():
        for p in INBOX.iterdir():
            if p.is_file() and p.suffix.lower() in MIME:
                state["attempts"].pop(sha256_of(p), None)

    save_state(state)
    log(f"retry: {moved} file(s) back in the inbox; "
        f"attempt counters reset (run `scan` or wait for cron)")
    return 0


def cmd_scan(only: Path | None, dry_run: bool, model: str) -> int:
    problems = []
    if not INBOX.is_dir():
        problems.append(f"inbox missing: {INBOX} (termux-setup-storage?)")
    if VAULT is None:
        problems.append("OBSIDIAN_VAULT is not set")
    elif not VAULT.is_dir():
        problems.append(f"vault missing: {VAULT}")
    key = os.environ.get("OPENCODE_API_KEY", "").strip()
    if not key and not dry_run:
        problems.append("OPENCODE_API_KEY is not set")
    if problems:
        for p in problems:
            log("config error: " + p)
        return 2

    url = os.environ.get("OPENCODE_URL") or DEFAULT_URL
    state = load_state()
    day = pages_today(state)
    started = datetime.now()
    t0 = time.monotonic()
    processed: list[str] = []
    failed: list[str] = []
    duplicates: list[str] = []
    errors: list[dict] = []
    pages_billed = 0
    total_cost = 0.0

    for img in iter_candidates(only):
        if len(processed) + len(failed) >= MAX_PER_RUN:
            log(f"per-run cap ({MAX_PER_RUN}) reached")
            break
        if time.monotonic() - t0 > RUN_BUDGET_S:
            log("run budget exhausted")
            break
        if day["pages"] >= DAILY_CAP:
            log(f"daily cap ({DAILY_CAP} pages) reached")
            break
        if not img.is_file():
            log(f"skip, not a file: {img}")
            continue
        if img.suffix.lower() not in MIME:
            log(f"skip, unsupported type: {img.name}")
            continue

        sha = sha256_of(img)
        dt = photo_time(img)

        if sha in state["notes"]:
            duplicates.append(img.name)
            if not dry_run and inside_inbox(img):
                archive(img, sha, "done", dt)
                log(f"duplicate, archived: {img.name}")
            continue

        if dry_run:
            log(f"would OCR {img.name} ({img.stat().st_size // 1024} KiB)")
            processed.append(img.name)
            continue

        try:
            text, meta = call_model(img, model, key, url)
        except Fatal as e:
            log(f"FATAL: {e}")
            errors.append({"file": img.name, "error": str(e), "fatal": True})
            notify("Journal OCR stopped", str(e)[:120])
            save_state(state)
            _write_run_log(started, t0, processed, failed, duplicates, pages_billed,
                           dry_run, errors, total_cost)
            return 2
        except Transient as e:
            attempts = state["attempts"].get(sha, 0) + 1
            state["attempts"][sha] = attempts
            log(f"OCR failed for {img.name} (attempt {attempts}): {e}")
            errors.append({"file": img.name, "error": str(e)})
            if attempts >= 3:
                if inside_inbox(img):
                    archive(img, sha, "failed", dt)
                state["attempts"].pop(sha, None)
                state["notes"][sha] = {
                    "status": "failed", "error": str(e)[:500],
                    "at": datetime.now().isoformat(timespec="seconds"),
                }
                failed.append(img.name)
            save_state(state)
            continue

        note = write_note(img, sha, text, meta)
        if inside_inbox(img):
            archive(img, sha, "done", dt)
        state["notes"][sha] = {
            "status": "ok",
            "note": str(note.relative_to(VAULT)),
            "model": meta.get("model"),
            "at": datetime.now().isoformat(timespec="seconds"),
        }
        state["attempts"].pop(sha, None)
        day["pages"] += 1
        pages_billed += 1
        cost = meta.get("cost")
        if isinstance(cost, (int, float)):
            total_cost += cost
        processed.append(img.name)
        save_state(state)
        cost_s = f", ${cost:.4f}" if isinstance(cost, (int, float)) else ""
        log(f"note: {note.name}{cost_s}")

    _write_run_log(started, t0, processed, failed, duplicates, pages_billed,
                   dry_run, errors, total_cost)

    if not dry_run and (processed or failed):
        summary = f"{len(processed)} note(s)"
        if failed:
            summary += f", {len(failed)} failed"
        if total_cost:
            summary += f", ${total_cost:.4f}"
        notify("Journal OCR", summary)

    seconds = round(time.monotonic() - t0, 1)
    log(f"done in {seconds}s: {len(processed)} ok, {len(failed)} failed, "
        f"{len(duplicates)} duplicate(s)")
    return 0 if not failed else 1


def _write_run_log(started, t0, processed, failed, duplicates, pages, dry_run, errors, cost):
    record = {
        "started": started.isoformat(timespec="seconds"),
        "seconds": round(time.monotonic() - t0, 1),
        "processed": processed,
        "failed": failed,
        "duplicates": duplicates,
        "pages": pages,
        "cost": round(cost, 6),
        "dry_run": dry_run,
        "errors": errors,
    }
    try:
        RUN_LOG.parent.mkdir(parents=True, exist_ok=True)
        with open(RUN_LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError as e:
        log(f"cannot write run log: {e}")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", nargs="?", default="scan", choices=("scan", "check", "retry"))
    ap.add_argument("--only", help="process a single image (testing)")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--model", help=f"model id (default: $OPENCODE_MODEL or {DEFAULT_MODEL})")
    args = ap.parse_args()

    if args.command == "check":
        return cmd_check()

    STATE_DIR.mkdir(parents=True, exist_ok=True)
    with open(LOCK_FILE, "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            log("another scan is already running; exiting")
            return 0
        if args.command == "retry":
            return cmd_retry()
        return cmd_scan(Path(args.only).expanduser() if args.only else None,
                        args.dry_run, args.model or model_name())


if __name__ == "__main__":
    sys.exit(main())
