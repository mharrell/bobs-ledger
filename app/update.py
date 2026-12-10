#!/usr/bin/env python3
"""Check for a Bob's Ledger release and apply it.

Flow (also wired into live.py's startup): GET the update manifest from the
collector, decide direction against this install (see decide()), and if the
release is NEWER — and its Ed25519 signature verifies against the key pinned in
`release_sig.py` — after a y/N prompt, download the release zip, verify its
sha256 against the manifest, and extract it over the install directory.
Your local data (decision_logs/, corpus_out/, .review_cache/ and the
dev-side tooling directories such as .git) is never touched. live.py restarts itself when an
update applies, so a checked-and-accepted update is one prompt.

The signature is not optional and has no bypass flag (2026-10-07). A sha256
from the release server proves the download was not corrupted; it says nothing
about who published it, because whoever can rewrite the manifest can rewrite
the hash next to it. The signature is what makes the release channel a channel
rather than a backdoor with a checksum.

Direction: release versions are git shas — there is no ordering. The
manifest's publish timestamp decides, compared against the timestamp this
install last updated at. A released zip carries that stamp inside it
(`.update_state.json`, written by publish_release.py at build time), so a
freshly unzipped install can be told a newer release exists; without it the
first check could only ever answer "unknown" and the README's "zip installs
keep themselves current" was unreachable (found 2026-10-02). A git checkout
has no VERSION and stays "unknown" — shas can't prove which side is newer,
and guessing once downgraded a fresh clone of main onto the older published
zip. `--force` applies regardless.

An update check must never block play: every failure mode (offline, no
manifest, bad json) returns "no update" and the coach starts normally.

Usage:
    python update.py            # prompt+apply if the release is newer
    python update.py --check    # report only
    python update.py --yes      # apply without prompting
    python update.py --force    # apply even if direction is unknown/local-newer
"""
import argparse
import hashlib
import io
import json
import os
import shutil
import stat
import sys
import urllib.request
import zipfile

import release_sig  # noqa: E402 - sits beside this file, with ed25519.py
from config import LAUNCHERS, trust_store  # noqa: E402 - config.py, beside this file

# macOS + a python.org build ship no CA bundle, so every https call here fails
# with CERTIFICATE_VERIFY_FAILED until OpenSSL is pointed at one (MEASURED
# 2026-10-16 — see `config.trust_store`). It has to run BEFORE the first
# request, which is why it is at import and not inside a helper.
trust_store()

_HERE = os.path.dirname(os.path.abspath(__file__))


def _install_root():
    """Where VERSION and .update_state.json live.

    A release unpacks the code at the zip's ROOT, so the stamps sit beside
    this file. The project's earlier layout nested the code one level down
    (`hearth-coach/`) with the stamps above it, and a checkout of that shape
    must keep working — so prefer whichever directory actually holds a
    VERSION file, and fall back to this one (2026-10-02, the spin-out into
    its own repository made the flat layout the normal case).
    """
    if os.path.exists(os.path.join(_HERE, "VERSION")):
        return _HERE
    parent = os.path.dirname(_HERE)
    if os.path.exists(os.path.join(parent, "VERSION")):
        return parent
    return _HERE


ROOT = _install_root()                 # the install root: VERSION's home
VERSION_FILE = os.path.join(ROOT, "VERSION")
STATE_FILE = os.path.join(ROOT, ".update_state.json")
MANIFEST_URL = os.environ.get(
    "HEARTH_UPDATE_URL",
    "https://hearth-telemetry-collector.bobs-ledger.workers.dev/release/latest.json")
UA = "hearth-coach-telemetry/1.0"  # workers.dev 403s the python-urllib UA

