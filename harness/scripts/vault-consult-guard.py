#!/usr/bin/env python3
"""
UserPromptSubmit hook: mandatory vault consultation guard.

Fires on EVERY user prompt (all session types, headless included). Via
additionalContext it injects:

  (a) a non-optional directive to consult the vault before answering anything
      that could relate to the user's own work, notes, projects, clients or
      colleagues, and
  (b) up to MAX_FILES candidate vault files, ranked by relevance to salient
      terms in the prompt, so the real context is surfaced on the same turn.

Without this hook the vault is passive: the model only reads it when it thinks
to. With it, every turn starts from the vault. That single behaviour is most of
what makes the setup work.

Design notes:
  * Fail-open. Any error means emit just the directive (or nothing) and exit 0.
    It NEVER exits 2, so it can never erase or block a prompt.
  * Pure stdlib. Candidates come from a SQLite FTS5 index of every vault
    note, kept outside the vault at INDEX and ranked by BM25 (file name and
    title weigh more than body). A prompt only queries it (tens of ms). When
    the index is older than REFRESH_AFTER, the hook starts `--refresh` in the
    background, which re-reads only changed notes. An in-hook walk of the
    vault on every prompt stops scaling somewhere past a few thousand notes.
  * RESTRICTED_DIR is never walked. See CONFIDENTIALITY.md for what that does
    and, importantly, what it does not do.

Vault root resolution: ~/.claude/vault-path, one absolute path, written by
install.sh. Re-point that file if the vault moves; nothing else needs editing.
"""
import sys
import os
import json
import re
import signal
import sqlite3
import subprocess
import time

VAULT = ""
try:
    with open(os.path.expanduser("~/.claude/vault-path")) as fh:
        VAULT = fh.read().strip()
except Exception:
    pass

MAX_FILES = 8
FRESH_DAYS = 14            # no vault writes in this long means it may have moved
INDEX = os.path.expanduser("~/.claude/state/vault-index.sqlite")
REFRESH_AFTER = 600        # seconds
LOCK_STALE = 900           # seconds; a refresh lock this old was abandoned
SF_DATALESS = 0x40000000   # st_flags bit: a cloud-evicted file a read would download
MAX_FILE_BYTES = 300_000   # skip anything larger than a normal note
RESTRICTED_DIR = "99-restricted"
SKIP_DIRS = {".git", ".obsidian", ".trash", "node_modules", RESTRICTED_DIR}

DIRECTIVE = (
    "MANDATORY VAULT CHECK. The vault is the canonical record of this user's "
    "work: engagements, clients, projects, decisions, meetings, people, and "
    "the standing conventions they work by.\n"
    "Before answering, if this prompt could PLAUSIBLY relate to any of the "
    "above, you MUST search the vault and read the relevant files first. Do "
    "not answer from memory or assumption when the vault may hold the real "
    "context. When unsure whether it is relevant, search. Only skip when the "
    "question is clearly generic and has nothing to do with this user's work.\n"
    "Vault path: " + VAULT + "\n"
    "Do not restate vault content verbatim in your synthesis."
)

# Words that make poor search terms.
STOP = set((
    "a an the and or but if then else of to in on at by for with from into over "
    "under about as is are was were be been being this that these those it its you "
    "your i me my we our he she they them his her their do does did done can could "
    "should would will just get got need want make made how what why when where "
    "which who whom whose not no yes please tell show give find help out up so more "
    "most some any all one two very really thing things stuff also than too now new "
    "use using used way ways let lets know think see look have has had here there "
    "still current latest recent again back down off same each other around"
).split())


def salient_terms(prompt):
    # A capital that only starts a sentence ("Read my notes") is not a name.
    prompt = re.sub(r"(^|[.!?]\s+)([A-Z])", lambda m: m.group(1) + m.group(2).lower(), prompt or "")
    words = re.findall(r"[A-Za-z][A-Za-z0-9'\-]{2,}", prompt)
    seen, terms = set(), []
    for w in words:
        lw = w.lower()
        if lw in STOP or lw in seen:
            continue
        seen.add(lw)
        terms.append(w)
    # Proper-noun-ish (capitalised) terms first: names, clients, projects.
    terms.sort(key=lambda w: (0 if w[:1].isupper() else 1))
    return terms[:12]


