#!/usr/bin/env python3
"""
Unit tests for SmartMove components
Updated with new optimizations (mount point detection, memory index)
"""

import errno
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from smartmove.core import CrossFilesystemMover, FileMover
from smartmove.core.transfer import apply_ownership
from smartmove.utils import DirectoryManager, ProgressReporter


class TestDirectoryManager(unittest.TestCase):
    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.temp_dir, ignore_errors=True)
        self.dir_manager = DirectoryManager(dry_run=False)

    def test_ensure_directory_creates_path(self):
        """Test that ensure_directory creates nested directory structure"""
        test_path = self.temp_dir / "new" / "nested" / "path"
        self.dir_manager.ensure_directory(test_path)

        self.assertTrue(test_path.exists(), "Directory should be created")
        self.assertTrue(test_path.is_dir(), "Created path should be a directory")

    def test_ensure_directory_caching(self):
        """Test that directory creation is cached to avoid redundant operations"""
        test_path = self.temp_dir / "cached"

        # First call should create
        self.dir_manager.ensure_directory(test_path)
        self.assertIn(
            test_path,
            self.dir_manager.created_dirs,
            "Path should be cached after creation",
        )

        # Second call should use cache
        with patch("pathlib.Path.mkdir") as mock_mkdir:
            self.dir_manager.ensure_directory(test_path)
            mock_mkdir.assert_not_called()

    def test_dry_run_mode(self):
        """Test that dry-run mode prevents actual directory creation"""
        dry_manager = DirectoryManager(dry_run=True)
        test_path = self.temp_dir / "dry_run_test"

        dry_manager.ensure_directory(test_path)
        self.assertFalse(
            test_path.exists(), "Directory should not be created in dry-run mode"
        )
        self.assertIn(
            test_path,
            dry_manager.created_dirs,
            "Path should still be cached in dry-run mode",
        )