#: Zip entries that may never overwrite local data, by path segment.
#: Matched at ANY depth: every shipped path is nested under the repo folder
#: (`decision_logs/...`), so a first-segment-only test never
#: fired — the guard was inert while both the docstring and PROTECTED
#: claimed local data was protected (found 2026-10-02 by applying a
#: realistically nested zip: decision logs were overwritten).
PROTECTED = {"decision_logs", "corpus_out", ".review_cache", ".git",
             ".claude", "img_cache",
             # The player's sharing answer and the local copies of what was
             # shared: an update must never overwrite either, and a consent
             # question silently re-asked after an update would be its own
             # kind of wrong. The save-every-replay answer (2026-10-07) is
             # the same class: a player who opted in must stay opted in.
             ".share_consent.json", "session_reports",
             ".save_all_replays.json",
             # Local unknown-card observations (season cutover tracking).
             "unknown_cards.json",
             # The Settle Up tab's store — one JSON per game the player chose
             # to keep (`replay_store.DIR_NAME`). It shipped with the other two
             # guards and without this one (2026-10-15), and it is the same
             # class of per-user data as decision_logs/ above: ROADMAP.md names
             # saved_replays explicitly and says all three guards belong in the
             # commit that creates the directory.
             "saved_replays",
             # Where THIS install was told Hearthstone lives (2026-10-06).
             # config.py --set writes it, config.py reads it at import, and no
             # release carries it — but a player whose game sits on another
             # drive would silently go back to being told "no log folder" if
             # an update ever overwrote it.
             ".hs_home.json",
             # A release signing key has no business inside an install folder,
             # and the one thing worse than it being there is an update
             # overwriting it (2026-10-07).
             ".bobs-ledger-release.key", "release_signing_key"}

#: The largest release zip this client will read, in bytes.
#:
#: `download_zip` used to call `r.read()` on a 300-second timeout: whatever the
#: server sent, however large, was read into memory and then unpacked over the
#: install. The manifest's own `zip_bytes` is the exact cap — and it is SIGNED
#: now, so it is the publisher's number rather than the server's — with this as
#: the ceiling for a manifest that does not carry one (2026-10-07).
MAX_ZIP_BYTES = 64 * 1024 * 1024

#: Extraction ceilings, checked BEFORE anything is written to `.staging`.
#: A zip's declared sizes are metadata its author writes, so these are the
#: cheap refusal rather than the whole defence: zipfile truncates each member
#: at its declared size and verifies a CRC, which turns a lying header into a
#: BadZipFile instead of a full disk (2026-10-07).
MAX_ENTRIES = 20000
MAX_TOTAL_BYTES = 256 * 1024 * 1024

#: A release is unpacked here first, while the install keeps running the
#: version it started with. `new/` is the staged release, `old/` holds every
#: file the commit replaces, and `FILES` lists what a commit would put in
#: place — enough for either direction to be finished by a later start.
STAGING = ".staging"
#: Phase markers inside the staging directory, so recovery knows which way to
#: finish. APPLYING means a commit is in flight: if it is still here at
#: start-up, the install may be part old and part new, and the set-aside
#: copies are what put it back. APPLIED means the commit finished AND
#: verified — tidying up is all that is left, and rolling a good install back
#: would be the worse mistake.
APPLYING = "APPLYING"
APPLIED = "APPLIED"

#: What the last apply_zip refused or could not do. A refused entry is skipped
#: (as it always was) and an I/O failure now leaves the install alone instead
#: of propagating out of a coach start.
LAST_REFUSED = []
LAST_ERROR = None


def local_version():
    """This install's version: the VERSION file a release carries, else the
    git sha (a developer checkout), else unknown — and unknown is offered
    the update."""
    if os.path.exists(VERSION_FILE):
        return open(VERSION_FILE, encoding="utf-8").read().strip()
    try:
        import subprocess
        return subprocess.run(["git", "rev-parse", "--short", "HEAD"],
                              cwd=ROOT, capture_output=True, text=True,
                              timeout=5).stdout.strip() or "unknown"
    except Exception:  # noqa: BLE001
        return "unknown"


def fetch_manifest(timeout=8):
    """The latest release manifest, or None on any failure."""
    try:
        req = urllib.request.Request(MANIFEST_URL,
                                     headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))
    except Exception:  # noqa: BLE001 - offline/4xx/bad json: not an error
        return None


def load_state():
    """The last-applied release record, or {} (git checkout / legacy zip)."""
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f) or {}
    except Exception:  # noqa: BLE001 - absent/corrupt state == no state
        return {}


def save_state(manifest):
    """Record the release this install now carries (version + publish time)."""
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump({"version": manifest.get("version"),
                   "created": manifest.get("created")}, f)


