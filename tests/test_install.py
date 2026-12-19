#!/usr/bin/env python3
"""Unit tests for scripts/install.py using isolated temporary directories."""
from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import install  # noqa: E402


def run_cli(*argv: str) -> tuple[int, str, str]:
    out = io.StringIO()
    err = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = install.main(list(argv))
    return rc, out.getvalue(), err.getvalue()


class InstallScriptTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.slim_src = REPO_ROOT / "prompts" / "AGENTS-slim.md"
        self.full_src = REPO_ROOT / "prompts" / "AGENTS.md"
        self.slim_bytes = self.slim_src.read_bytes()
        self.full_bytes = self.full_src.read_bytes()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_fresh_install_copy_idempotent_and_check(self) -> None:
        target = self.tmp / "dsh" / "AGENTS.md"
        rc, out, err = run_cli("--target", str(target))
        self.assertEqual(rc, 0, err)
        self.assertIn("Action:   install", out)
        self.assertTrue(target.is_file())
        self.assertFalse(target.is_symlink())
        self.assertEqual(target.read_bytes(), self.slim_bytes)

        manifest = target.parent / install.MANIFEST_FILENAME
        self.assertTrue(manifest.is_file())
        data = json.loads(manifest.read_text(encoding="utf-8"))
        self.assertEqual(data["mode"], "copy")
        self.assertEqual(data["variant"], "slim")
        self.assertEqual(data["sha256"], install.sha256_bytes(self.slim_bytes))

        # Second run should be unchanged.
        rc2, out2, err2 = run_cli("--target", str(target))
        self.assertEqual(rc2, 0, err2)
        self.assertIn("Action:   unchanged", out2)

        # --check should pass.
        rc3, out3, err3 = run_cli("--check", "--target", str(target))
        self.assertEqual(rc3, 0, err3)
        self.assertIn("CHECK OK", out3)

    def test_dry_run_makes_no_changes(self) -> None:
        target = self.tmp / "nonexistent" / "AGENTS.md"
        rc, out, err = run_cli("--dry-run", "--target", str(target))
        self.assertEqual(rc, 0, err)
        self.assertIn("DRY-RUN", out)
        self.assertFalse(target.parent.exists())
        self.assertFalse(target.exists())

    def test_replace_dangling_symlink(self) -> None:
        target = self.tmp / "AGENTS.md"
        os.symlink("/nonexistent/20-my_user_prompts/prompts/AGENTS-slim.md", target)
        self.assertTrue(target.is_symlink())
        self.assertFalse(target.exists())

        # --check must fail on dangling symlink before install.
        rc_chk, _, err_chk = run_cli("--check", "--target", str(target))
        self.assertEqual(rc_chk, 1)
        self.assertIn("symlink", err_chk)

        # Install replaces dangling symlink without needing --force.
        rc, out, err = run_cli("--target", str(target))
        self.assertEqual(rc, 0, err)
        self.assertIn("replace-dangling-symlink", out)
        self.assertFalse(target.is_symlink())
        self.assertEqual(target.read_bytes(), self.slim_bytes)

        rc_ok, _, err_ok = run_cli("--check", "--target", str(target))
        self.assertEqual(rc_ok, 0, err_ok)

    def test_migrate_live_symlink_and_switch_variant(self) -> None:
        target = self.tmp / "AGENTS.md"
        os.symlink(str(self.slim_src), target)

        rc, out, err = run_cli("--target", str(target))
        self.assertEqual(rc, 0, err)
        self.assertIn("migrate-symlink", out)
        self.assertFalse(target.is_symlink())
        self.assertEqual(target.read_bytes(), self.slim_bytes)
        self.assertEqual(self.slim_src.read_bytes(), self.slim_bytes)

        # Switching managed copy from slim to full should succeed cleanly.
        rc_full, out_full, err_full = run_cli("--variant", "full", "--target", str(target))
        self.assertEqual(rc_full, 0, err_full)
        self.assertIn("Action:   update", out_full)
        self.assertEqual(target.read_bytes(), self.full_bytes)

        rc_chk, _, err_chk = run_cli("--check", "--variant", "full", "--target", str(target))
        self.assertEqual(rc_chk, 0, err_chk)

        # Checking with wrong variant must fail.
        rc_bad, _, err_bad = run_cli("--check", "--variant", "slim", "--target", str(target))
        self.assertEqual(rc_bad, 1)
        self.assertIn("variant mismatch", err_bad)

    def test_drift_detection_and_force_overwrite(self) -> None:
        target = self.tmp / "AGENTS.md"
        self.assertEqual(run_cli("--target", str(target))[0], 0)

        target.write_text("manually edited rule\n", encoding="utf-8")

        rc_chk, _, err_chk = run_cli("--check", "--target", str(target))
        self.assertEqual(rc_chk, 1)
        self.assertIn("runtime drift", err_chk)

        rc_blk, _, err_blk = run_cli("--target", str(target))
        self.assertEqual(rc_blk, 1)
        self.assertIn("runtime drift detected", err_blk)
        self.assertEqual(target.read_text(encoding="utf-8"), "manually edited rule\n")

        rc_frc, out_frc, err_frc = run_cli("--force", "--target", str(target))
        self.assertEqual(rc_frc, 0, err_frc)
        self.assertIn("overwrite-drifted", out_frc)
        self.assertEqual(target.read_bytes(), self.slim_bytes)

    def test_unmanaged_file_adopt_and_block(self) -> None:
        # Identical content without manifest should adopt cleanly.
        adopt_target = self.tmp / "adopt" / "AGENTS.md"
        adopt_target.parent.mkdir()
        adopt_target.write_bytes(self.slim_bytes)
        rc, out, err = run_cli("--target", str(adopt_target))
        self.assertEqual(rc, 0, err)
        self.assertIn("Action:   adopt", out)
        self.assertTrue((adopt_target.parent / install.MANIFEST_FILENAME).is_file())

        # Different content without manifest should block unless --force.
        custom_target = self.tmp / "custom" / "AGENTS.md"
        custom_target.parent.mkdir()
        custom_target.write_text("custom content\n", encoding="utf-8")
        rc_blk, _, err_blk = run_cli("--target", str(custom_target))
        self.assertEqual(rc_blk, 1)
        self.assertIn("unmanaged regular file", err_blk)

        rc_frc, _, err_frc = run_cli("--force", "--target", str(custom_target))
        self.assertEqual(rc_frc, 0, err_frc)
        self.assertEqual(custom_target.read_bytes(), self.slim_bytes)

    def test_unmanaged_symlink_blocked_until_force(self) -> None:
        other = self.tmp / "other.md"
        other.write_text("unrelated\n", encoding="utf-8")
        target = self.tmp / "AGENTS.md"
        os.symlink(str(other), target)

        rc_blk, _, err_blk = run_cli("--target", str(target))
        self.assertEqual(rc_blk, 1)
        self.assertIn("unmanaged symlink", err_blk)
        self.assertTrue(target.is_symlink())

        rc_frc, _, err_frc = run_cli("--force", "--target", str(target))
        self.assertEqual(rc_frc, 0, err_frc)
        self.assertFalse(target.is_symlink())
        self.assertEqual(target.read_bytes(), self.slim_bytes)
        self.assertEqual(other.read_text(encoding="utf-8"), "unrelated\n")

    def test_companion_and_max_bytes_budget(self) -> None:
        target = self.tmp / "AGENTS.md"
        companion = self.tmp / "GEMINI.md"
        companion.write_text("# wrapper\n", encoding="utf-8")
        combined = len(self.slim_bytes) + companion.stat().st_size

        # Exact limit passes.
        rc_ok, out_ok, err_ok = run_cli(
            "--target", str(target),
            "--companion", str(companion),
            "--max-bytes", str(combined),
        )
        self.assertEqual(rc_ok, 0, err_ok)
        self.assertIn(f"{combined} bytes / limit {combined}", out_ok)

        # Over limit fails before writing.
        target2 = self.tmp / "AGENTS2.md"
        rc_fail, _, err_fail = run_cli(
            "--target", str(target2),
            "--companion", str(companion),
            "--max-bytes", str(combined - 1),
        )
        self.assertEqual(rc_fail, 1)
        self.assertIn("exceeds limit", err_fail)
        self.assertFalse(target2.exists())

        # Missing companion fails in --check.
        rc_miss, _, err_miss = run_cli(
            "--check",
            "--target", str(target),
            "--companion", str(self.tmp / "missing.md"),
            "--max-bytes", "24000",
        )
        self.assertEqual(rc_miss, 1)
        self.assertIn("companion file not found", err_miss)

    def test_symlink_mode_and_migrate_back_to_copy(self) -> None:
        target = self.tmp / "AGENTS.md"
        rc, out, err = run_cli("--mode", "symlink", "--target", str(target))
        self.assertEqual(rc, 0, err)
        self.assertIn("install-symlink", out)
        self.assertTrue(target.is_symlink())
        self.assertEqual(target.resolve(), self.slim_src.resolve())

        # Auto-detected --check passes for symlink mode.
        rc_chk, _, err_chk = run_cli("--check", "--target", str(target))
        self.assertEqual(rc_chk, 0, err_chk)

        # Explicit --mode copy --check fails when target is a symlink.
        rc_wrong, _, err_wrong = run_cli("--check", "--mode", "copy", "--target", str(target))
        self.assertEqual(rc_wrong, 1)
        self.assertIn("mode mismatch", err_wrong)

        # Migrate back to copy mode (also switching variant).
        rc_mig, out_mig, err_mig = run_cli(
            "--mode", "copy", "--variant", "full", "--target", str(target)
        )
        self.assertEqual(rc_mig, 0, err_mig)
        self.assertIn("migrate-symlink", out_mig)
        self.assertFalse(target.is_symlink())
        self.assertEqual(target.read_bytes(), self.full_bytes)

    def test_refuse_directory_and_self_overwrite(self) -> None:
        existing_dir = self.tmp / "a_dir"
        existing_dir.mkdir()
        rc_dir, _, err_dir = run_cli("--target", str(existing_dir))
        self.assertEqual(rc_dir, 2)
        self.assertIn("existing directory", err_dir)

        rc_self, _, err_self = run_cli("--target", str(self.slim_src))
        self.assertEqual(rc_self, 2)
        self.assertIn("source file itself", err_self)

    def test_manifest_conflict_and_corrupted_manifest(self) -> None:
        first = self.tmp / "AGENTS.md"
        second = self.tmp / "CLAUDE.md"
        self.assertEqual(run_cli("--target", str(first))[0], 0)

        # Sharing default manifest in same dir for a second target is blocked.
        rc_blk, _, err_blk = run_cli("--target", str(second))
        self.assertEqual(rc_blk, 1)
        self.assertIn("another target", err_blk)

        # Using explicit --manifest works cleanly.
        custom_manifest = self.tmp / ".claude-manifest.json"
        rc_ok, _, err_ok = run_cli(
            "--target", str(second), "--manifest", str(custom_manifest)
        )
        self.assertEqual(rc_ok, 0, err_ok)

        # Corrupted manifest blocks install and check until --force.
        default_manifest = self.tmp / install.MANIFEST_FILENAME
        default_manifest.write_text("{broken json", encoding="utf-8")
        rc_cor, _, err_cor = run_cli("--target", str(first))
        self.assertEqual(rc_cor, 1)
        self.assertIn("corrupted manifest", err_cor)

        rc_rec, _, err_rec = run_cli("--force", "--target", str(first))
        self.assertEqual(rc_rec, 0, err_rec)


if __name__ == "__main__":
    unittest.main()