def _weight(term):
    # Rare / specific terms count for more: proper nouns, codes with digits,
    # and long words. Generic short words count for one.
    strong = term[:1].isupper() or any(c.isdigit() for c in term) or len(term) >= 9
    return (3, True) if strong else (1, False)


def _title(text, fn):
    m = re.search(r"^#\s+(.+)$", text, re.M)
    return m.group(1).strip() if m else fn[:-3]


def refresh_index(vault=VAULT, index=INDEX):
    os.makedirs(os.path.dirname(index), exist_ok=True)
    lock = index + ".lock"
    try:
        if time.time() - os.path.getmtime(lock) > LOCK_STALE:
            os.remove(lock)
    except OSError:
        pass
    try:
        os.close(os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
    except FileExistsError:
        return
    # A read stuck on iCloud must end before its lock goes stale, or stuck refreshes pile up.
    signal.alarm(LOCK_STALE - 60)
    try:
        db = sqlite3.connect(index, timeout=30)
        db.execute("PRAGMA journal_mode=WAL")
        # Contentless: the index holds no copy of the notes, which halves its size.
        db.execute("CREATE VIRTUAL TABLE IF NOT EXISTS docs USING fts5(name, title, body, content='', "
                   "contentless_delete=1, tokenize='unicode61 remove_diacritics 2')")
        db.execute("CREATE TABLE IF NOT EXISTS files(rid INTEGER PRIMARY KEY, path TEXT UNIQUE, mtime REAL)")
        db.execute("CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v REAL)")
        known = {p: (m, r) for r, p, m in db.execute("SELECT rid, path, mtime FROM files")}
        seen = set()
        for root, dirs, files in os.walk(vault):
            dirs[:] = [d for d in dirs if not d.startswith(".") and d not in SKIP_DIRS]
            for fn in files:
                if not fn.endswith(".md"):
                    continue
                fp = os.path.join(root, fn)
                rel = os.path.relpath(fp, vault)
                try:
                    st = os.stat(fp)
                    if st.st_size > MAX_FILE_BYTES:
                        continue
                    seen.add(rel)
                    old = known.get(rel)
                    if (old and old[0] == st.st_mtime) or st.st_flags & SF_DATALESS:
                        continue
                    with open(fp, "r", encoding="utf-8", errors="ignore") as f:
                        text = f.read()
                except OSError:
                    continue
                if old:
                    rid = old[1]
                    db.execute("DELETE FROM docs WHERE rowid = ?", (rid,))
                    db.execute("UPDATE files SET mtime = ? WHERE rid = ?", (st.st_mtime, rid))
                else:
                    rid = db.execute("INSERT INTO files(path, mtime) VALUES (?, ?)", (rel, st.st_mtime)).lastrowid
                db.execute("INSERT INTO docs(rowid, name, title, body) VALUES (?, ?, ?, ?)",
                           (rid, fn[:-3], _title(text, fn), text))
        for rel in set(known) - seen:
            db.execute("DELETE FROM docs WHERE rowid = ?", (known[rel][1],))
            db.execute("DELETE FROM files WHERE rid = ?", (known[rel][1],))
        db.execute("INSERT OR REPLACE INTO meta VALUES ('built_at', ?)", (time.time(),))
        db.commit()
        db.close()
    finally:
        signal.alarm(0)
        os.remove(lock)


def index_age(index=INDEX):
    try:
        db = sqlite3.connect(f"file:{index}?mode=ro", uri=True, timeout=0.5)
        try:
            return time.time() - db.execute("SELECT v FROM meta WHERE k = 'built_at'").fetchone()[0]
        finally:
            db.close()
    except Exception:
        return float("inf")


def search(terms, index=INDEX):
    if not terms or not os.path.exists(index):
        return []
    db = sqlite3.connect(f"file:{index}?mode=ro", uri=True, timeout=0.5)
    try:
        n = db.execute("SELECT count(*) FROM files").fetchone()[0]
        # Drop terms in about two thirds of the vault: there they behave like
        # stopwords. Rare proper nouns (names, client codes) carry the ranking.
        common_cap = max(8, int(0.65 * n))
        kept = []
        for t in terms:
            q = '"' + t.replace('"', "") + '"'
            df = db.execute("SELECT count(*) FROM docs WHERE docs MATCH ?", (q,)).fetchone()[0]
            if 0 < df <= common_cap:
                kept.append((q, _weight(t)[1]))
        # Keep only clear signal: a strong term, or at least 3 generic terms.
        if not kept or (not any(s for _, s in kept) and len(kept) < 3):
            return []
        # FTS5 bm25 sums column weights before length normalisation, so a long
        # note named for the query still loses to short notes that mention it.
        # Notes whose file name or title hold a strong term go first.
        sql = ("SELECT f.path FROM docs JOIN files f ON f.rid = docs.rowid WHERE docs MATCH ? "
               "ORDER BY bm25(docs, 8.0, 4.0, 1.0) * "
               "(CASE WHEN f.path LIKE '04-archive/%' THEN 0.8 ELSE 1.0 END) LIMIT ?")
        strong = [q for q, s in kept if s]
        hits = []
        if strong:
            hits = [r[0] for r in db.execute(sql, ("{name title} : (" + " OR ".join(strong) + ")", MAX_FILES // 2))]
        for (path,) in db.execute(sql, (" OR ".join(q for q, _ in kept), MAX_FILES * 2)):
            if path not in hits:
                hits.append(path)
        return hits[:MAX_FILES]
    finally:
        db.close()


def vault_health():
    """'ok' | 'unset' | 'missing' | 'stale'. Cheap: four stats, no walk.

    A vault that has silently moved is the failure mode that matters, because
    every answer after it is confidently sourced from a dead copy.
    """
    if not VAULT:
        return "unset"
    if not os.path.isdir(VAULT):
        return "missing"
    newest = 0.0
    for probe in ("log.md", "00-inbox", "daily", ".obsidian/workspace.json"):
        try:
            newest = max(newest, os.path.getmtime(os.path.join(VAULT, probe)))
        except OSError:
            pass
    if not newest:
        # Directory exists but no probe file does: a husk left by a move.
        return "missing"
    if time.time() - newest > FRESH_DAYS * 86400:
        return "stale"
    return "ok"


def health_warning(state):
    if state == "unset":
        return ("*** VAULT PATH NOT CONFIGURED: ~/.claude/vault-path is missing "
                "or empty, so no vault is being consulted. Fix it before "
                "answering anything about this user's work. ***")
    if state == "missing":
        head = ("*** VAULT PATH BROKEN: the configured vault path does not "
                "exist on disk. The vault has almost certainly MOVED. ***")
    else:
        head = ("*** VAULT FRESHNESS WARNING: nothing under the configured "
                "vault path has been written in over %d days. The live vault "
                "may have moved, leaving this copy stale. ***" % FRESH_DAYS)
    return head + (
        "\nConfigured path: " + VAULT +
        "\nBefore answering anything about this user's work: verify the real "
        "location on disk, then re-point ~/.claude/vault-path. Do not silently "
        "answer from a stale copy or from memory."
    )


def main():
    try:
        raw = sys.stdin.read()
        data = json.loads(raw) if raw.strip() else {}
    except Exception:
        data = {}
    # Field name has varied across versions; accept either.
    prompt = data.get("user_input") or data.get("prompt") or ""

    context = DIRECTIVE
    try:
        state = vault_health()
    except Exception:
        state = "ok"
    if state != "ok":
        context = health_warning(state) + "\n\n" + context
    try:
        if VAULT and index_age() > REFRESH_AFTER:
            subprocess.Popen([sys.executable, os.path.abspath(__file__), "--refresh"],
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, start_new_session=True)
    except Exception:
        pass
    try:
        hits = search(salient_terms(prompt))
    except Exception:
        hits = []
    if hits:
        context += (
            "\n\nCandidate vault files matching this prompt (read the relevant "
            "ones before answering; this list is a floor, not a ceiling):\n"
            + "\n".join("  - " + h for h in hits)
        )

    print(json.dumps({
        "hookSpecificOutput": {
            "hookEventName": "UserPromptSubmit",
            "additionalContext": context,
        }
    }))


if __name__ == "__main__":
    if sys.argv[1:] == ["--refresh"]:
        if VAULT and os.path.isdir(VAULT):
            refresh_index()
        sys.exit(0)
    try:
        main()
    except Exception:
        pass
    sys.exit(0)