def decide(local, manifest, state=None):
    """(action, detail) for this install vs the published release.

    Actions: "current" (nothing to do), "update" (the release is newer),
    "local-newer" (this install updated after the release was published),
    "unknown" (versions differ but nothing proves which is newer). Only
    "update" ever auto-offers. The timestamps are isoformat strings from
    the same publishing machine, so string comparison is the ordering.
    """
    if not manifest or not manifest.get("version"):
        return "current", ""
    created = manifest.get("created") or ""
    if state and state.get("created") and created:
        if created > state["created"]:
            return ("update",
                    f"{state.get('version') or local} -> {manifest['version']}")
        if created < state["created"]:
            return ("local-newer",
                    f"{state.get('version') or local} is newer than the "
                    f"published release {manifest['version']}")
        return "current", ""
    # No update state: a version match still counts as current, but any
    # other difference is unorderable — refuse to guess.
    if manifest["version"] == local:
        return "current", ""
    return ("unknown",
            f"installed {local or 'unknown'}, published {manifest['version']} "
            f"({created or 'no date'})")


def download_zip(manifest, key=None):
    """The release zip's bytes, sha-verified against the manifest.

    Read in bounded chunks: the manifest's SIGNED `zip_bytes` is the cap when it
    carries one, and MAX_ZIP_BYTES otherwise. The sha256 below is what proves
    the bytes are the ones the signature covers — but only once the manifest
    itself has been proven (verify_manifest), because a hash that arrives with
    the file it describes proves nothing about who sent it (2026-10-07).
    """
    key = key or os.environ.get("HEARTH_TELEMETRY_KEY")
    name = manifest.get("zip_name") or ""
    if not name.replace("-", "").replace("_", "").replace(".", "").isalnum():
        raise ValueError(f"suspicious zip name: {name!r}")
    declared = manifest.get("zip_bytes")
    limit = MAX_ZIP_BYTES
    where = "this client's ceiling"
    if isinstance(declared, int) and 0 < declared <= MAX_ZIP_BYTES:
        limit, where = declared, "the manifest"
    headers = {"User-Agent": UA}
    if key:
        headers["X-Telemetry-Key"] = key
    req = urllib.request.Request(
        MANIFEST_URL.rsplit("/", 1)[0] + "/" + name, headers=headers)
    chunks, total = [], 0
    with urllib.request.urlopen(req, timeout=300) as r:
        while True:
            chunk = r.read(65536)
            if not chunk:
                break
            total += len(chunk)
            if total > limit:
                raise ValueError(
                    f"the release is longer than the {limit} bytes allowed by "
                    f"{where} — refusing to read any more of it")
            chunks.append(chunk)
    data = b"".join(chunks)
    sha = hashlib.sha256(data).hexdigest()
    if sha != manifest.get("zip_sha256"):
        raise ValueError(
            f"zip sha mismatch: got {sha[:12]}, "
            f"manifest says {str(manifest.get('zip_sha256'))[:12]}")
    return data


def _safe_target(root, rel):
    """Absolute path for a zip entry, or None if it must be refused.

    Refuses zip-slip in every form Windows accepts, not just the POSIX
    ones: `..` components, absolute POSIX paths, drive-letter absolutes
    (`C:/evil.dll`), drive-relative paths and NTFS alternate data streams
    (any component containing `:`), and UNC (`//host/share`). The earlier
    guard tested only `startswith("/")` and `..`, so `C:/evil.dll` passed
    and `os.path.join` — where an absolute second argument discards the
    first — wrote outside the install root (found 2026-10-02).

    The resolved path is re-checked against the root afterwards, so a form
    nobody thought of still has to get past commonpath().
    """
    rel = (rel or "").replace("\\", "/")
    if rel.startswith("/"):
        return None                 # absolute POSIX path or UNC (//host/share)
    parts = [p for p in rel.split("/") if p not in ("", ".")]
    if not parts:
        return None
    for part in parts:
        if part == ".." or ":" in part:
            return None
    root_abs = os.path.abspath(root)
    target = os.path.abspath(os.path.join(root_abs, *parts))
    try:
        if os.path.commonpath([root_abs, target]) != root_abs:
            return None
    except ValueError:          # different drives: not under root
        return None
    return target


def _staging(root):
    return os.path.join(root, STAGING)


def _stage_dir(root, *parts):
    return os.path.join(_staging(root), *parts)