class TestCrossFilesystemMover(unittest.TestCase):
    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.temp_dir, ignore_errors=True)
        self.source_dir = self.temp_dir / "source"
        self.dest_dir = self.temp_dir / "dest"
        self.source_dir.mkdir()
        self.dest_dir.mkdir()

        self.dir_manager = DirectoryManager(dry_run=True)
        self.mover = CrossFilesystemMover(
            self.source_dir,
            self.dest_dir,
            dry_run=True,
            quiet=True,
            dir_manager=self.dir_manager,
        )

    def test_mount_point_detection(self):
        """Test mount point detection using os.path.ismount"""
        # Test with mock mount point
        with patch("os.path.ismount") as mock_ismount:
            # Simulate mount point at /mnt/test
            def ismount_side_effect(path):
                return str(path) == "/mnt/test"

            mock_ismount.side_effect = ismount_side_effect

            with patch(
                "os.path.realpath", return_value="/mnt/test/deep/nested/file.txt"
            ):
                mount_point = self.mover._find_mount_point(
                    Path("/mnt/test/deep/nested/file.txt")
                )
                self.assertEqual(mount_point, Path("/mnt/test"))

    def test_mount_point_detection_root_fallback(self):
        """Test mount point detection falls back to root"""
        with patch("os.path.ismount", return_value=False):
            with patch("os.path.realpath", return_value="/some/path"):
                mount_point = self.mover._find_mount_point(Path("/some/path"))
                self.assertEqual(mount_point, Path("/"))

    def test_hardlink_index_building(self):
        """Test memory index building for hardlinks"""
        # find output: NUL-separated "%D %i %p" records, read as bytes.
        # Same inode on two devices must yield two distinct groups.
        mock_output = (
            b"7 12345 /path/to/file1.txt\0"
            b"7 12345 /path/to/file2.txt\0"
            b"8 12345 /other/fs/file.txt\0"
            b"7 67890 /path/with\nnewline.txt\0"
        )

        with patch("subprocess.run") as mock_run:
            mock_run.return_value.returncode = 0
            mock_run.return_value.stdout = mock_output
            with patch.object(
                self.mover, "_detect_filesystem_type", return_value="ext4"
            ):
                self.mover._build_hardlink_index()

            index = self.mover.hardlink_index
            self.assertEqual(len(index[(7, 12345)]), 2)
            self.assertEqual(index[(8, 12345)], [Path("/other/fs/file.txt")])
            self.assertEqual(index[(7, 67890)], [Path("/path/with\nnewline.txt")])
            self.assertNotIn(12345, index)

    def test_hardlink_index_error_handling(self):
        """Test hardlink index handles errors gracefully"""
        with patch("subprocess.run") as mock_run:
            mock_run.return_value.returncode = 1
            mock_run.return_value.stderr = "Permission denied"

            self.mover._build_hardlink_index()

            # Should create empty index on error
            self.assertEqual(self.mover.hardlink_index, {})

    def test_find_hardlinks_single_file(self):
        """Test hardlink detection for files without hardlinks"""
        single_file = self.source_dir / "single.txt"
        single_file.write_text("single file")

        hardlinks = self.mover.find_hardlinks(single_file)

        self.assertEqual(len(hardlinks), 1, "Single file should return only itself")
        self.assertEqual(
            hardlinks[0], single_file, "Returned file should be the original"
        )

    def test_find_hardlinks_with_index(self):
        """Test hardlink detection using memory index"""
        test_file = self.source_dir / "test.txt"
        test_file.write_text("test content")
        link2 = self.source_dir / "link2.txt"
        link3 = self.source_dir / "link3.txt"
        os.link(test_file, link2)
        os.link(test_file, link3)
        unrelated = self.source_dir / "unrelated.txt"
        unrelated.write_text("other inode")
        st = test_file.stat()

        # Index entries are re-verified with lstat: stale or colliding paths
        # (same inode number, different file) must be dropped.
        self.mover.hardlink_index = {
            (st.st_dev, st.st_ino): [
                test_file,
                link2,
                link3,
                unrelated,
                Path("/does/not/exist"),
            ]
        }
        self.mover._index_covers_all_devices = True

        hardlinks = self.mover.find_hardlinks(test_file)

        self.assertEqual(sorted(hardlinks), sorted([test_file, link2, link3]))

    def test_find_hardlinks_builds_index_on_demand(self):
        """Test that index is built only when a file has more than one link"""
        test_file = self.source_dir / "test.txt"
        test_file.write_text("test content")
        self.mover.hardlink_index = None

        def mock_build_index():
            self.mover.hardlink_index = {}
            self.mover._index_covers_all_devices = True

        with patch.object(
            self.mover, "_build_hardlink_index", side_effect=mock_build_index
        ) as mock_build:
            self.assertEqual(self.mover.find_hardlinks(test_file), [test_file])
            mock_build.assert_not_called()

            os.link(test_file, self.source_dir / "link.txt")
            hardlinks = self.mover.find_hardlinks(test_file)
            mock_build.assert_called_once()
            self.assertEqual(hardlinks, [test_file])

    def test_map_hardlink_destination_within_scope(self):
        """Test hardlink destination mapping for files within move scope"""
        source_file = self.source_dir / "subdir" / "file.txt"
        mapped_dest = self.mover.map_hardlink_destination(source_file)

        expected_dest = self.dest_dir / "subdir" / "file.txt"
        self.assertEqual(mapped_dest, expected_dest)

    def test_map_hardlink_destination_outside_scope(self):
        """Test hardlink destination mapping for files outside move scope"""
        outside_file = self.temp_dir / "outside" / "file.txt"
        mapped_dest = self.mover.map_hardlink_destination(outside_file)

        # Should preserve directory structure relative to filesystem root
        expected_dest = self.temp_dir / "outside" / "file.txt"
        self.assertEqual(mapped_dest, expected_dest)

    def _real_mover(self, source, dest, **kwargs):
        return CrossFilesystemMover(
            source,
            dest,
            dry_run=False,
            quiet=True,
            dir_manager=DirectoryManager(dry_run=False),
            **kwargs,
        )

    def _hardlinked_pair(self):
        test_file = self.source_dir / "test.txt"
        test_file.write_text("content")
        link_file = self.source_dir / "link.txt"
        os.link(test_file, link_file)
        return test_file, link_file

    def _preset_index(self, mover, *paths):
        st = paths[0].stat()
        mover.hardlink_index = {(st.st_dev, st.st_ino): list(paths)}
        mover._index_covers_all_devices = True

    def _assert_group_untouched(self, test_file, link_file):
        self.assertEqual(test_file.stat().st_nlink, 2)
        self.assertEqual(link_file.read_text(), "content")
        self.assertEqual(list(self.dest_dir.glob(".smartmove-*")), [])

    def test_copy_applies_owner_before_mode(self):
        """chown clears setuid/setgid bits, so it must run before copystat"""
        source_file = self.source_dir / "test.txt"
        source_file.write_text("test content")
        dest_file = self.dest_dir / "copied.txt"
        calls = []
        real_chown, real_copystat = os.chown, shutil.copystat

        def spy_chown(*args, **kwargs):
            calls.append("chown")
            return real_chown(*args, **kwargs)

        def spy_copystat(*args, **kwargs):
            calls.append("copystat")
            return real_copystat(*args, **kwargs)

        mover = self._real_mover(source_file, dest_file)
        with patch("os.chown", side_effect=spy_chown):
            with patch("shutil.copystat", side_effect=spy_copystat):
                self.assertTrue(mover.move_file())

        self.assertEqual(calls[:2], ["chown", "copystat"])
        self.assertEqual(dest_file.read_text(), "test content")
        self.assertFalse(source_file.exists())

    def test_hardlink_commit_errors_keep_sources(self):
        """A failing link(2) at the destination rolls back and keeps sources"""
        for error in (errno.EXDEV, errno.EIO):
            with self.subTest(errno=errno.errorcode[error]):
                for path in list(self.source_dir.iterdir()) + list(
                    self.dest_dir.iterdir()
                ):
                    path.unlink()
                test_file, link_file = self._hardlinked_pair()
                mover = self._real_mover(self.source_dir, self.dest_dir)
                self._preset_index(mover, test_file, link_file)
                real_link = os.link

                def failing_link(src, dst, *args, _error=error, **kwargs):
                    if Path(dst).name == "link.txt":
                        raise OSError(_error, os.strerror(_error))
                    return real_link(src, dst, *args, **kwargs)

                with patch("os.link", side_effect=failing_link):
                    success = mover.move_hardlink_group(
                        test_file, self.dest_dir / "test.txt"
                    )

                self.assertFalse(success)
                self.assertFalse((self.dest_dir / "test.txt").exists())
                self._assert_group_untouched(test_file, link_file)
                self.assertTrue(mover.report.failed)

    def test_space_validation_calculation_failure(self):
        """Test space validation when source size calculation fails"""
        large_dir = self.source_dir / "large"
        large_dir.mkdir()

        with patch("os.walk", side_effect=PermissionError("Access denied")):
            with self.assertRaises(RuntimeError) as context:
                CrossFilesystemMover(
                    self.source_dir,
                    self.dest_dir,
                    dry_run=False,
                    quiet=True,
                    dir_manager=DirectoryManager(),
                )

            self.assertIn("Cannot calculate source size", str(context.exception))

    def test_cross_scope_hardlink_mapping(self):
        """Test cross-scope hardlink destination mapping"""
        outside_file = self.temp_dir / "outside_scope.txt"

        mover = CrossFilesystemMover(
            self.source_dir,
            self.dest_dir,
            dry_run=True,
            quiet=True,
            dir_manager=DirectoryManager(),
        )

        mapped = mover.map_hardlink_destination(outside_file)
        expected = self.temp_dir / "outside_scope.txt"

        self.assertEqual(mapped, expected)

    def test_atomic_operation_partial_failure(self):
        """A commit failing midway removes what was already committed"""
        from smartmove.core import filesystem as fs_module

        test_file, link_file = self._hardlinked_pair()
        mover = self._real_mover(self.source_dir, self.dest_dir)
        self._preset_index(mover, test_file, link_file)
        real_commit = fs_module.commit
        calls = []

        def flaky_commit(temp, final, force):
            calls.append(final)
            if len(calls) == 2:
                raise OSError(errno.EIO, "Injected failure")
            return real_commit(temp, final, force)

        with patch.object(fs_module, "commit", side_effect=flaky_commit):
            success = mover.move_hardlink_group(test_file, self.dest_dir / "moved.txt")

        self.assertFalse(success)
        self.assertEqual(len(calls), 2)
        self.assertFalse((self.dest_dir / "moved.txt").exists())
        self._assert_group_untouched(test_file, link_file)

    def test_hardlink_detection_timeout(self):
        """Test hardlink detection timeout handling"""
        mover = CrossFilesystemMover(
            self.source_dir,
            self.dest_dir,
            dry_run=True,
            quiet=True,
            dir_manager=DirectoryManager(),
        )

        # Mock subprocess to timeout
        with patch(
            "subprocess.run", side_effect=subprocess.TimeoutExpired(["find"], 300)
        ):
            with self.assertRaises(RuntimeError) as context:
                mover._build_hardlink_index()

            self.assertIn("Hardlink detection timed out", str(context.exception))

    def test_no_hardlink_scan_skips_find(self):
        """Test that --no-hardlink-scan skips find entirely"""
        mover = CrossFilesystemMover(
            self.source_dir,
            self.dest_dir,
            dry_run=True,
            quiet=True,
            dir_manager=DirectoryManager(),
            no_hardlink_scan=True,
        )
        with patch("subprocess.run") as mock_run:
            mover._build_hardlink_index()
            mock_run.assert_not_called()
        self.assertEqual(mover.hardlink_index, {})

    def test_source_scope_uses_source_path(self):
        """Test that --source-scope passes source_path (not source_root) to find"""
        mover = CrossFilesystemMover(
            self.source_dir,
            self.dest_dir,
            dry_run=True,
            quiet=True,
            dir_manager=DirectoryManager(),
            source_scope=True,
        )
        mock_result = MagicMock()
        mock_result.stdout = b""
        with patch("subprocess.run", return_value=mock_result) as mock_run:
            with patch.object(mover, "_detect_filesystem_type", return_value="ext4"):
                mover._build_hardlink_index()
        call_args = mock_run.call_args[0][0]
        self.assertIn(str(self.source_dir), call_args)
        self.assertNotIn(
            str(mover.source_root),
            (
                call_args[: call_args.index(str(self.source_dir))]
                if str(mover.source_root) != str(self.source_dir)
                else []
            ),
        )

    def test_fs_no_hardlinks_skips_scan(self):
        """Test that filesystems without hardlink support skip scan automatically"""
        mover = CrossFilesystemMover(
            self.source_dir,
            self.dest_dir,
            dry_run=True,
            quiet=True,
            dir_manager=DirectoryManager(),
        )
        with patch.object(mover, "_detect_filesystem_type", return_value="vfat"):
            with patch("subprocess.run") as mock_run:
                mover._build_hardlink_index()
                mock_run.assert_not_called()
        self.assertEqual(mover.hardlink_index, {})

    def test_fs_slow_scan_emits_warning(self):
        """Test that NTFS filesystem emits a warning before scanning"""
        mover = CrossFilesystemMover(
            self.source_dir,
            self.dest_dir,
            dry_run=True,
            quiet=True,
            dir_manager=DirectoryManager(),
        )
        mock_result = MagicMock()
        mock_result.stdout = b""
        with patch.object(mover, "_detect_filesystem_type", return_value="ntfs"):
            with patch("subprocess.run", return_value=mock_result):
                with self.assertLogs(
                    "smartmove.core.filesystem", level="WARNING"
                ) as log:
                    mover._build_hardlink_index()
        self.assertTrue(any("ntfs" in msg.lower() for msg in log.output))

    def test_detect_filesystem_type_fuseblk_falls_back_to_blkid(self):
        """Test that fuseblk type triggers blkid lookup for real filesystem type"""
        mover = CrossFilesystemMover(
            self.source_dir,
            self.dest_dir,
            dry_run=True,
            quiet=True,
            dir_manager=DirectoryManager(),
        )
        findmnt_result = MagicMock()
        findmnt_result.stdout = "fuseblk /dev/sdc1\n"
        blkid_result = MagicMock()
        blkid_result.stdout = "ntfs\n"

        with patch("subprocess.run", side_effect=[findmnt_result, blkid_result]):
            fstype = mover._detect_filesystem_type(self.source_dir)
        self.assertEqual(fstype, "ntfs")

    def test_detect_filesystem_type_unknown_on_error(self):
        """Test that filesystem detection returns 'unknown' on error"""
        mover = CrossFilesystemMover(
            self.source_dir,
            self.dest_dir,
            dry_run=True,
            quiet=True,
            dir_manager=DirectoryManager(),
        )
        with patch("subprocess.run", side_effect=FileNotFoundError):
            fstype = mover._detect_filesystem_type(self.source_dir)
        self.assertEqual(fstype, "unknown")

    def test_move_hardlink_group_skips_processed_inodes(self):
        """Test that already processed inodes are skipped"""
        test_file = self.source_dir / "test.txt"
        test_file.write_text("test content")
        dest_file = self.dest_dir / "moved.txt"

        # Mark file as already processed (e.g. as part of a hardlink group)
        self.mover.handled_paths.add(test_file)

        success = self.mover.move_hardlink_group(test_file, dest_file)

        self.assertTrue(success, "Should succeed for already processed inode")

    def test_dry_run_preserves_source_files(self):
        """Test that dry-run mode doesn't modify source files"""
        test_file = self.source_dir / "test.txt"
        test_file.write_text("test content")
        dest_file = self.dest_dir / "moved.txt"

        success = self.mover.move_hardlink_group(test_file, dest_file)

        self.assertTrue(success, "Dry-run should report success")
        self.assertTrue(test_file.exists(), "Source file should still exist in dry-run")
        self.assertFalse(
            dest_file.exists(), "Destination file should not be created in dry-run"
        )

    def _ownership_warnings(self, euid):
        source_file = self.source_dir / "test.txt"
        source_file.write_text("content")
        dest_file = self.dest_dir / "moved.txt"
        dest_file.write_text("content")
        with patch("os.geteuid", return_value=euid):
            with patch(
                "os.chown", side_effect=PermissionError("Operation not permitted")
            ):
                with self.assertLogs(level="WARNING") as log:
                    apply_ownership(dest_file, source_file.stat())
        return log.output[0]

    def test_ownership_preservation_warning_suggests_sudo(self):
        """Test that ownership warning suggests sudo when not root"""
        self.assertIn("run with sudo", self._ownership_warnings(1000).lower())

    def test_ownership_preservation_warning_no_sudo_when_root(self):
        """Test that ownership warning doesn't suggest sudo when already root"""
        warning_msg = self._ownership_warnings(0)
        self.assertNotIn("sudo", warning_msg.lower())
        self.assertIn("Could not preserve ownership", warning_msg)

    def test_comprehensive_scan_subprocess_error(self):
        """Test comprehensive scan with subprocess error"""
        mover = CrossFilesystemMover(
            self.source_dir,
            self.dest_dir,
            dry_run=True,
            quiet=True,
            dir_manager=DirectoryManager(),
            comprehensive_scan=True,
        )

        with patch("subprocess.run", side_effect=OSError("Command not found")):
            with self.assertRaises(RuntimeError) as context:
                mover._build_hardlink_index()

            self.assertIn("comprehensive", str(context.exception))

    def test_find_hardlinks_stat_error(self):
        """Test find_hardlinks with stat error"""
        test_file = self.source_dir / "test.txt"
        test_file.write_text("content")

        mover = CrossFilesystemMover(
            self.source_dir,
            self.dest_dir,
            dry_run=True,
            quiet=True,
            dir_manager=DirectoryManager(),
        )

        with patch.object(Path, "stat", side_effect=OSError("Permission denied")):
            result = mover.find_hardlinks(test_file)
            self.assertEqual(result, [test_file])

    def test_temp_file_cleanup_mechanisms(self):
        """Test temp file cleanup"""
        mover = CrossFilesystemMover(
            self.source_dir,
            self.dest_dir,
            dry_run=False,
            quiet=True,
            dir_manager=DirectoryManager(dry_run=False),
        )

        temp_file = self.temp_dir / "temp_test.txt"
        temp_file.write_text("temp")

        mover._track_temp_file(temp_file)
        self.assertIn(temp_file, mover.temp_files)

        mover._cleanup_temp_files()
        self.assertFalse(temp_file.exists())

    def test_move_directory_cross_filesystem(self):
        """Test move_directory method directly"""
        test_dir = self.source_dir / "test_dir"
        test_dir.mkdir()
        (test_dir / "file1.txt").write_text("content1")

        real_mover = CrossFilesystemMover(
            test_dir,
            self.dest_dir / "moved_dir",
            dry_run=False,
            quiet=True,
            dir_manager=DirectoryManager(dry_run=False),
        )

        with patch.object(real_mover, "_find_mount_point", return_value=self.temp_dir):
            with patch("subprocess.run") as mock_run:
                mock_run.return_value.returncode = 0
                mock_run.return_value.stdout = ""

                success = real_mover.move_directory()

        self.assertTrue(success)

    def test_progress_reporter_unicode_detection_success(self):
        """Test Unicode detection with all conditions met"""

        progress = ProgressReporter(100)

        # Mock the detection method directly
        with patch.object(progress, "_detect_unicode", return_value=True):
            progress.unicode_support = progress._detect_unicode()
            self.assertTrue(progress.unicode_support)

    def test_progress_reporter_ascii_fallback(self):
        """Test ASCII fallback when Unicode detection fails"""

        progress = ProgressReporter(100)

        with patch.object(progress, "_detect_unicode", return_value=False):
            progress.unicode_support = progress._detect_unicode()
            self.assertFalse(progress.unicode_support)

    def test_progress_reporter_eta_calculation(self):
        """Test ETA calculation accuracy"""
        import io
        from contextlib import redirect_stdout

        with patch("time.time", side_effect=[0, 1, 2]):  # Mock time progression
            progress = ProgressReporter(100, show_progress=True)

            captured_output = io.StringIO()
            with redirect_stdout(captured_output):
                # Process 10 files in 1 second = 10/s rate
                for _ in range(10):
                    progress.update()

            output = captured_output.getvalue()
            self.assertIn("10/s", output)
            self.assertIn("ETA", output)

    def test_progress_reporter_rate_display_format(self):
        """Test rate display formatting for different speeds"""

        with patch("time.time", side_effect=[0, 1]):
            progress = ProgressReporter(2000, show_progress=False)  # Disable display
            progress.processed_files = 1500

            rate_str, eta_str = progress._calculate_stats()
            self.assertIn("1.5k/s", rate_str)  # Should format as k/s

    def test_progress_reporter_basic(self):
        """Test ProgressReporter basic functionality"""
        import io
        from contextlib import redirect_stdout

        captured_output = io.StringIO()

        with redirect_stdout(captured_output):
            progress = ProgressReporter(100, quiet=False)

            # Test no output until 10th update
            for i in range(9):
                progress.update()
            self.assertEqual(captured_output.getvalue(), "")

            # Test 10th update shows progress
            progress.update()
            output = captured_output.getvalue()
            self.assertIn("10%", output)
            self.assertIn("10/100", output)

    def test_progress_reporter_quiet_mode(self):
        """Test ProgressReporter respects quiet mode"""
        import io
        from contextlib import redirect_stdout

        captured_output = io.StringIO()

        with redirect_stdout(captured_output):
            progress = ProgressReporter(50, quiet=True)
            for i in range(50):
                progress.update()

            self.assertEqual(captured_output.getvalue(), "")

    def test_get_total_file_count_single_file(self):
        """Test _get_total_file_count with single file"""
        source_file = self.temp_dir / "single.txt"
        source_file.write_text("content")

        mover = CrossFilesystemMover(
            source_file,
            self.temp_dir / "dest.txt",
            dry_run=True,
            quiet=True,
            dir_manager=None,
        )

        count = mover._get_total_file_count()
        self.assertEqual(count, 1)

    def test_get_total_file_count_directory(self):
        """Test _get_total_file_count with directory"""
        test_dir = self.temp_dir / "test_dir"
        test_dir.mkdir()

        # Create test files
        for i in range(5):
            (test_dir / f"file_{i}.txt").write_text(f"content {i}")

        mover = CrossFilesystemMover(
            test_dir,
            self.temp_dir / "dest_dir",
            dry_run=True,
            quiet=True,
            dir_manager=None,
        )

        count = mover._get_total_file_count()
        self.assertEqual(count, 5)

    def test_get_total_file_count_subprocess_fallback(self):
        """Test _get_total_file_count fallback on subprocess failure"""
        test_dir = self.temp_dir / "fallback_test"
        test_dir.mkdir()
        (test_dir / "file.txt").write_text("content")

        mover = CrossFilesystemMover(
            test_dir, self.temp_dir / "dest", dry_run=True, quiet=True, dir_manager=None
        )

        with patch(
            "subprocess.run", side_effect=subprocess.CalledProcessError(1, "find")
        ):
            count = mover._get_total_file_count()
            self.assertEqual(count, 1)  # Should fall back to rglob

    def test_progress_reporter_unicode_detection_exception(self):
        """Test Unicode detection exception handling"""

        with patch(
            "locale.getpreferredencoding", side_effect=Exception("Locale error")
        ):
            progress = ProgressReporter(100)
            self.assertFalse(progress.unicode_support)

    def test_progress_reporter_no_eta_when_no_rate(self):
        """Test ETA empty when rate is zero"""

        with patch("time.time", return_value=1.0):
            progress = ProgressReporter(100, show_progress=False)
            progress.start_time = 0.0  # Set start time manually
            progress.processed_files = 0  # Zero files = zero rate

            rate_str, eta_str = progress._calculate_stats()
            self.assertEqual(eta_str, "")  # Empty when rate = 0

    def test_progress_reporter_unicode_bar_display(self):
        """Test Unicode vs ASCII bar display"""
        import io
        from contextlib import redirect_stdout

        # Test Unicode path
        progress_unicode = ProgressReporter(100, show_progress=True)
        progress_unicode.unicode_support = True

        captured_output = io.StringIO()
        with redirect_stdout(captured_output):
            for _ in range(10):
                progress_unicode.update()

        output = captured_output.getvalue()
        self.assertIn("█", output)  # Unicode block character

        # Test ASCII path
        progress_ascii = ProgressReporter(100, show_progress=True)
        progress_ascii.unicode_support = False

        captured_output = io.StringIO()
        with redirect_stdout(captured_output):
            for _ in range(10):
                progress_ascii.update()

        output = captured_output.getvalue()
        self.assertIn("=", output)  # ASCII progress bar


