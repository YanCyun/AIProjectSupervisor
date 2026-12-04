import hashlib
import os
import stat
import subprocess
from pathlib import Path

from .policy import PolicyViolation, allow_operation, allow_path, content_check, relative_path

GIT = "/usr/bin/git"
IDENTITY = {
    "GIT_AUTHOR_NAME": "AIProjectSupervisor", "GIT_AUTHOR_EMAIL": "supervisor@localhost",
    "GIT_COMMITTER_NAME": "AIProjectSupervisor", "GIT_COMMITTER_EMAIL": "supervisor@localhost",
}
MEMBER_LIMIT = 256 * 1024
DIFF_LIMIT = 128 * 1024


def git(path: Path, *args: str, ok=(0,)) -> bytes:
    env = {"PATH": "/usr/bin:/bin", "LC_ALL": "C", "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_TERMINAL_PROMPT": "0", **IDENTITY}
    command = [GIT, "--literal-pathspecs", "-c", "core.hooksPath=/dev/null", "-c",
               "core.fsmonitor=false", "-c", "protocol.allow=never", "-c",
               "protocol.file.allow=always", "-C", str(path), *args]
    result = subprocess.run(command, env=env, capture_output=True, timeout=30)
    if result.returncode not in ok:
        raise PolicyViolation(f"git {args[0]} failed ({result.returncode})")
    return result.stdout


def repo_identity(source: Path, baseline: str) -> dict:
    dotgit = source / ".git"
    if source.resolve() != source or dotgit.is_symlink() or not dotgit.is_dir():
        raise PolicyViolation("task source must be a standalone approved repository")
    config = git(source, "config", "--local", "--no-includes", "--name-only", "--list")
    allowed = {
        b"core.repositoryformatversion", b"core.filemode", b"core.bare", b"core.logallrefupdates",
        b"core.ignorecase", b"core.precomposeunicode", b"extensions.objectformat",
        b"user.name", b"user.email",
    }
    if any(key.lower() not in allowed for key in config.splitlines()):
        raise PolicyViolation("source repository has unsupported local Git configuration")
    if git(source, "rev-parse", "--show-toplevel").decode().strip() != str(source):
        raise PolicyViolation("source repository identity mismatch")
    if git(source, "cat-file", "-t", baseline) != b"commit\n":
        raise PolicyViolation("baseline is not a commit")
    # Refuse alternates or replacement references in an approved fixture.
    if any((dotgit / path).exists() for path in ("objects/info/alternates", "info/grafts", "shallow")):
        raise PolicyViolation("source repository uses unsupported Git object indirection")
    if git(source, "for-each-ref", "refs/replace"):
        raise PolicyViolation("source repository uses replace refs")
    info = dotgit.stat()
    return {"path": str(source), "device": info.st_dev, "inode": info.st_ino, "baseline": baseline}


def file_blob(path: Path, rev: str, name: str) -> bytes:
    expression = f"{rev}:{name}"
    size = int(git(path, "cat-file", "-s", expression))
    if size > MEMBER_LIMIT:
        raise PolicyViolation("tree blob exceeds inspection limit")
    return git(path, "cat-file", "blob", expression)


def tree(path: Path, rev: str) -> dict:
    entries = {}
    for entry in git(path, "ls-tree", "-r", "-z", rev).split(b"\0"):
        if entry:
            meta, name = entry.split(b"\t", 1)
            mode, kind, oid = meta.decode().split()
            entries[relative_path(name.decode())] = (mode, kind, oid)
    return entries


def documents(source: Path, baseline: str, global_policy: Path) -> dict:
    docs = {}
    if global_policy.is_file():
        with global_policy.open("rb") as stream:
            data = stream.read(MEMBER_LIMIT + 1)
        if len(data) > MEMBER_LIMIT or content_check(data) != "text":
            raise PolicyViolation("global policy exceeds the inspection limits")
        docs["global"] = data.decode()
    for path, (mode, kind, _) in tree(source, baseline).items():
        if Path(path).name == "AGENTS.md":
            if kind != "blob" or mode not in {"100644", "100755"}:
                raise PolicyViolation("policy documents must be regular files")
            data = file_blob(source, baseline, path)
            if content_check(data) != "text":
                raise PolicyViolation("policy document is not UTF-8 text")
            docs[f"project:{path}"] = data.decode()
    return docs


def assert_worktree(path: Path, repo: Path, expected: str | None = None) -> str:
    if path.resolve() != path or git(path, "rev-parse", "--show-toplevel").decode().strip() != str(path):
        raise PolicyViolation("unexpected worktree path")
    closest = Path(git(path, "rev-parse", "--path-format=absolute", "--git-common-dir").decode().strip())
    if closest != repo / ".git":
        raise PolicyViolation("unexpected worktree repository")
    sha = git(path, "rev-parse", "HEAD").decode().strip()
    if expected is not None and sha != expected:
        raise PolicyViolation("worktree HEAD does not match the candidate")
    return sha


def clean(path: Path) -> bool:
    return not git(path, "status", "--porcelain=v1", "-z", "--untracked-files=all", "--ignored")