def _protected(rel):
    """True when a zip entry may never overwrite local data."""
    return any(p in PROTECTED
               for p in rel.split("/") if p not in ("", "."))


def _clear_staging(root):
    """Best effort: a leftover stage is an eyesore, never a failure."""
    staging = _staging(root)
    if os.path.isdir(staging):
        try:
            _force_rmtree(staging)
        except OSError:
            pass


def _marker(staging, name):
    """Write the phase marker, clearing the other one."""
    for other in (APPLYING, APPLIED):
        if other != name:
            try:
                os.remove(os.path.join(staging, other))
            except OSError:
                pass
    with open(os.path.join(staging, name), "w", encoding="utf-8") as f:
        f.write(name + "\n")


def _write_file_list(staging, entries):
    with open(os.path.join(staging, "FILES"), "w", encoding="utf-8") as f:
        for rel, _size in entries:
            f.write(rel + "\n")


def _file_list(staging):
    try:
        with open(os.path.join(staging, "FILES"), encoding="utf-8") as f:
            return [line.strip() for line in f if line.strip()]
    except OSError:
        return []


def stage_release(data, root=None):
    """Unpack a release into `.staging/new`, leaving the install untouched.

    Returns (entries, problems): `entries` is [(rel, size)] in zip order and
    `problems` names anything refused. Nothing outside `.staging` is written
    here, which is the point — unpacking is the slow, failure-prone half (a
    corrupt archive, a full disk, a killed process), and doing it while the
    install is still whole means it cannot cost the player their coach.
    """
    root = root or ROOT
    _clear_staging(root)
    new = _stage_dir(root, "new")
    os.makedirs(new, exist_ok=True)
    entries, problems = [], []
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        infos = z.infolist()
        # Refused BEFORE a single byte is decompressed, so a bomb costs one
        # central-directory read rather than a disk.
        if len(infos) > MAX_ENTRIES:
            raise ValueError(f"the release lists {len(infos)} entries, more "
                             f"than the {MAX_ENTRIES} this client will unpack")
        declared_total = sum(i.file_size for i in infos if not _protected(
            (i.filename or "").replace("\\", "/")))
        if declared_total > MAX_TOTAL_BYTES:
            raise ValueError(f"the release unpacks to {declared_total} bytes, "
                             f"more than the {MAX_TOTAL_BYTES} this client "
                             f"will write")
        for info in infos:
            rel = (info.filename or "").replace("\\", "/")
            if _protected(rel):
                continue
            target = _safe_target(new, rel)
            if target is None:
                problems.append(f"refused an entry outside the install: {rel}")
                continue
            if info.is_dir():
                os.makedirs(target, exist_ok=True)
                continue
            parent = os.path.dirname(target)
            if parent:
                os.makedirs(parent, exist_ok=True)
            with z.open(info) as src, open(target, "wb") as dst:
                shutil.copyfileobj(src, dst)
            entries.append((rel, info.file_size))
    return entries, problems


def verify_tree(entries, base):
    """(ok, problems) — every entry present under `base` at its stated size.

    Size is the cheap proof that a copy finished. A truncated file is exactly
    what a killed process leaves behind, and a truncated module is an install
    that cannot start.
    """
    problems = []
    for rel, size in entries:
        target = os.path.join(base, *rel.split("/"))
        if not os.path.exists(target):
            problems.append(f"missing from the release: {rel}")
        elif os.path.getsize(target) != size:
            problems.append(f"truncated: {rel} "
                            f"({os.path.getsize(target)} of {size} bytes)")
    return (not problems), problems[:8]


