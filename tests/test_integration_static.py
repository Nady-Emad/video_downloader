"""Checks that need no Qt: translation coverage, settings the wizard writes, and GUI/manager signal wiring."""
import ast
import re
from pathlib import Path

from config.settings import DEFAULTS, Settings
from gui import i18n

ROOT = Path(__file__).resolve().parent.parent


def _tr_literals():
    found = set()
    for folder in ("gui", "core"):
        for path in (ROOT / folder).glob("*.py"):
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if (isinstance(node, ast.Call) and getattr(node.func, "id", "") == "tr" and node.args
                        and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str)):
                    found.add(node.args[0].value)
    return found


def test_every_translatable_string_has_arabic():
    missing = sorted(t for t in _tr_literals() if t not in i18n.AR)
    assert not missing, missing


def test_translation_switching_and_rtl():
    try:
        i18n.set_language("ar")
        assert i18n.is_rtl() and i18n.tr("Settings") == "الإعدادات" and i18n.tr("Unknown text") == "Unknown text"
        i18n.set_language("en")
        assert not i18n.is_rtl() and i18n.tr("Settings") == "Settings"
        i18n.set_language("xx")
        assert i18n.language() == "en"
    finally:
        i18n.set_language("en")


def test_wizard_style_values_pass_validation(tmp_path):
    s = Settings(tmp_path / "s.json")
    values = {"download_dir": str(tmp_path / "dl"), "language": "ar", "theme": "light", "quality_preset": "compatible",
              "default_video_quality": "1080", "compat_mode": True, "first_run_done": True}
    assert s.update(values) == []
    assert Settings(tmp_path / "s.json").get("theme") == "light"
    assert s.update({"theme": "purple"})          # invalid values are rejected, nothing applied
    assert s.get("theme") == "light"


def test_new_setting_defaults_exist():
    for key in ("language", "theme", "clipboard_monitor", "tray_enabled", "close_to_tray", "minimize_to_tray",
                "notifications", "check_updates", "update_url", "first_run_done", "speed_limit_kbps",
                "schedule_enabled", "quality_preset"):
        assert key in DEFAULTS


def test_gui_only_uses_manager_members_that_exist():
    manager = (ROOT / "core" / "download_manager.py").read_text(encoding="utf-8")
    for path in (ROOT / "gui").glob("*.py"):
        for name in set(re.findall(r"self\.manager\.(\w+)", path.read_text(encoding="utf-8"))):
            if name in ("queue", "history", "settings", "ffmpeg", "errors", "paused", "active_count"):
                continue
            assert re.search(rf"(def {name}\b|\b{name}\s*=|\b{name}\s*:)", manager), f"{path.name}: manager.{name}"


def test_main_window_pages_match_sidebar():
    src = (ROOT / "gui" / "main_window.py").read_text(encoding="utf-8")
    labels = re.search(r"PAGES = \[(.*?)\]", src, re.S).group(1)
    assert len(re.findall(r'"[^"]+"', labels)) == 7
    assert "range(7)" in src


def test_app_never_starts_an_installation_wizard():
    """VideoDownloader.exe must open the main window directly; installing is VideoDownloader_Setup.exe's job."""
    import pathlib
    source = (pathlib.Path(__file__).resolve().parent.parent / "main.py").read_text(encoding="utf-8")
    assert "SetupWizard" not in source and ".exec()" not in source.replace("app.exec()", "")


def test_installer_script_is_separate_and_cancel_safe():
    import pathlib
    root = pathlib.Path(__file__).resolve().parent.parent
    iss = (root / "installer" / "VideoDownloader.iss").read_text(encoding="utf-8")
    assert "OutputBaseFilename=VideoDownloader_Setup" in iss and "OutputDir=." in iss
    assert 'Source: "..\\dist\\VideoDownloader\\*"' in iss
    run = iss.split("[Run]")[1].split("[", 1)[0]
    assert "postinstall" in run and "skipifsilent" in run            # runs only after a finished install
    assert "SetupIconFile" in iss and "DefaultDirName={autopf}" in iss