def repo_prepare(folder: Path, source: Path, baseline: str) -> Path:
    repo = folder / "repository"
    if not repo.exists():
        repo.mkdir(mode=0o700)
        fmt = "sha256" if len(baseline) == 64 else "sha1"
        git(repo, "init", "--template=", "-q", f"--object-format={fmt}")
        git(repo, "fetch", "--no-tags", "--no-recurse-submodules", str(source), baseline)
        git(repo, "update-ref", "refs/supervisor/baseline", baseline)
    if (
        repo.resolve() != repo or (repo / ".git").is_symlink()
        or git(repo, "rev-parse", "refs/supervisor/baseline").decode().strip() != baseline
    ):
        raise PolicyViolation("managed repository baseline changed")
    return repo


def developer_tree(folder: Path, repo: Path, baseline: str) -> Path:
    path = folder / "developer"
    if not path.exists():
        git(repo, "worktree", "add", "-b", "task-candidate", str(path), baseline)
    assert_worktree(path, repo)
    return path


def reviewer_tree(folder: Path, repo: Path, candidate: str, attempt: int) -> Path:
    path = folder / f"review-{attempt}"
    if not path.exists():
        git(repo, "worktree", "add", "--detach", str(path), candidate)
    assert_worktree(path, repo, candidate)
    if not clean(path):
        raise PolicyViolation("reviewer worktree contains unexpected changes")
    return path


def check_diff(path: Path, baseline: str, spec: dict, candidate: str | None = None) -> list:
    base_tree = tree(path, baseline)
    after_tree = tree(path, candidate) if candidate else {}
    args = [baseline, candidate] if candidate else ["--cached", baseline]
    rows = git(path, "diff", "--name-status", "-z", "--find-renames", *args)
    fields = iter(rows.decode().rstrip("\0").split("\0")) if rows else iter(())
    changes = []
    for status in fields:
        name = next(fields)
        new = next(fields) if status.startswith("R") else name
        operation = {"A": "add", "M": "modify", "D": "delete", "R": "rename", "T": "modify"}.get(status[0])
        if operation is None:
            raise PolicyViolation("unsupported git change")
        allow_operation(operation, spec)
        allow_path(name, spec)
        allow_path(new, spec)
        old_mode = base_tree.get(name, (None,))[0]
        new_mode = None
        kind = None
        if status[0] != "D":
            if candidate:
                new_mode = after_tree[new][0]
                data = file_blob(path, candidate, new)
            else:
                index = git(path, "ls-files", "--stage", "-z", "--", new)
                new_mode = index.split(b" ", 1)[0].decode()
                data = file_blob(path, "", new)
            kind = content_check(data)
        if (old_mode not in {None, "100644", "100755"} or new_mode not in {None, "100644", "100755"}):
            raise PolicyViolation("symlink or submodule changes are unsupported")
        changes.append({"operation": operation, "path": name, "destination": new,
                        "old_mode": old_mode, "new_mode": new_mode, "kind": kind})
    return changes


def edits_apply(path: Path, edits: list, spec: dict, verify_mount) -> None:
    planned = []
    used = set()
    for edit in edits:
        name = edit["path"]
        allow_path(name, spec)
        target = path / name
        if name in used or target.resolve() != target:
            raise PolicyViolation("duplicate path or symlink in edit")
        used.add(name)
        ancestor = target if target.exists() else target.parent
        while not ancestor.exists():
            ancestor = ancestor.parent
        verify_mount(ancestor)
        previous = target.lstat() if target.exists() else None
        if previous is not None and (not stat.S_ISREG(previous.st_mode) or previous.st_nlink != 1):
            raise PolicyViolation("edit target is not an independent regular file")
        data = edit.get("content")
        if data is None:
            if previous is None:
                raise PolicyViolation("cannot delete an absent file")
            allow_operation("delete", spec)
        else:
            if not isinstance(data, str):
                raise PolicyViolation("edits must be UTF-8 text")
            data = data.encode()
            if len(data) > MEMBER_LIMIT or content_check(data) != "text":
                raise PolicyViolation("edit exceeds text limits")
            allow_operation("modify" if previous else "add", spec)
        planned.append((target, data))
    for target, data in planned:
        if data is None:
            target.unlink()
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)


def review_diff(path: Path, base: str, candidate: str) -> tuple[str, str]:
    patch = git(path, "diff", "--no-ext-diff", "--no-textconv", "--no-color", base, candidate)
    if len(patch) > DIFF_LIMIT or content_check(patch) != "text":
        raise PolicyViolation("candidate diff exceeds safe review input limits")
    return patch.decode(), hashlib.sha256(patch).hexdigest()


def worktree_in_use(path: Path) -> bool:
    for proc in Path("/proc").glob("[0-9]*"):
        for member in [proc / "cwd", proc / "root", *(proc / "fd").glob("*")]:
            try:
                target = os.readlink(member)
            except (FileNotFoundError, ProcessLookupError, PermissionError):
                continue
            if target == str(path) or target.startswith(str(path) + "/"):
                return True
    return False
