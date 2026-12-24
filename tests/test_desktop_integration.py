"""Desktop entry Exec quoting and installation regressions; no display required."""
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from cftm.desktop_integration import DESKTOP_FILE_NAME, GENERATED_MARK, _quote_exec_arg, host_env_changes, install_desktop_file, install_icon, system_desktop_file_exists


_VALUE_ESCAPES = {"s": " ", "n": "\n", "t": "\t", "r": "\r", "\\": "\\"}


def decode(value):
    """按 Desktop Entry 规范依次还原：值转义、Exec 引号转义、%% -> %，返回单个参数。"""
    assert "\n" not in value and "\r" not in value  # 值里不能有字面换行
    out, chars = [], iter(value)
    for ch in chars:
        out.append(_VALUE_ESCAPES[next(chars)] if ch == "\\" else ch)
    value = "".join(out)
    assert value.startswith('"') and value.endswith('"')
    out, chars = [], iter(value[1:-1])
    for ch in chars:
        out.append(next(chars) if ch == "\\" else ch)
    return "".join(out).replace("%%", "%")


class QuoteExecArgTests(unittest.TestCase):
    def test_plain_path_is_left_alone(self):
        self.assertEqual(_quote_exec_arg("/usr/bin/python3"), "/usr/bin/python3")

    def test_percent_is_doubled(self):
        self.assertEqual(_quote_exec_arg("/p%d"), "/p%%d")

    def test_reserved_characters_round_trip(self):
        for arg in ('/a b/c', '/a\\b', '/q"uote', '/d$ollar', '/b`tick', '/a\\"b',
                    '/a %b/c', '/a\nExec=x', '/a\rb', '/a\tb'):
            with self.subTest(arg=arg):
                self.assertEqual(decode(_quote_exec_arg(arg)), arg)

    def test_install_desktop_file_preserves_custom_and_invalid_utf8_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_home = Path(tmp)
            target = data_home / "applications" / DESKTOP_FILE_NAME
            target.parent.mkdir(parents=True)
            victim = data_home / "victim"
            victim.write_text("keep")
            target.with_name(target.name + ".tmp").symlink_to(victim)
            with patch.dict("os.environ", {"XDG_DATA_HOME": str(data_home)}):
                self.assertTrue(install_desktop_file())
                self.assertIn(GENERATED_MARK, target.read_text(encoding="utf-8"))
                self.assertEqual(victim.read_text(), "keep")

                for raw in (b"\xff\xfe", b"[Desktop Entry]\nExec=custom\n"):
                    target.write_bytes(raw)
                    self.assertFalse(install_desktop_file())
                    self.assertEqual(target.read_bytes(), raw)

                # 空文件（或只有空白）是残骸，应当被重新生成
                for raw in (b"", b" \n\t\n"):
                    target.write_bytes(raw)
                    self.assertTrue(install_desktop_file())
                    self.assertIn(GENERATED_MARK, target.read_text(encoding="utf-8"))

    def test_system_desktop_check_ignores_user_generated_entry_and_installs_icon_safely(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_home = Path(tmp)
            with patch.dict("os.environ", {"XDG_DATA_HOME": str(data_home), "XDG_DATA_DIRS": str(data_home)}):
                self.assertTrue(install_desktop_file())
                self.assertFalse(system_desktop_file_exists())
                self.assertTrue(install_icon())
                self.assertFalse(install_icon())

    def test_xdg_helpers_ignore_relative_paths_and_keep_exec_in_desktop_entry(self):
        from cftm.desktop_integration import _build_desktop_entry, _xdg_data_dirs, _xdg_data_home
        with patch.dict("os.environ", {"XDG_DATA_HOME": "relative/data", "XDG_DATA_DIRS": "rel/one: :rel/two"}):
            self.assertEqual(_xdg_data_home(), Path.home() / ".local" / "share")
            self.assertEqual(_xdg_data_dirs(), [Path("/usr/local/share"), Path("/usr/share")])
        with tempfile.TemporaryDirectory() as tmp:
            tpl = Path(tmp) / DESKTOP_FILE_NAME
            tpl.write_text("[Desktop Entry]\nName=App\n[Desktop Action extra]\nName=Extra\n", encoding="utf-8")
            with patch("cftm.desktop_integration._find_template_desktop", return_value=tpl):
                built = _build_desktop_entry()
            self.assertNotIn("[Desktop Action extra]", built)
            self.assertIn("Exec=", built)

    def test_launch_command_ignores_unrelated_main_py(self):
        # 当前目录 / 资源目录旁的 main.py 与本包无关，不能写进 Exec=
        import cftm.desktop_integration as di
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "main.py").write_text("print('unrelated')\n", encoding="utf-8")
            pkg = root / "site-packages" / "cftm"
            pkg.mkdir(parents=True)
            with patch.object(di, "__file__", str(pkg / "desktop_integration.py")), \
                    patch.object(di, "RESOURCE_DATA_DIR", root / "data"), \
                    patch.object(di.Path, "cwd", return_value=root):
                command = di.launch_command()
            self.assertNotIn(tmp, command)
            self.assertTrue(command.endswith(" -m cftm"))
        own = Path(di.__file__).resolve().parent.parent / "main.py"
        self.assertIn(di._quote_exec_arg(str(own)), di.launch_command())


class HostEnvTests(unittest.TestCase):
    def test_source_run_keeps_the_environment(self):
        with patch.object(sys, "frozen", False, create=True):
            self.assertEqual(host_env_changes(), {})

    def test_portable_bundle_paths_are_not_passed_on(self):
        env = {"LD_LIBRARY_PATH": "/bundle", "LD_LIBRARY_PATH_ORIG": "/host/lib",
               "XDG_DATA_DIRS": "/bundle/share:/usr/share"}
        with patch.object(sys, "frozen", True, create=True), \
                patch.object(sys, "_MEIPASS", "/bundle", create=True), \
                patch.dict(os.environ, env, clear=True):
            changes = host_env_changes()
            del os.environ["LD_LIBRARY_PATH_ORIG"]
            without_original = host_env_changes()
        self.assertEqual(changes["LD_LIBRARY_PATH"], "/host/lib")
        self.assertEqual(changes["XDG_DATA_DIRS"], "/usr/share")
        self.assertIsNone(changes["GIO_MODULE_DIR"])
        self.assertIsNone(without_original["LD_LIBRARY_PATH"])


if __name__ == "__main__":
    unittest.main()