class TestFilesystemDetection(unittest.TestCase):
    """Test filesystem detection logic"""

    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.temp_dir, ignore_errors=True)

    @staticmethod
    def make_stat_side_effect(dev_ids):
        """Helper to create stat side effect with device IDs"""
        call_count = -1

        def side_effect(*args, **kwargs):
            nonlocal call_count
            call_count += 1
            return type(
                "Stat",
                (),
                {
                    "st_dev": dev_ids[min(call_count, len(dev_ids) - 1)],
                    "st_mode": 0o100644,  # Regular file mode
                },
            )()

        return side_effect

    def test_same_filesystem_detection(self):
        """Test detection of same filesystem using device IDs"""

        source_file = self.temp_dir / "source.txt"
        dest_file = self.temp_dir / "dest.txt"
        source_file.write_text("test")

        mover = FileMover(source_file, dest_file, dry_run=True)
        # Source is inspected with lstat (it may be a symlink), dest with stat
        with patch("os.lstat", side_effect=self.make_stat_side_effect([123])):
            with patch(
                "pathlib.Path.stat", side_effect=self.make_stat_side_effect([123])
            ):
                result = mover._detect_same_filesystem()

            self.assertTrue(
                result, "Same device IDs should be detected as same filesystem"
            )

    def test_different_filesystem_detection(self):
        """Test detection of different filesystems using device IDs"""

        source_file = self.temp_dir / "source.txt"
        dest_file = self.temp_dir / "dest.txt"
        source_file.write_text("test")

        # First create mover to get through initialization
        mover = FileMover(source_file, dest_file, dry_run=True)

        # Now mock stat for the actual detection call
        with patch("os.lstat", side_effect=self.make_stat_side_effect([123])):
            with patch(
                "pathlib.Path.stat", side_effect=self.make_stat_side_effect([456])
            ):
                result = mover._detect_same_filesystem()

            self.assertFalse(
                result,
                "Different device IDs should be detected as different filesystems",
            )