def commit_staged(entries, root=None):
    """Move the staged release into place, one atomic replace per file.

    Every file moves rather than being rewritten in place, so no file is ever
    half-written, and everything replaced is set aside first, so a failure or
    a kill part way through can be undone instead of left behind. Returns
    (written, problems); written is 0 when the commit was rolled back.
    """
    root = root or ROOT
    staging = _staging(root)
    new, old = _stage_dir(root, "new"), _stage_dir(root, "old")
    _marker(staging, APPLYING)
    _write_file_list(staging, entries)
    written = 0
    try:
        for rel, _size in entries:
            staged = os.path.join(new, *rel.split("/"))
            target = os.path.join(root, *rel.split("/"))
            parent = os.path.dirname(target)
            if parent:
                os.makedirs(parent, exist_ok=True)
            if os.path.exists(target):
                keep = os.path.join(old, *rel.split("/"))
                os.makedirs(os.path.dirname(keep), exist_ok=True)
                if os.path.exists(keep):
                    os.remove(keep)
                os.replace(target, keep)      # set the old one aside
            os.replace(staged, target)        # and land the new one
            if rel in LAUNCHERS and os.name == "posix":
                # A file moved into place keeps the mode the zip stamped
                # (publish_release sets 0o755 for both launchers); this is the
                # belt for archives built before that, and for a Mac player
                # who cannot double-click a .command without +x.
                try:
                    os.chmod(target, 0o755)
                except OSError:
                    pass
            written += 1
    except OSError as exc:
        # A file another process holds open lands here — a second coach window
        # is the real case. Undo rather than leave a mixed install behind.
        rollback(root)
        return 0, [f"{exc.strerror or exc}: {getattr(exc, 'filename', '')}"]
    ok, problems = verify_tree(entries, root)
    if not ok:
        rollback(root)
        return 0, problems
    _marker(staging, APPLIED)
    return written, []


def rollback(root=None):
    """Undo an interrupted commit. Returns the number of files restored.

    Every file the release replaced is put back from the set-aside copies, and
    every file it ADDED is removed — new code beside old code is the mixed
    state this sequence exists to prevent.
    """
    root = root or ROOT
    staging = _staging(root)
    new, old = _stage_dir(root, "new"), _stage_dir(root, "old")
    restored = 0
    for rel in _file_list(staging):
        target = os.path.join(root, *rel.split("/"))
        keep = os.path.join(old, *rel.split("/"))
        if os.path.exists(keep):
            if os.path.exists(target):
                os.remove(target)
            parent = os.path.dirname(target)
            if parent:
                os.makedirs(parent, exist_ok=True)
            os.replace(keep, target)
            restored += 1
        elif not os.path.exists(os.path.join(new, *rel.split("/"))):
            # No set-aside copy and no staged copy left: the commit added this
            # file, so the install never had it.
            if os.path.exists(target):
                os.remove(target)
    _clear_staging(root)
    return restored


def recover(root=None):
    """Finish an interrupted update, or tidy up after one. Message, or None.

    Called before anything else at start-up: a commit killed part way through
    leaves the APPLYING marker and an install that may be part old and part
    new. APPLIED means the commit finished and verified — then there is
    nothing to undo, and rolling a good install back would be the worse
    mistake, so clearing up is all that is left.
    """
    root = root or ROOT
    staging = _staging(root)
    if not os.path.isdir(staging):
        return None
    if os.path.exists(os.path.join(staging, APPLIED)):
        _clear_staging(root)
        return "tidied up after the last update"
    if os.path.exists(os.path.join(staging, APPLYING)):
        n = rollback(root)
        return (f"an update was interrupted; put {n} file(s) back to the "
                f"version that was working")
    _clear_staging(root)
    return "cleared an update that never started"


def apply_zip(data, root=None):
    """Install a release atomically, protecting local data.

    Three phases, where there used to be one: an update rewrote the install
    file by file, so being killed part way through left a tree that was part
    old and part new — with no way back but downloading the zip again. Now the
    release is unpacked into `.staging` (the running install untouched, so
    failing there costs nothing), checked against the zip, and only then moved
    into place, one atomic replace per file, everything replaced set aside
    first.

    Returns the count of files written (0 when nothing was applied), skips
    PROTECTED paths at any depth and refuses zip-slip entries exactly as
    before. Failures land in LAST_ERROR / LAST_REFUSED rather than being
    raised into a coach start.
    """
    global LAST_ERROR, LAST_REFUSED
    root = root or ROOT
    LAST_ERROR, LAST_REFUSED = None, []
    try:
        entries, refused = stage_release(data, root)
    except (OSError, zipfile.BadZipFile) as exc:
        LAST_ERROR = f"could not unpack the release: {exc}"
        _clear_staging(root)
        return 0
    except ValueError as exc:
        # A cap refused it (too many entries, or too many bytes). The release
        # is left alone and the reason is carried out to the player.
        LAST_ERROR = f"refused this release: {exc}"
        _clear_staging(root)
        return 0
    LAST_REFUSED = refused
    if not entries:
        _clear_staging(root)
        return 0
    ok, problems = verify_tree(entries, _stage_dir(root, "new"))
    if not ok:
        LAST_ERROR = ("the release did not unpack completely: "
                      + "; ".join(problems))
        _clear_staging(root)
        return 0
    written, errors = commit_staged(entries, root)
    if errors:
        LAST_ERROR = "could not install the release: " + "; ".join(errors)
    _clear_staging(root)
    return written


