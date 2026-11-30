"""Offline publication rules for staged blobs, candidate trees, and outgoing commits."""

import argparse
from dataclasses import dataclass
from hashlib import sha256
import json
import os
from pathlib import Path, PurePosixPath
import posixpath
import re
import subprocess
import sys
from urllib.parse import unquote


STATE_FILE = ".git/publication-state.json"
GIT_COMMAND = ("git", "--no-replace-objects", "--no-optional-locks")
RULE_FILES = ("tools/check_git_publication.py", "ci/check-git-publication.sh",
              ".github/workflows/publication.yml",
              ".githooks/pre-commit", ".githooks/pre-push")
EXECUTABLE_HOOKS = frozenset({".githooks/pre-commit", ".githooks/pre-push"})
LOCAL_PREFIXES = (
    "_local/", "continuation/", "archives/source/", "publication-evidence/",
)
PRIVATE_PARTS = frozenset({".codegraph", ".venv", "venv", "__pycache__", ".pytest_cache",
                           "node_modules", "screenshots", "session_logs", ".git"})
PRIVATE_NAMES = frozenset({"project-status.json", "auth.json", "credentials.json",
                           "id_rsa", "id_ed25519", "id_ecdsa", ".netrc", "publication-state.json"})
LOCAL_EXTENSIONS = (".sqlite", ".sqlite3", ".sqlite-wal", ".sqlite-shm", ".db", ".db-wal", ".db-shm",
                    ".pck", ".dmp", ".log", ".pyc", ".pfx", ".p12", ".key", ".ck3")
RULES = (
    ("machine-path", re.compile(
        r"(?i)(?<![/:\w])[a-z]:[\\/](?![\\/]*$)|(?<![/:\w])/(?:home|users|root|mnt|private|volumes)/"
        r"|(?<![\\\w])\\\\[a-z0-9_.-]+\\[a-z0-9_.$-]+|\b[f]ile:/")),
    ("private-session", re.compile(
        r"(?i)\bcodex://(?:threads|review|sessions)/|(?:^|[\"' ])(?:thread[_-]?id|session[_-]?id|"
        r"rollout[_-]?id)[\"']?\s*[:=]\s*[\"']?[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\b")),
    ("credential", re.compile(
        r"-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----|\b(?:gh[pousr]_|github_pat_|glpat-|sk-proj-|"
        r"sk_live_|xox[baprs]-)[A-Za-z0-9_-]{18,}|\b(?:AKIA|ASIA)[A-Z0-9]{16}\b")),
)
LABELED_SECRET = re.compile(
    r"(?i)(?:[\"']|\b)(?:api[_-]?key|password|client[_-]?secret|access[_-]?token|auth[_-]?token)"
    r"[\"']?\s*[:=]\s*[\"']([a-z0-9_./+=-]{12,})[\"']")
MD_LINK = re.compile(r"!?\[[^\]]*\]\(\s*<?([^>\s)]+)|^\s*\[[^\]]+\]:\s*<?([^>\s]+)")
OID = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")
SHA256 = re.compile(r"[0-9a-f]{64}")
MAX_FINDING_ROWS = 30
REVIEW_DECISIONS = ("completed", "withdrawn", "endorsed-ai-review")


class CheckFailure(Exception):
    """A scope or receipt cannot be inspected deterministically."""


@dataclass(frozen=True)
class Entry:
    mode: str
    oid: str


def git(*args):
    result = subprocess.run([*GIT_COMMAND, *args], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            env=os.environ | {"GIT_NO_LAZY_FETCH": "1"}, check=False)
    if result.returncode:
        raise CheckFailure("git-scope-unreadable")
    return result.stdout


def object_id(value):
    if OID.fullmatch(value) is None:
        raise CheckFailure("invalid-object-id")
    return value


def fields(raw):
    return [value for value in raw.split(b"\0") if value]


def index_entries():
    entries = {}
    for item in fields(git("ls-files", "--stage", "--full-name", "-z")):
        descriptor, path = item.split(b"\t", 1)
        mode, oid, stage = descriptor.decode("ascii").split()
        if stage != "0" or path in entries or not int(oid, 16):
            raise CheckFailure("unresolved-index-entry")
        entries[path] = Entry(mode, object_id(oid))
    return entries