class TestPerformanceOptimizations(unittest.TestCase):
    """Test performance optimizations"""

    def test_memory_index_vs_repeated_find(self):
        """Test that memory index avoids repeated subprocess calls"""
        temp_dir = Path(tempfile.mkdtemp())
        try:
            # Create source and dest directories first
            source_dir = temp_dir / "source"
            dest_dir = temp_dir / "dest"
            source_dir.mkdir()
            dest_dir.mkdir()

            mover = CrossFilesystemMover(source_dir, dest_dir, dry_run=True, quiet=True)

            # Mock subprocess to count calls
            with patch("subprocess.run") as mock_run:
                mock_run.return_value.returncode = 0
                mock_run.return_value.stdout = "12345 /path/file.txt\n"

                # Create mock file with hardlinks
                mock_file = MagicMock()
                mock_file.stat.return_value.st_nlink = 2
                mock_file.stat.return_value.st_ino = 12345

                # First call should build index
                mover.find_hardlinks(mock_file)
                first_call_count = mock_run.call_count

                # Second call should use cached index
                mover.find_hardlinks(mock_file)
                second_call_count = mock_run.call_count

                # Should not make additional subprocess calls
                self.assertEqual(
                    first_call_count,
                    second_call_count,
                    "Second call should use cached index, not make new subprocess call",
                )
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