# --- reshaping a pre-app/ install -------------------------------------------
#: Before app/, the release unpacked the code AT the install root. Updating
#: one of those installs only ADDS app/ — the old flat tree stays behind, so
#: the player keeps all 62 loose files the reorganisation existed to remove.
#: These lists are the whole migration: local data follows the code, the old
#: shipped tree is deleted, nothing else at the root is touched.
_OLD_ROOT_DIRS = ("meta", "tests", "python-hslog", "__pycache__")
_OLD_ROOT_FILES = ("bobs-ledger.ico", "requirements.txt",
                   "requirements-dev.txt", "DESIGN.md", "ROADMAP.md",
                   ".gitattributes", ".gitignore")
_MOVES_INTO_APP = ("decision_logs", "corpus_out", ".review_cache", "img_cache",
                   "patch_reports", "transcripts", "reports",
                   ".art_miss.json", ".card_races.json", ".cards_cache.json",
                   ".cards_full.json", ".observed_tribes.json",
                   ".patch_state.json", ".patch_config.json",
                   ".trinkets_hsjson_cache.json",
                   ".trinkets_guides_cache.json", "comp_candidates.json")
#: Root entries a reshape must never delete: the new layout uses them too, or
#: they are the player's own.
_KEEP_AT_ROOT = {"README.md", "LICENSE", "docs",
                 "VERSION", ".update_state.json", "Bob's Ledger.lnk", "app",
                 # Every zip carries both launchers, and a reshape must not
                 # eat the one this platform actually starts.
                 *LAUNCHERS}


def _app_dir():
    return os.path.join(ROOT, "app")


def _force_rmtree(path):
    """rmtree that survives Windows' read-only bit.

    A directory that was copied off OneDrive, a CD or a read-only share
    carries FILE_ATTRIBUTE_READONLY, and rmtree refuses to delete such a
    directory with WinError 5 - nothing is locked, it is just an attribute.
    The rehearsal against a real OneDrive install left three stale
    directories behind for exactly this reason (2026-10-02), so clear the bit
    and retry instead of reporting a failure that is not one.
    """
    def _retry(func, target, _exc):
        try:
            os.chmod(target, stat.S_IWRITE)
            func(target)
        except OSError:
            raise

    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=_retry)
    else:                           # onexc arrived in 3.12; README says 3.9+
        shutil.rmtree(path, onerror=_retry)


def looks_pre_app(data):
    """True when the release uses app/ and the install is still the flat one:
    the zip carries app/live.py and a live.py sits at the install root."""
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            names = {n.replace("\\", "/") for n in z.namelist()}
    except Exception:  # noqa: BLE001 - apply_zip reports an unreadable zip
        return False
    return "app/live.py" in names and os.path.exists(
        os.path.join(ROOT, "live.py"))


def _move_into_app(name):
    """Move one local-data item into app/. Returns a line, or None.

    A directory is MERGED, never replaced: a collision must not destroy a
    file. A file the release already provided is dropped instead, because the
    shipped copy is the newer one.
    """
    src = os.path.join(ROOT, name)
    if name in _KEEP_AT_ROOT or not os.path.exists(src):
        return None
    dst = os.path.join(_app_dir(), name)
    os.makedirs(_app_dir(), exist_ok=True)
    if os.path.isdir(src):
        if not os.path.exists(dst):
            shutil.move(src, dst)
            return f"moved {name}/"
        merged = 0
        for entry in sorted(os.listdir(src)):
            if not os.path.exists(os.path.join(dst, entry)):
                shutil.move(os.path.join(src, entry),
                            os.path.join(dst, entry))
                merged += 1
        try:
            os.rmdir(src)
        except OSError:
            pass                # a colliding file is legitimately still there
        return f"merged {merged} file(s) into {name}/"
    if os.path.exists(dst):
        os.remove(src)
        return f"dropped the outdated {name}"
    shutil.move(src, dst)
    return f"moved {name}"


