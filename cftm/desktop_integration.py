"""桌面集成：让任务栏 / Dock 能正确显示应用图标。

GNOME Shell、KDE Plasma 等桌面环境并不直接使用窗口自带的图标，而是通过窗口的
app_id（Wayland）或 WM_CLASS（X11）去查找同名的 .desktop 文件，再从图标主题中加载
其 Icon= 指定的图标。因此当程序没有“安装”到系统里（例如直接 ``python3 main.py``
运行，或使用 PyInstaller 便携包）时，任务栏只能显示默认的齿轮图标。

这里的做法：在非 Flatpak、且系统里没有对应 .desktop 文件时，把
``data/<APP_ID>.svg`` 复制到 ``~/.local/share/icons/hicolor/scalable/apps/``，
并在 ``~/.local/share/applications/`` 生成一份指向当前启动方式的 .desktop 文件。
所有失败都只打印警告，不影响程序运行。
"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
from pathlib import Path

from .config import APP_ICON_FILE, APP_ID, RESOURCE_DATA_DIR

DESKTOP_FILE_NAME = f"{APP_ID}.desktop"
# 写入自动生成的 .desktop 文件中的标记，用来区分用户自己放置的文件（不会覆盖）
GENERATED_MARK = "X-CFTM-Generated=true"


_BUNDLE_ENV_KEYS = (
    "GI_TYPELIB_PATH", "GIO_MODULE_DIR", "GDK_PIXBUF_MODULE_FILE",
    "GTK_DATA_PREFIX", "GTK_EXE_PREFIX", "GTK_PATH",
    "PANGO_LIBDIR", "PANGO_SYSCONFDIR",
)


def host_env_changes() -> dict[str, str | None]:
    """启动外部程序前要改回的环境变量，值为 None 表示删除。

    PyInstaller 把库和 GTK 模块的查找路径指向便携包内部；cloudflared 唤起的浏览器、
    文件管理器若继承它们，会加载到包里的旧库而打不开。
    """
    if not getattr(sys, "frozen", False):
        return {}
    changes: dict[str, str | None] = dict.fromkeys(_BUNDLE_ENV_KEYS)
    changes["LD_LIBRARY_PATH"] = os.environ.get("LD_LIBRARY_PATH_ORIG")
    changes["LD_LIBRARY_PATH_ORIG"] = None
    bundled = os.path.join(sys._MEIPASS, "share")
    dirs = os.environ.get("XDG_DATA_DIRS", "").split(os.pathsep)
    changes["XDG_DATA_DIRS"] = os.pathsep.join(d for d in dirs if d and d != bundled) or None
    return changes


def _xdg_data_home() -> Path:
    value = (os.environ.get("XDG_DATA_HOME") or "").strip()
    path = Path(value) if value else None
    return path if path is not None and path.is_absolute() else Path.home() / ".local" / "share"


def _xdg_data_dirs() -> list[Path]:
    value = os.environ.get("XDG_DATA_DIRS") or "/usr/local/share:/usr/share"
    # 按 XDG 规范忽略空项和相对路径；全部无效时回退默认值
    dirs = [Path(p.strip()) for p in value.split(":") if p and p.strip() and Path(p.strip()).is_absolute()]
    return dirs or [Path("/usr/local/share"), Path("/usr/share")]


def in_flatpak() -> bool:
    return bool(os.environ.get("FLATPAK_ID")) or Path("/.flatpak-info").exists()


def system_desktop_file_exists() -> bool:
    """系统级目录（XDG_DATA_DIRS）里是否已经安装了本应用的 .desktop 文件。"""
    try:
        data_home = _xdg_data_home().resolve()
    except OSError:
        data_home = None
    for d in _xdg_data_dirs():
        try:
            if data_home is not None and d.resolve() == data_home:
                continue
        except OSError:
            pass
        cand = d / "applications" / DESKTOP_FILE_NAME
        if cand.is_file():
            try:
                if GENERATED_MARK in cand.read_text(encoding="utf-8"):
                    continue
            except (OSError, UnicodeError):
                pass
            return True
    return False


def _quote_exec_arg(arg: str) -> str:
    """按 Desktop Entry 规范为 Exec= 中的单个参数加引号。"""
    # 百分号必须先转义为 %%：否则路径里的 % 会被当作 %f/%u 等字段码展开。
    arg = arg.replace("%", "%%")
    if arg and not any(c in arg for c in " \t\n\r\"'\\><~|&;$*?#()`"):
        return arg
    escaped = arg.replace("\\", "\\\\").replace('"', '\\"').replace("`", "\\`").replace("$", "\\$")
    # 规范要求 Exec 里的反斜杠先按引用规则转义一次，.desktop 值本身的字符串转义
    # 还要再来一次，所以最终一个反斜杠要写成四个。
    quoted = escaped.replace("\\", "\\\\")
    # 值层面的控制字符必须写成 \n \r \t，否则字面换行会截断 Exec= 行、可被注入额外键。
    quoted = quoted.replace("\n", "\\n").replace("\r", "\\r").replace("\t", "\\t")
    return '"' + quoted + '"'


def launch_command() -> str:
    """返回当前程序的启动命令，用于 .desktop 文件的 Exec=。"""
    if getattr(sys, "frozen", False):  # PyInstaller 便携包
        return _quote_exec_arg(os.path.abspath(sys.executable))
    # 只认与本 cftm 包同目录的 main.py：当前工作目录或资源目录旁的 main.py 可能是
    # 毫不相干的脚本，写进 Exec= 后从应用菜单启动时执行的就是它。
    main_py = Path(__file__).resolve().parent.parent / "main.py"
    if main_py.is_file():
        return f"{_quote_exec_arg(sys.executable)} {_quote_exec_arg(str(main_py))}"
    # 回退：若找不到 main.py，直接使用 python -m cftm 方式（若包已安装）
    return f"{_quote_exec_arg(sys.executable)} -m cftm"


def _find_template_desktop() -> Path | None:
    """在多个可能位置查找 .desktop 模板文件。"""
    candidates = [
        RESOURCE_DATA_DIR / DESKTOP_FILE_NAME,
        Path(__file__).resolve().parent.parent / "data" / DESKTOP_FILE_NAME,
        Path("/app/share/cftm/data") / DESKTOP_FILE_NAME,
        Path("/app/share/applications") / DESKTOP_FILE_NAME,
        Path("/usr/share/applications") / DESKTOP_FILE_NAME,
    ]
    for cand in candidates:
        if cand.is_file():
            return cand
    return None


def _build_desktop_entry() -> str:
    """以 data/ 里的 .desktop 为模板，替换 Exec= 并补充 StartupWMClass=。"""
    template = _find_template_desktop()
    lines: list[str] = []
    if template and template.is_file():
        try:
            for line in template.read_text(encoding="utf-8").splitlines():
                if line.startswith("[") and line.strip() != "[Desktop Entry]":
                    break
                if line.startswith(("Exec=", "StartupWMClass=", "X-CFTM-Generated=")):
                    continue
                lines.append(line)
        except (OSError, UnicodeError):
            lines.clear()
    if not any(line.strip() == "[Desktop Entry]" for line in lines):
        lines.clear()
    if not lines:
        lines = [
            "[Desktop Entry]",
            "Name=Cloudflared Tunnel Manager",
            "Name[zh_CN]=Cloudflared 隧道管理器",
            f"Icon={APP_ID}",
            "Terminal=false",
            "Type=Application",
            "Categories=Network;RemoteAccess;GTK;GNOME;",
        ]
    lines += [
        f"Exec={launch_command()}",
        f"StartupWMClass={APP_ID}",
        GENERATED_MARK,
    ]
    return "\n".join(lines) + "\n"


def _write_if_changed(path: Path, content: str) -> bool:
    tmp: Path | None = None
    try:
        if path.is_symlink() or (path.exists() and not path.is_file()):
            return False
        if path.is_file():
            try:
                if path.read_text(encoding="utf-8") == content:
                    return False
            except (OSError, UnicodeError):
                pass
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent,
            prefix=f".{path.name}.", suffix=".tmp", delete=False,
        ) as fh:
            tmp = Path(fh.name)
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
            try:
                os.chmod(fh.fileno(), 0o644)
            except OSError:
                pass
        tmp.replace(path)
        return True
    except (OSError, UnicodeError) as exc:
        print(f"[desktop] 写入 {path} 失败: {exc}", file=sys.stderr)
        return False
    finally:
        if tmp is not None:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass


def install_icon() -> bool:
    """把 SVG 图标复制到用户的 hicolor 主题目录。返回是否发生了更新。"""
    if not APP_ICON_FILE.is_file():
        return False
    target = _xdg_data_home() / "icons" / "hicolor" / "scalable" / "apps" / APP_ICON_FILE.name
    if target.is_symlink() or (target.exists() and not target.is_file()):
        return False
    tmp: Path | None = None
    try:
        source_bytes = APP_ICON_FILE.read_bytes()
        if target.is_file():
            try:
                if target.read_bytes() == source_bytes:
                    return False
            except OSError:
                pass
        target.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="wb", dir=target.parent,
            prefix=f".{target.name}.", suffix=".tmp", delete=False,
        ) as fh:
            tmp = Path(fh.name)
            fh.write(source_bytes)
            fh.flush()
            os.fsync(fh.fileno())
            try:
                os.chmod(fh.fileno(), 0o644)
            except OSError:
                pass
        tmp.replace(target)
        # 刷新 hicolor 目录的 mtime，让 GTK / 桌面环境放弃过期的 icon-theme.cache
        try:
            os.utime(target.parents[2], None)
        except OSError:
            pass
        return True
    except OSError as exc:
        print(f"[desktop] 安装图标失败: {exc}", file=sys.stderr)
        return False
    finally:
        if tmp is not None:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass


def install_desktop_file() -> bool:
    """在 ~/.local/share/applications 生成（或更新）.desktop 文件。返回是否发生了更新。"""
    target = _xdg_data_home() / "applications" / DESKTOP_FILE_NAME
    if target.is_symlink():
        return False
    if target.exists():
        try:
            existing = target.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            return False
        # 空文件（例如旧版本非原子写入时崩溃留下的残骸）不可能是用户有意放置的，需要修复
        if existing.strip() and GENERATED_MARK not in existing:
            return False  # 用户手工放置的文件，不要动
    return _write_if_changed(target, _build_desktop_entry())


def ensure_desktop_integration() -> None:
    """在需要时安装图标与 .desktop 文件，让任务栏能显示应用图标。"""
    if sys.platform == "darwin" or os.name == "nt" or in_flatpak():
        return
    if system_desktop_file_exists():
        return  # 已通过软件包等方式安装到系统，桌面环境自己就能找到图标
    changed = install_icon()
    changed = install_desktop_file() or changed
    if changed:
        print("[desktop] 已更新 ~/.local/share 下的应用图标与 .desktop 文件")