def tree_entries(revision):
    tree = object_id(git("rev-parse", "--verify", "--end-of-options", revision + "^{tree}").decode("ascii").strip())
    entries = {}
    for item in fields(git("ls-tree", "-r", "-z", "--full-tree", tree)):
        descriptor, path = item.split(b"\t", 1)
        mode, _, oid = descriptor.decode("ascii").split()
        entries[path] = Entry(mode, object_id(oid))
    return entries


def fingerprint(entries):
    digest = sha256()
    for path, entry in sorted(entries.items()):
        digest.update(entry.mode.encode("ascii") + b" " + entry.oid.encode("ascii") + b"\t" + path + b"\0")
    return digest.hexdigest()


class Blobs:
    def __enter__(self):
        self.child = subprocess.Popen(
            [*GIT_COMMAND, "cat-file", "--batch"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, env=os.environ | {"GIT_NO_LAZY_FETCH": "1"})
        return self

    def __exit__(self, *_):
        self.child.stdin.close()
        self.child.stdout.close()
        self.child.wait()

    def read(self, oid):
        self.child.stdin.write(oid.encode("ascii") + b"\n")
        self.child.stdin.flush()
        header = self.child.stdout.readline().decode("ascii").split()
        if len(header) != 3 or header[:2] != [oid, "blob"]:
            raise CheckFailure("blob-unreadable")
        length = int(header[2])
        data = self.child.stdout.read(length)
        if len(data) != length or self.child.stdout.read(1) != b"\n":
            raise CheckFailure("blob-unreadable")
        return data


def local_only(path):
    lower = path.casefold()
    return (
        lower.startswith(LOCAL_PREFIXES)
        or bool(PRIVATE_PARTS.intersection(PurePosixPath(lower).parts))
        or PurePosixPath(lower).name in PRIVATE_NAMES
        or lower.endswith(LOCAL_EXTENSIONS)
    )


def file_rule(path):
    if local_only(path):
        return "local-only-file"
    name = PurePosixPath(path.casefold()).name
    if (name == ".env" or name.startswith(".env.")) and name not in {".env.example", ".env.sample", ".env.template"}:
        return "private-environment"
    return None


def repo_link(path, href):
    href = unquote(href.split("#", 1)[0]).replace("\\", "/")
    if not href or ":" in href.split("/", 1)[0] or href.startswith("//"):
        return None
    if href.startswith("/"):
        return posixpath.normpath(href.lstrip("/"))
    return posixpath.normpath(posixpath.join(posixpath.dirname(path), href))


def content_findings(data, path):
    if data[:16] == b"SQLite format 3\0":
        return [(1, "local-sqlite-content")]
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        text = data.decode("utf-16", errors="replace")
    elif b"\0" in data:
        return []
    else:
        text = data.decode("utf-8-sig", errors="replace")
    findings = []
    check_links = path.casefold().endswith((".md", ".markdown"))
    for number, line in enumerate(text.splitlines(), 1):
        for rule, pattern in RULES:
            if pattern.search(line):
                findings.append((number, rule))
        secret = LABELED_SECRET.search(line)
        if secret and not any(marker in secret[1].casefold() for marker in ("example", "placeholder", "replace", "dummy")):
            if (number, "credential") not in findings:
                findings.append((number, "credential"))
        if check_links and any(
            matched and (target := repo_link(path, matched)) and file_rule(target)
            for match in MD_LINK.finditer(line) for matched in (match[1] or match[2],)
        ):
            findings.append((number, "published-link-to-local-evidence"))
    return findings


def display_path(path):
    if RULES[1][1].search(path) or RULES[2][1].search(path):
        return "<private-repository-path>"
    return "".join(char if char.isprintable() else f"\\x{ord(char):02x}" for char in path)


class Audit:
    def __init__(self):
        self.findings = []
        self.scanned_entries = 0
        self.cache = {}

    def issue(self, path, line, rule):
        self.findings.append((display_path(path), line, rule))

    def scan(self, paths, entries, blobs):
        for raw_name in sorted(set(paths)):
            if raw_name not in entries:
                continue
            name = raw_name.decode("utf-8", errors="replace")
            entry = entries[raw_name]
            self.scanned_entries += 1
            if name in EXECUTABLE_HOOKS and entry.mode != "100755":
                self.issue(name, 1, "hook-not-executable")
            if rule := file_rule(name):
                self.issue(name, 1, rule)
                continue
            if entry.mode == "160000":
                continue
            key = (entry.oid, posixpath.dirname(name), name.casefold().endswith((".md", ".markdown")))
            if key not in self.cache:
                self.cache[key] = content_findings(blobs.read(entry.oid), name)
            for line, rule in self.cache[key]:
                self.issue(name, line, rule)

    def report(self, mode, candidates, outgoing):
        for path, line, rule in self.findings[:MAX_FINDING_ROWS]:
            print(f"{path}:{line} [{rule}]")
        print(f"{mode} trees={candidates} entries={self.scanned_entries} outgoing_commits={outgoing} "
              f"findings={len(self.findings)} displayed={min(len(self.findings), MAX_FINDING_ROWS)}")
        return int(bool(self.findings))


def private_paths():
    path = Path(git("rev-parse", "--git-path", "publication-state.json").decode().strip())
    directory = path.resolve().parent
    if path.is_symlink():
        raise CheckFailure("private-state-path-not-local")
    return directory / path.name, directory / "publication-evidence"


def load_state(path):
    if not path.is_file():
        return {}
    try:
        result = json.loads(path.read_bytes())
    except (OSError, ValueError):
        return {}
    return result if isinstance(result, dict) and result.get("schema") == 1 else {}


def evidence_matches(record, directory, binding):
    if not isinstance(record, dict):
        return False
    name, digest, locator = (record.get(k) for k in ("file", "sha256", "source"))
    if not all(isinstance(x, str) and x.strip() for x in (name, digest, locator)):
        return False
    if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", name) is None or SHA256.fullmatch(digest) is None:
        return False
    path = directory / name
    try:
        if directory.resolve(strict=True) != directory or path.resolve(strict=True) != path or not path.is_file():
            return False
        raw = path.read_bytes()
        if sha256(raw).hexdigest() != digest:
            return False
        evidence = json.loads(raw)
        return (
            isinstance(evidence, dict) and evidence.get("schema") == 1 and evidence.get("source") == locator
            and all(evidence.get(key) == value for key, value in binding.items())
        )
    except (OSError, ValueError):
        return False


def review_status(audit, state, directory, candidate):
    reviews = state.get("reviews")
    record = reviews.get(candidate) if isinstance(reviews, dict) else None
    if not isinstance(record, dict):
        audit.issue(STATE_FILE, 1, "human-review-unknown")
        return
    if record.get("status") == "pending":
        audit.issue(STATE_FILE, 1, "human-review-pending")
        return
    items = record.get("items")
    if not isinstance(items, list) or not items or any(not isinstance(item, dict) for item in items):
        audit.issue(STATE_FILE, 1, "human-review-unknown")
        return
    if any(item.get("status") == "pending" for item in items):
        audit.issue(STATE_FILE, 1, "human-review-pending")
        return
    if record.get("status") != "settled":
        audit.issue(STATE_FILE, 1, "human-review-unknown")
        return
    names = set()
    for item in items:
        scope = item.get("item")
        decision = item.get("decision")
        if not (
            isinstance(scope, str) and scope.strip() and scope not in names
            and item.get("status") == "settled" and decision in REVIEW_DECISIONS
            and evidence_matches(item.get("humanEvidence"), directory, {
                "candidateTreeSha256": candidate, "reviewItem": scope, "decision": decision,
            })
        ):
            audit.issue(STATE_FILE, 1, "human-review-unknown")
            return
        names.add(scope)


def rule_fingerprint(files):
    digest = sha256()
    for name in RULE_FILES:
        digest.update(name.encode("ascii") + b"\0" + sha256(files[name]).digest())
    return digest.hexdigest()


def candidate_rules(audit, tips, blobs):
    """Check outgoing rules against the checked local gate; remote CI runs after push."""
    rules_hash = rule_fingerprint({name: Path(name).read_bytes() for name in RULE_FILES})
    for tip in tips:
        entries = tree_entries(tip)
        checks = {name: entries.get(name.encode("ascii")) for name in RULE_FILES}
        if any(entry is None or entry.mode not in ("100644", "100755") for entry in checks.values()):
            audit.issue(STATE_FILE, 1, "candidate-ci-rules-missing")
            continue
        if rule_fingerprint({name: blobs.read(entry.oid) for name, entry in checks.items()}) != rules_hash:
            audit.issue(STATE_FILE, 1, "candidate-ci-rules-mismatch")


def outgoing_commits(audit, updates):
    commits = set()
    tags = set()
    tips = set()
    for line in updates:
        _, local, _, remote = line.split()
        object_id(local)
        object_id(remote)
        if not int(local, 16):
            continue
        current = local
        while git("cat-file", "-t", current).strip() == b"tag":
            raw = git("cat-file", "tag", current)
            header, _, message = raw.partition(b"\n\n")
            if current not in tags:
                for number, rule in content_findings(message, ".git/tag-message"):
                    audit.issue(".git/tag-message", number, rule)
                tags.add(current)
            object_row = header.splitlines()[0]
            if not object_row.startswith(b"object "):
                raise CheckFailure("outgoing-tag-unreadable")
            current = object_id(object_row[7:].decode("ascii"))
        commit_tip = object_id(git("rev-parse", "--verify", current + "^{commit}").decode("ascii").strip())
        tips.add(commit_tip)
        old = [remote + "^{commit}"] if int(remote, 16) else []
        command = ["rev-list", commit_tip]
        if old:
            command.extend(("--not", *old))
        commits.update(object_id(commit) for commit in git(*command).decode("ascii").splitlines())
    return sorted(commits), sorted(tips)


def check(args):
    audit = Audit()
    trees = set()
    outgoing = 0
    state_path, evidence_dir = private_paths()
    state = load_state(state_path)
    with Blobs() as blobs:
        if args.mode in ("staged", "audit-index"):
            entries = index_entries()
            candidate = fingerprint(entries)
            trees.add(candidate)
            selected = fields(git("diff", "--cached", "--name-only", "-z", "--no-renames",
                                  "--no-ext-diff", "--no-textconv", "--diff-filter=ACMTUXB"))
            audit.scan(selected, entries, blobs)
            if args.mode == "staged":
                review_status(audit, state, evidence_dir, candidate)
            print(f"candidate_tree_sha256={candidate}")
        elif args.mode == "tree":
            entries = tree_entries(args.revision)
            candidate = fingerprint(entries)
            trees.add(candidate)
            audit.scan(entries, entries, blobs)
            print(f"candidate_tree_sha256={candidate}")
        else:
            updates = [line for line in sys.stdin if line.strip()]
            if any(len(line.split()) != 4 for line in updates):
                raise CheckFailure("outgoing-ref-input-invalid")
            commits, tips = outgoing_commits(audit, updates)
            if tips:
                candidate_rules(audit, tips, blobs)
                for tip in tips:
                    tip_entries = tree_entries(tip)
                    tip_candidate = fingerprint(tip_entries)
                    if tip_candidate not in trees:
                        review_status(audit, state, evidence_dir, tip_candidate)
                        trees.add(tip_candidate)
            outgoing = len(commits)
            for oid in commits:
                entries = tree_entries(oid)
                candidate = fingerprint(entries)
                if candidate not in trees:
                    review_status(audit, state, evidence_dir, candidate)
                    trees.add(candidate)
                selected = fields(git("diff-tree", "--root", "-m", "-r", "--no-commit-id", "--name-only",
                                      "-z", "--no-renames", "--no-ext-diff", "--no-textconv", "--diff-filter=ACMT", oid))
                audit.scan(selected, entries, blobs)
                _, _, message = git("cat-file", "commit", oid).partition(b"\n\n")
                for number, rule in content_findings(message, ".git/commit-message"):
                    audit.issue(".git/commit-message", number, rule)
    return audit.report(args.mode, len(trees), outgoing)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="mode", required=True)
    for mode in ("staged", "audit-index"):
        sub.add_parser(mode)
    tree = sub.add_parser("tree", help="content-only candidate tree check; human review is enforced locally")
    tree.add_argument("revision", nargs="?", default="HEAD")
    outgoing = sub.add_parser("outgoing")
    outgoing.add_argument("remote")
    outgoing.add_argument("url")
    args = parser.parse_args()
    try:
        os.chdir(os.fsdecode(git("rev-parse", "--show-toplevel").rstrip(b"\r\n")))
        result = check(args)
    except CheckFailure as error:
        print(f".git:1 [{error}]")
        return 2
    except (OSError, ValueError, UnicodeError, subprocess.SubprocessError):
        print(".git:1 [inspection-unavailable]")
        return 2
    return result


if __name__ == "__main__":
    raise SystemExit(main())