def test_one_click_build_produces_the_installer_too():
    """make_exe.bat used to build only the app, so no Setup.exe ever existed. It must call the installer build,
    and that build must fail loudly when no real installer file is produced."""
    import pathlib
    root = pathlib.Path(__file__).resolve().parent.parent
    make = (root / "make_exe.bat").read_text(encoding="utf-8")
    inst = (root / "tools" / "build_installer.bat").read_text(encoding="utf-8")
    assert "call tools\\build_installer.bat" in make and "installer\\VideoDownloader_Setup.exe" in make
    assert "ISCC" in inst and "winget install --id JRSoftware.InnoSetup" in inst
    assert "was not produced" in inst and "exit /b 1" in inst


def test_build_scripts_clean_robustly_and_avoid_pyinstaller_clean_flag():
    """WinError 32 on build\\...\\xref-VideoDownloader.html: PyInstaller's own --clean could not delete a file that
    Defender/Explorer held. The scripts clean with retries and build into a fresh work folder instead."""
    import pathlib
    root = pathlib.Path(__file__).resolve().parent.parent
    for name in ("make_exe.bat", "build_windows.bat"):
        text = (root / name).read_text(encoding="utf-8")
        assert "tools\\clean_build.bat" in text and "--workpath" in text and "--clean" not in text
    clean = (root / "tools" / "clean_build.bat").read_text(encoding="utf-8")
    assert "taskkill" in clean and "timeout" in clean and "GEQ" in clean


def test_main_has_no_function_level_logging_import_shadowing():
    """Regression: a local `import logging` in main() made line 33 raise UnboundLocalError."""
    import ast, pathlib
    tree = ast.parse((pathlib.Path(__file__).resolve().parents[1] / "main.py").read_text(encoding="utf-8"))
    for fn in [n for n in tree.body if isinstance(n, ast.FunctionDef)]:
        for node in ast.walk(fn):
            if isinstance(node, ast.Import) and any(a.name == "logging" for a in node.names):
                raise AssertionError(f"function {fn.name} re-imports logging")


def test_reanalysis_state_is_reset_after_queueing():
    """Regression: pasting the same link again after a download must be analysed again."""
    import pathlib
    src = (pathlib.Path(__file__).resolve().parents[1] / "gui" / "main_window.py").read_text(encoding="utf-8")
    assert "def reset_downloader_view" in src and "self.reset_downloader_view()" in src
    assert "_analysis_in_flight" in src and "def _analyze_now" in src


def test_window_returns_to_ready_state_after_downloads_finish():
    import pathlib
    src = (pathlib.Path(__file__).resolve().parents[1] / "gui" / "main_window.py").read_text(encoding="utf-8")
    assert "def _submit" in src and "def reset_downloader_view" in src
    # the screen is reset only after the queue accepted the work (failure keeps the analysis for a retry)
    body = src[src.index("def _submit"):src.index("def _queue_urls")]
    assert body.index("self._queue_urls(") < body.index("self.reset_downloader_view()")
    assert "except Exception" in body and "_back_to_ready_state" not in src
    assert "self.analyze_button.clicked.connect(self._analyze_clicked)" in src


def test_window_uses_request_identity_and_task_owned_playlist_panel():
    """The Qt window cannot run here, so its wiring is checked structurally."""
    import pathlib
    src = (pathlib.Path(__file__).resolve().parents[1] / "gui" / "main_window.py").read_text(encoding="utf-8")
    for needle in ("self._gate.begin(url)", "def _from_current_analysis", "quick.request_id = request_id",
                   "worker.request_id = request_id", "self._discard_stale_analysis(text)",
                   "task_id == self._panel_task_id", "def _playlist_tracks", "copy.deepcopy(info)"):
        assert needle in src, needle
    for slot in ("_on_info_ready", "_on_info_failed", "_on_entry_updated", "_on_resolve_progress",
                 "_on_resolve_summary", "_on_quick_preview"):
        body = src.split(f"def {slot}(")[1].split("\n    def ")[0]
        assert "_from_current_analysis()" in body, f"{slot} does not check which analysis the worker belongs to"


def test_analyze_button_forces_a_refresh_and_auto_analysis_is_on_by_default():
    import pathlib
    root = pathlib.Path(__file__).resolve().parents[1]
    src = (root / "gui" / "main_window.py").read_text(encoding="utf-8")
    assert "self._analyze(force=True)" in src and "def _analyze_now(self, force: bool = False)" in src
    assert "self._info_cache.pop(url, None)" in src
    from config.settings import DEFAULTS
    assert DEFAULTS["analyze_on_paste"] is True