def migrate_flat_layout(data):
    """Reshape a flat install into the app/ layout. Returns what it did.

    Called AFTER apply_zip, deliberately: a failure here leaves a working
    install with some data still at the root, which is recoverable. Moving
    first would leave the OLD code running with its data already gone.
    """
    if not looks_pre_app(data):
        return []
    done = []
    for name in _MOVES_INTO_APP:
        try:
            line = _move_into_app(name)
        except OSError as exc:      # a locked cache must not stop the update
            line = f"could not move {name} ({exc})"
        if line:
            done.append(line)
    for name in _OLD_ROOT_DIRS:
        path = os.path.join(ROOT, name)
        if name in _KEEP_AT_ROOT or not os.path.exists(path):
            continue
        # Only once the release has put its own copy in app/ — before that,
        # this directory is the only code the install has.
        if name != "__pycache__" and not os.path.exists(
                os.path.join(_app_dir(), name)):
            continue
        try:
            _force_rmtree(path)
            done.append(f"removed the old {name}/")
        except OSError as exc:
            done.append(f"could not remove the old {name}/ ({exc})")
    stale = [f for f in _OLD_ROOT_FILES
             if os.path.exists(os.path.join(ROOT, f))]
    # Every module that now lives in app/ has a stale twin at the root. A
    # root .py with NO twin is the player's own file and is left alone.
    stale += [f for f in os.listdir(ROOT)
              if f.endswith(".py")
              and os.path.exists(os.path.join(_app_dir(), f))]
    for name in sorted(set(stale)):
        if name in _KEEP_AT_ROOT:
            continue
        try:
            os.remove(os.path.join(ROOT, name))
            done.append(f"removed the old {name}")
        except OSError as exc:
            done.append(f"could not remove {name} ({exc})")
    return done


def _ask(prompt_text, timeout=20.0):
    """A y/n answer from the console that can never hang.

    The update check runs BEFORE the overlay starts (live.py), so a question
    nobody answers is a coach that never appears: the player double-clicks,
    does not read the console, and nothing happens. The first version of this
    called input() and waited forever (2026-10-03).

    No terminal at all — a service, a redirected stdin, a scheduled task —
    means no question: the answer is "no" and they are asked again next start,
    which is exactly what a decline does.
    """
    if not sys.stdin or not sys.stdin.isatty():
        return ""
    print(prompt_text, end="", flush=True)
    try:
        import msvcrt
        import time as _time
        deadline = _time.time() + timeout
        while _time.time() < deadline:
            if msvcrt.kbhit():
                ch = msvcrt.getwch()
                print(ch)
                return ch.strip().lower()
            _time.sleep(0.05)
        print()
        return ""
    except ImportError:
        import select
        ready, _w, _x = select.select([sys.stdin], [], [], timeout)
        if not ready:
            print()
            return ""
        return sys.stdin.readline().strip().lower()


def verified_manifest(manifest, action, force=False):
    """(manifest, refusal) — the manifest, but only once it is PROVEN signed.

    Verification runs exactly when an update would be OFFERED, not on every
    start. An install that is already up to date has nothing to lose from an
    unsigned manifest, and telling that player the channel looks tampered with
    every single launch would be noise about something they cannot act on. The
    moment it matters is the moment something is about to be installed.

    `--force` is INCLUDED on purpose. It overrides the direction guess ("is this
    newer?"), which is a judgement call; it does not override "is this ours?",
    which is not. A signature check with a bypass flag is the bypass flag.
    """
    if not manifest or (action != "update" and not force):
        return manifest, None
    ok, why = release_sig.verify_manifest(manifest)
    return (manifest, None) if ok else (None, why)


def _print_refusal(why):
    """Say exactly what happened, and what it means. Never raise."""
    print(f"REFUSING this update: {why}.")
    print("  Nothing was downloaded and nothing was changed. A release whose")
    print("  signature does not verify is never installed: the whole point of")
    print("  the signature is that the release server alone cannot put code")
    print("  on your machine. If you did not expect this, it is worth taking")
    print("  seriously — it means the published release was changed by")
    print("  something other than the person holding the signing key.")


