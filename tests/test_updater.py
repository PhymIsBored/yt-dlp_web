from __future__ import annotations

import io
import zipfile
from dataclasses import replace
from pathlib import Path

import pytest

from app.config import SettingsStore
from app.ytdlp_manager import YtdlpManager

FAKE_YTDLP_BODY = """
import re, sys
from pathlib import Path
args, me = sys.argv[1:], Path(__file__).resolve()
if "--version" in args:
    print("2026.11.01")
    sys.exit(0)
if "--update-to" in args:
    ch = args[args.index("--update-to") + 1]
    ver = {"nightly@latest": "2026.12.03.230000", "stable@latest": "2026.12.01"}.get(ch)
    if ver:
        me.write_text(re.sub(r'print\\("2026\\.[^"]+"\\)', f'print("{ver}")', me.read_text()))
        print(f"Updated yt-dlp to {ch.split('@')[0]}@{ver}")
        sys.exit(0)
sys.exit(1)
"""


@pytest.mark.asyncio
async def test_atomic_updater_and_channel_switch(test_config, write_script):
    write_script(test_config.ytdlp_seed_path, FAKE_YTDLP_BODY, mode=0o750)
    store = SettingsStore(test_config.settings_file, "stable")
    events: list[dict] = []

    async def _on_change(status: dict):
        events.append(status)

    mgr = YtdlpManager(test_config, store, on_status_change=_on_change)
    await mgr.initialize()
    assert test_config.ytdlp_bin.is_file()
    assert store.get().ytdlp_version == "2026.11.01" and store.get().ytdlp_channel == "stable"

    status = await mgr.set_channel_and_update("nightly")
    assert status["ytdlp_channel"] == "nightly" and status["ytdlp_version"] == "2026.12.03.230000"
    assert status["last_update_status"] == "ok"

    reloaded = SettingsStore(test_config.settings_file, "stable").get()
    assert reloaded.ytdlp_channel == "nightly" and reloaded.ytdlp_version == "2026.12.03.230000"

    status2 = await mgr.set_channel_and_update("stable")
    assert status2["ytdlp_channel"] == "stable" and status2["ytdlp_version"] == "2026.12.01"
    assert len(events) >= 4

    write_script(test_config.ytdlp_bin, "import sys\nsys.exit(1)\n")
    failed = await mgr.set_channel_and_update("nightly")
    assert failed["last_update_status"] == "error" and failed["ytdlp_channel"] == "stable"
    assert SettingsStore(test_config.settings_file, "stable").get().ytdlp_channel == "stable"


def test_invalid_cron_falls_back(test_config):
    bad_cfg = replace(test_config, update_cron="not a cron")
    mgr = YtdlpManager(bad_cfg, SettingsStore(bad_cfg.settings_file, "stable"))
    assert mgr.get_status()["update_cron"] == "0 4 * * *"


@pytest.mark.asyncio
async def test_zipapp_precompile_unpacks_and_uses_unpacked_dir(test_config, write_script):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("__main__.py", 'import sys\nif "--version" in sys.argv: print("2026.12.01")\n')
    write_script(test_config.ytdlp_seed_path, buf.getvalue(), mode=0o750)

    store = SettingsStore(test_config.settings_file, "stable")
    mgr = YtdlpManager(test_config, store)
    await mgr.initialize()

    prefix = mgr.command_prefix()
    assert len(prefix) == 2 and "unpacked-" in prefix[1]
    assert (Path(prefix[1]) / "__pycache__").is_dir()
    assert store.get().ytdlp_version == "2026.12.01"
