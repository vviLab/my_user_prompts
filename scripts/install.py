#!/usr/bin/env python3
"""Deploy or verify global agent rules from my_user_prompts.

Default mode writes a regular file atomically to the target path (decoupling
runtime from repository path changes and uncommitted edits) and records a
lightweight sidecar manifest for drift detection.

Usage:
  python3 scripts/install.py [--variant slim|full] [--target ~/.dsh/AGENTS.md]
                             [--mode copy|symlink] [--dry-run] [--force]
                             [--companion PATH ...] [--max-bytes N]
  python3 scripts/install.py --check [--variant slim|full] [--target ~/.dsh/AGENTS.md]
                             [--mode copy|symlink] [--companion PATH ...] [--max-bytes N]

Exit codes:
  0 = success (installed, unchanged, dry-run ok, or check passed)
  1 = drift, size budget, or verification failure
  2 = usage or environment error
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import secrets
import subprocess
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
VARIANTS: dict[str, str] = {
    "slim": "prompts/AGENTS-slim.md",
    "full": "prompts/AGENTS.md",
}
DEFAULT_TARGET = "~/.dsh/AGENTS.md"
MANIFEST_FILENAME = ".my-user-prompts-manifest.json"
SCHEMA_VERSION = 1


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    return sha256_bytes(path.read_bytes())


def resolve_target_path(raw: str) -> Path:
    """Resolve parent directories without dereferencing the target leaf itself."""
    expanded = Path(os.path.expanduser(raw))
    if not expanded.name or expanded.name in {".", ".."}:
        raise ValueError(f"target must be a file path, not a directory: {raw}")
    parent = expanded.parent.resolve()
    return parent / expanded.name


def default_manifest_path(target: Path) -> Path:
    return target.parent / MANIFEST_FILENAME


def git_metadata(repo_root: Path) -> tuple[str, bool]:
    """Return (HEAD commit hash or 'unknown', working tree dirty flag)."""
    try:
        head_proc = subprocess.run(
            ["git", "-C", str(repo_root), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            check=False,
        )
        status_proc = subprocess.run(
            ["git", "-C", str(repo_root), "status", "--porcelain"],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return "unknown", False

    if head_proc.returncode != 0:
        return "unknown", False
    commit = head_proc.stdout.strip() or "unknown"
    dirty = status_proc.returncode == 0 and bool(status_proc.stdout.strip())
    return commit, dirty


def load_manifest(manifest_path: Path) -> tuple[dict | None, str | None]:
    if not manifest_path.exists() and not manifest_path.is_symlink():
        return None, None
    if manifest_path.is_dir():
        return None, f"manifest path is a directory: {manifest_path}"
    try:
        raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return None, f"corrupted manifest ({exc})"
    if not isinstance(raw, dict):
        return None, "corrupted manifest (root is not a JSON object)"
    return raw, None


def check_size_budget(
    src_bytes: int,
    companion_raws: list[str],
    max_bytes: int | None,
) -> tuple[int, list[tuple[Path, int]], list[str]]:
    """Measure source + companion files and check optional max byte budget."""
    companions: list[tuple[Path, int]] = []
    errors: list[str] = []
    total = src_bytes
    for raw in companion_raws:
        cpath = Path(os.path.expanduser(raw)).resolve()
        if not cpath.is_file():
            errors.append(f"companion file not found: {cpath}")
            continue
        csize = cpath.stat().st_size
        companions.append((cpath, csize))
        total += csize
    if max_bytes is not None:
        if max_bytes <= 0:
            errors.append(f"--max-bytes must be positive, got {max_bytes}")
        elif total > max_bytes:
            errors.append(
                f"combined size {total} bytes exceeds limit {max_bytes} bytes"
            )
    return total, companions, errors


def atomic_write_bytes(target: Path, data: bytes, file_mode: int = 0o644) -> None:
    """Atomically write bytes to target, replacing any existing file or symlink."""
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(target.parent),
        prefix=f".{target.name}.",
        suffix=".tmp",
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_path, file_mode)
        os.replace(tmp_path, target)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def atomic_replace_symlink(target: Path, link_dest: Path) -> None:
    """Replace target with a symlink pointing to link_dest."""
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_link = target.parent / f".{target.name}.{os.getpid()}.{secrets.token_hex(6)}.tmp"
    try:
        os.symlink(str(link_dest), tmp_link)
        os.replace(tmp_link, target)
    except OSError:
        try:
            tmp_link.unlink(missing_ok=True)
        except OSError:
            pass
        # Fallback for platforms where os.replace cannot overwrite with a symlink.
        if target.is_symlink() or target.exists():
            target.unlink()
        os.symlink(str(link_dest), target)


def classify_install(
    *,
    mode: str,
    variant: str,
    src_path: Path,
    src_sha: str,
    target: Path,
    manifest: dict | None,
    manifest_err: str | None,
    commit: str,
    dirty: bool,
    force: bool,
) -> tuple[str, list[str], list[str]]:
    """Classify planned action and return (action, notes, blocking_errors)."""
    notes: list[str] = []
    errors: list[str] = []

    if manifest_err:
        if force:
            notes.append(f"ignoring {manifest_err} (--force)")
        else:
            errors.append(f"{manifest_err} (pass --force to overwrite)")
            return "blocked", notes, errors

    if manifest is not None and manifest.get("target") not in (None, str(target)):
        if force:
            notes.append(
                f"overwriting manifest owned by another target ({manifest.get('target')}) (--force)"
            )
        else:
            errors.append(
                f"manifest belongs to another target ({manifest.get('target')}; "
                "pass --manifest <path> or --force)"
            )
            return "blocked", notes, errors

    manifest_matches = (
        manifest is not None
        and manifest.get("target") in (None, str(target))
    )

    if mode == "copy":
        if target.is_symlink():
            old_link = os.readlink(target)
            if not target.exists():
                notes.append(f"replacing dangling symlink (-> {old_link})")
                return "replace-dangling-symlink", notes, errors
            if target.resolve() == src_path.resolve():
                notes.append(f"migrating symlink (-> {old_link}) to regular file")
                return "migrate-symlink", notes, errors
            if (
                manifest_matches
                and manifest.get("mode") == "symlink"
                and manifest.get("symlink_target") == old_link
            ):
                notes.append(f"migrating managed symlink (-> {old_link}) to regular file")
                return "migrate-symlink", notes, errors
            if force:
                notes.append(f"overwriting unmanaged symlink (-> {old_link}) (--force)")
                return "replace-symlink", notes, errors
            errors.append(
                f"unmanaged symlink at {target} -> {old_link} (pass --force to replace)"
            )
            return "blocked", notes, errors

        if not target.exists():
            return "install", notes, errors

        cur_sha = sha256_file(target)
        if manifest_matches and manifest.get("mode") == "copy":
            expected_sha = manifest.get("sha256")
            if cur_sha != expected_sha:
                if force:
                    notes.append("overwriting manually drifted target (--force)")
                    return "overwrite-drifted", notes, errors
                errors.append(
                    f"runtime drift detected at {target} "
                    f"(expected {str(expected_sha)[:12]}, found {cur_sha[:12]}; "
                    "pass --force to overwrite)"
                )
                return "blocked", notes, errors
            if (
                cur_sha == src_sha
                and manifest.get("variant") == variant
                and manifest.get("source_repo") == str(REPO_ROOT)
                and manifest.get("source_commit") == commit
                and manifest.get("source_dirty") == dirty
            ):
                return "unchanged", notes, errors
            if cur_sha == src_sha:
                return "refresh-manifest", notes, errors
            return "update", notes, errors

        if cur_sha == src_sha:
            notes.append("existing file already matches source; adopting into manifest")
            return "adopt", notes, errors
        if force:
            notes.append("overwriting unmanaged regular file (--force)")
            return "overwrite-unmanaged", notes, errors
        errors.append(
            f"unmanaged regular file exists at {target} with different content "
            "(pass --force to overwrite)"
        )
        return "blocked", notes, errors

    # mode == "symlink"
    if target.is_symlink():
        old_link = os.readlink(target)
        if not target.exists():
            notes.append(f"replacing dangling symlink (-> {old_link})")
            return "replace-dangling-symlink", notes, errors
        if old_link == str(src_path):
            if (
                manifest_matches
                and manifest.get("mode") == "symlink"
                and manifest.get("variant") == variant
                and manifest.get("symlink_target") == str(src_path)
                and manifest.get("sha256") == src_sha
                and manifest.get("source_commit") == commit
                and manifest.get("source_dirty") == dirty
            ):
                return "unchanged", notes, errors
            return "refresh-manifest", notes, errors
        if (
            manifest_matches
            and manifest.get("mode") == "symlink"
            and manifest.get("symlink_target") == old_link
        ):
            notes.append(f"updating managed symlink (-> {old_link})")
            return "update-symlink", notes, errors
        if force:
            notes.append(f"overwriting unmanaged symlink (-> {old_link}) (--force)")
            return "replace-symlink", notes, errors
        errors.append(
            f"unmanaged symlink at {target} -> {old_link} (pass --force to replace)"
        )
        return "blocked", notes, errors

    if not target.exists():
        return "install-symlink", notes, errors

    cur_sha = sha256_file(target)
    if (
        manifest_matches
        and manifest.get("mode") == "copy"
        and cur_sha == manifest.get("sha256")
    ):
        notes.append("migrating managed regular file to symlink")
        return "migrate-to-symlink", notes, errors
    if cur_sha == src_sha:
        notes.append("existing file matches source; migrating to symlink")
        return "migrate-to-symlink", notes, errors
    if force:
        notes.append("overwriting existing regular file with symlink (--force)")
        return "replace-with-symlink", notes, errors
    errors.append(
        f"regular file exists at {target} with different content "
        "(pass --force to replace with symlink)"
    )
    return "blocked", notes, errors


def run_check(
    *,
    args: argparse.Namespace,
    target: Path,
    manifest_path: Path,
) -> int:
    manifest, manifest_err = load_manifest(manifest_path)
    errors: list[str] = []

    if manifest_err:
        errors.append(manifest_err)
    elif manifest is None:
        errors.append(f"manifest not found: {manifest_path}")

    mode = args.mode or (manifest.get("mode") if manifest else None) or "copy"
    variant = args.variant or (manifest.get("variant") if manifest else None) or "slim"
    if variant not in VARIANTS:
        print(f"ERROR: unknown variant: {variant}", file=sys.stderr)
        return 2

    src_rel = VARIANTS[variant]
    src_path = (REPO_ROOT / src_rel).resolve()
    if not src_path.is_file():
        print(f"ERROR: source file not found: {src_path}", file=sys.stderr)
        return 2

    src_data = src_path.read_bytes()
    src_sha = sha256_bytes(src_data)
    src_bytes = len(src_data)

    if manifest is not None:
        if manifest.get("target") not in (None, str(target)):
            errors.append(
                f"manifest target mismatch: {manifest.get('target')} != {target}"
            )
        if manifest.get("mode") != mode:
            errors.append(
                f"mode mismatch: manifest has {manifest.get('mode')!r}, expected {mode!r}"
            )
        if args.variant and manifest.get("variant") != args.variant:
            errors.append(
                f"variant mismatch: manifest has {manifest.get('variant')!r}, "
                f"expected {args.variant!r}"
            )

    if mode == "copy":
        if target.is_symlink():
            errors.append(
                f"target is a symlink (-> {os.readlink(target)}), expected regular file"
            )
        elif not target.exists():
            errors.append(f"target file does not exist: {target}")
        elif not target.is_file():
            errors.append(f"target is not a regular file: {target}")
        else:
            cur_sha = sha256_file(target)
            if manifest is not None and manifest.get("sha256") != cur_sha:
                errors.append(
                    f"runtime drift: target sha256 {cur_sha[:12]} != "
                    f"manifest {str(manifest.get('sha256'))[:12]}"
                )
            if cur_sha != src_sha:
                errors.append(
                    f"out of sync with source {src_rel}: target {cur_sha[:12]} != "
                    f"source {src_sha[:12]}"
                )
    else:
        if not target.is_symlink():
            errors.append(f"target is not a symlink: {target}")
        elif not target.exists():
            errors.append(f"dangling symlink at {target} -> {os.readlink(target)}")
        elif target.resolve() != src_path:
            errors.append(
                f"symlink target mismatch: resolves to {target.resolve()}, "
                f"expected {src_path}"
            )
        elif manifest is not None and manifest.get("sha256") != src_sha:
            errors.append(
                f"manifest sha256 stale: {str(manifest.get('sha256'))[:12]} != "
                f"source {src_sha[:12]}"
            )

    total_bytes, companions, size_errors = check_size_budget(
        src_bytes, args.companion, args.max_bytes
    )
    errors.extend(size_errors)

    print(f"Target:   {target}")
    print(f"Manifest: {manifest_path}")
    print(f"Mode:     {mode} | Variant: {variant} ({src_rel})")
    print(f"Source:   sha256={src_sha[:12]} ({src_bytes} bytes)")
    if companions or args.max_bytes is not None:
        comp_desc = ", ".join(f"{p.name}={sz}" for p, sz in companions) or "none"
        limit_desc = f" / limit {args.max_bytes}" if args.max_bytes is not None else ""
        print(f"Size:     {total_bytes} bytes{limit_desc} (companions: {comp_desc})")

    if errors:
        print("CHECK FAILED:", file=sys.stderr)
        for err in errors:
            print(f"  - {err}", file=sys.stderr)
        return 1

    print("CHECK OK: target, manifest, and source are consistent.")
    return 0


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        description="Install or verify global prompt rules from my_user_prompts."
    )
    ap.add_argument(
        "--variant",
        choices=sorted(VARIANTS),
        default=None,
        help="Rule variant to deploy or check (default: slim; auto-detected in --check).",
    )
    ap.add_argument(
        "--target",
        default=DEFAULT_TARGET,
        help=f"Destination rule file path (default: {DEFAULT_TARGET}).",
    )
    ap.add_argument(
        "--manifest",
        default=None,
        help=f"Optional sidecar manifest path (default: <target-dir>/{MANIFEST_FILENAME}).",
    )
    ap.add_argument(
        "--mode",
        choices=("copy", "symlink"),
        default=None,
        help="Install mode: atomic regular file copy (default) or symlink.",
    )
    ap.add_argument(
        "--companion",
        action="append",
        default=[],
        help="Optional companion rule file whose bytes count toward --max-bytes (repeatable).",
    )
    ap.add_argument(
        "--max-bytes",
        type=int,
        default=None,
        help="Optional maximum allowed combined byte size (source + companion files).",
    )
    ap.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview planned changes and checks without modifying files.",
    )
    ap.add_argument(
        "--force",
        action="store_true",
        help="Overwrite drifted or unmanaged target files.",
    )
    ap.add_argument(
        "--check",
        action="store_true",
        help="Verify target, manifest, source consistency, and optional size budget.",
    )
    return ap


def main(argv: list[str] | None = None) -> int:
    ap = build_parser()
    args = ap.parse_args(argv)

    try:
        target = resolve_target_path(args.target)
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    if target.is_dir() and not target.is_symlink():
        print(f"ERROR: target is an existing directory: {target}", file=sys.stderr)
        return 2

    if args.manifest:
        try:
            manifest_path = resolve_target_path(args.manifest)
        except ValueError as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 2
    else:
        manifest_path = default_manifest_path(target)

    if args.check:
        return run_check(args=args, target=target, manifest_path=manifest_path)

    mode = args.mode or "copy"
    variant = args.variant or "slim"
    src_rel = VARIANTS[variant]
    src_path = (REPO_ROOT / src_rel).resolve()
    if not src_path.is_file():
        print(f"ERROR: source file not found: {src_path}", file=sys.stderr)
        return 2

    if target == src_path or (
        not target.is_symlink() and target.exists() and target.samefile(src_path)
    ):
        print(
            f"ERROR: target resolves to source file itself: {target}",
            file=sys.stderr,
        )
        return 2

    src_data = src_path.read_bytes()
    src_sha = sha256_bytes(src_data)
    src_bytes = len(src_data)

    total_bytes, companions, size_errors = check_size_budget(
        src_bytes, args.companion, args.max_bytes
    )
    if size_errors:
        print("FAIL: size budget check failed:", file=sys.stderr)
        for err in size_errors:
            print(f"  - {err}", file=sys.stderr)
        return 1

    manifest, manifest_err = load_manifest(manifest_path)
    commit, dirty = git_metadata(REPO_ROOT)

    action, notes, blocking_errors = classify_install(
        mode=mode,
        variant=variant,
        src_path=src_path,
        src_sha=src_sha,
        target=target,
        manifest=manifest,
        manifest_err=manifest_err,
        commit=commit,
        dirty=dirty,
        force=args.force,
    )

    print(f"Source:   {src_path} ({variant}, sha256={src_sha[:12]}, {src_bytes} bytes)")
    print(f"Target:   {target} (mode={mode})")
    print(f"Manifest: {manifest_path}")
    if companions or args.max_bytes is not None:
        comp_desc = ", ".join(f"{p.name}={sz}" for p, sz in companions) or "none"
        limit_desc = f" / limit {args.max_bytes}" if args.max_bytes is not None else ""
        print(f"Size:     {total_bytes} bytes{limit_desc} (companions: {comp_desc})")
    print(f"Action:   {action}")
    for note in notes:
        print(f"  * {note}")

    if blocking_errors:
        print("FAIL:", file=sys.stderr)
        for err in blocking_errors:
            print(f"  - {err}", file=sys.stderr)
        return 1

    if args.dry_run:
        print("DRY-RUN: no files modified.")
        return 0

    if action != "unchanged":
        if mode == "copy":
            if action not in {"adopt", "refresh-manifest"}:
                atomic_write_bytes(target, src_data, file_mode=0o644)
        else:
            if action != "refresh-manifest":
                atomic_replace_symlink(target, src_path)

        manifest_payload: dict[str, object] = {
            "schema_version": SCHEMA_VERSION,
            "tool": "my-user-prompts",
            "mode": mode,
            "variant": variant,
            "source_repo": str(REPO_ROOT),
            "source_rel": src_rel,
            "source_commit": commit,
            "source_dirty": dirty,
            "target": str(target),
            "sha256": src_sha,
            "bytes": src_bytes,
            "installed_at": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
        }
        if mode == "symlink":
            manifest_payload["symlink_target"] = str(src_path)

        manifest_bytes = (
            json.dumps(manifest_payload, ensure_ascii=False, indent=2) + "\n"
        ).encode("utf-8")
        atomic_write_bytes(manifest_path, manifest_bytes, file_mode=0o644)

    # Post-install self-verification
    if mode == "copy":
        if target.is_symlink() or not target.is_file():
            print("FAIL: post-verify expected regular file at target.", file=sys.stderr)
            return 1
        if sha256_file(target) != src_sha:
            print("FAIL: post-verify sha256 mismatch at target.", file=sys.stderr)
            return 1
    else:
        if not target.is_symlink() or target.resolve() != src_path:
            print("FAIL: post-verify symlink mismatch at target.", file=sys.stderr)
            return 1

    saved_manifest, saved_err = load_manifest(manifest_path)
    if saved_err or not saved_manifest or saved_manifest.get("sha256") != src_sha:
        print("FAIL: post-verify manifest mismatch.", file=sys.stderr)
        return 1

    print(f"OK: {action} verified (sha256={src_sha[:12]}).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