def run(prompt=True, assume_yes=False, key=None, force=False):
    """The full check flow. Returns 'applied', 'current', or 'declined'."""
    # Before anything else: if a previous update was killed part way through,
    # this install may be part old and part new, and that is fixed here rather
    # than left for the player to discover.
    recovered = recover()
    if recovered:
        print(f"Update recovery: {recovered}.")
    manifest = fetch_manifest()
    action, detail = decide(local_version(), manifest, load_state())
    manifest, refusal = verified_manifest(manifest, action, force=force)
    if refusal:
        _print_refusal(refusal)
        return "unproven"
    if action == "current":
        print("Bob's Ledger is up to date.")
        return "current"
    if action == "update" or force:
        if action != "update":
            print(f"--force: applying regardless ({detail})")
        print(f"Update available: {detail}"
              + (f" — {manifest['note']}" if manifest.get("note") else ""))
        if prompt and not assume_yes:
            if _ask("update now? [y/N] ") != "y":
                print("skipped — you'll be asked again next start")
                return "declined"
        try:
            data = download_zip(manifest, key=key)
        except Exception as e:      # noqa: BLE001 - any transport/verify failure
            # The player has already been TOLD an update is available, and with
            # --yes was not even asked, so this cannot be silent. A dropped
            # connection, a 404 on the zip or a sha256 mismatch used to vanish
            # into live.py's blanket guard around this call: the coach started on
            # the old version and said nothing at all (measured 2026-10-04).
            print(f"could not download {manifest['version']} "
                  f"({type(e).__name__}: {e}). Starting the version you have; "
                  "you will be offered it again next time.")
            return "current"
        n = apply_zip(data)
        if not n:
            # Nothing was applied, so this install is exactly as it was — say
            # so plainly. An update that quietly does nothing is worse than
            # one that says why it could not.
            print("could not install the update; this install is unchanged.")
            if LAST_ERROR:
                print(f"  {LAST_ERROR}")
            return "current"
        for line in LAST_REFUSED[:3]:
            print(f"  note: {line}")
        reshaped = migrate_flat_layout(data)
        save_state(manifest)
        print(f"updated to {manifest['version']} ({n} files). "
              "Restart the coach if it is running.")
        if reshaped:
            print("  tidied up after the old layout: "
                  + "; ".join(reshaped[:6])
                  + (" ..." if len(reshaped) > 6 else ""))
        return "applied"
    # local-newer / unknown: never guess direction (a fresh clone of a
    # newer main once looked "behind" and would have been downgraded).
    # A checkout is told the truth about how it updates; only a released
    # install with no update state gets the --force advice.
    if action == "unknown" and not os.path.exists(VERSION_FILE):
        print("Development checkout — a clone updates with `git pull`, so "
              f"the release channel stands aside (published: "
              f"{manifest.get('version')}).")
        return "current"
    print(f"No update applied — {detail}. "
          "Use `python update.py --force` to install the published release "
          "anyway.")
    return "current"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true", help="report only")
    ap.add_argument("--yes", "-y", action="store_true",
                    help="apply without prompting")
    ap.add_argument("--force", action="store_true",
                    help="apply even when the newer side can't be proven")
    ap.add_argument("--recover", action="store_true",
                    help="undo an update that was interrupted, then report")
    args = ap.parse_args()
    if args.recover:
        print(recover() or "nothing to recover — no update was interrupted.")
        return 0
    if args.check:
        m = fetch_manifest()
        action, detail = decide(local_version(), m, load_state())
        # --check reports what an install WOULD do, so it has to refuse the same
        # release the installer would refuse. Otherwise it advertises an update
        # that can never be applied.
        m, refusal = verified_manifest(m, action, force=args.force)
        if refusal:
            _print_refusal(refusal)
            return 2
        if action == "update":
            print(f"update available: {detail}"
                  + (f" — {m.get('note')}" if m.get("note") else ""))
            return 1
        if action == "current":
            print("Bob's Ledger is up to date.")
        else:
            print(f"{action}: {detail} (use --force to install anyway)")
        return 0
    return 0 if run(prompt=not args.yes, assume_yes=args.yes,
                    force=args.force) != "declined" else 1


if __name__ == "__main__":
    sys.exit(main())
