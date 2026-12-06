from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

from app.config import SettingsStore
from app.ytdlp_manager import YtdlpManager

FAKE_YTDLP_SCRIPT = """#!/usr/bin/env python3
import sys
from pathlib import Path

args = sys.argv[1:]
me = Path(__file__).resolve()

if "--version" in args:
    print("2026.11.01")
    sys.exit(0)

if "--update-to" in args:
    idx = args.index("--update-to")
    channel = args[idx + 1]
    if channel == "nightly@latest":
        me.write_text(me.read_text().replace('print("2026.11.01")', 'print("2026.12.03.230000")'))
        print("Updated yt-dlp to nightly@2026.12.03.230000")
        sys.exit(0)
    elif channel == "stable@latest":
        me.write_text(me.read_text().replace('print("2026.12.03.230000")', 'print("2026.12.01")'))
        print("Updated yt-dlp to stable@2026.12.01")
        sys.exit(0)

sys.exit(1)
"""


@pytest.mark.asyncio
async def test_atomic_updater_and_channel_switch(test_config):
    test_config.ytdlp_seed_path.parent.mkdir(parents=True, exist_ok=True)
    test_config.ytdlp_seed_path.write_text(FAKE_YTDLP_SCRIPT, encoding="utf-8")
    os.chmod(test_config.ytdlp_seed_path, stat.S_IRWXU | stat.S_IRGRP | stat.S_IXGRP)

    store = SettingsStore(test_config.settings_file, "stable")
    events: list[dict] = []

    async def _on_change(status: dict):
        events.append(status)

    mgr = YtdlpManager(test_config, store, on_status_change=_on_change)
    await mgr.initialize()

    assert test_config.ytdlp_bin.is_file()
    assert store.get().ytdlp_version == "2026.11.01"
    assert store.get().ytdlp_channel == "stable"

    # Switch to nightly
    status = await mgr.set_channel_and_update("nightly")
    assert status["ytdlp_channel"] == "nightly"
    assert status["ytdlp_version"] == "2026.12.03.230000"
    assert status["last_update_status"] == "ok"

    # Reload SettingsStore from disk to confirm persistence across restarts
    reloaded = SettingsStore(test_config.settings_file, "stable")
    assert reloaded.get().ytdlp_channel == "nightly"
    assert reloaded.get().ytdlp_version == "2026.12.03.230000"

    # Switch back to stable
    status2 = await mgr.set_channel_and_update("stable")
    assert status2["ytdlp_channel"] == "stable"
    assert status2["ytdlp_version"] == "2026.12.01"
    assert len(events) >= 4

    # Failed channel switch must keep previous channel intact on disk (BUG-10)
    test_config.ytdlp_bin.write_text("#!/usr/bin/env python3\nimport sys\nsys.exit(1)\n", encoding="utf-8")
    os.chmod(test_config.ytdlp_bin, stat.S_IRWXU)
    failed = await mgr.set_channel_and_update("nightly")
    assert failed["last_update_status"] == "error"
    assert failed["ytdlp_channel"] == "stable"
    assert SettingsStore(test_config.settings_file, "stable").get().ytdlp_channel == "stable"


def test_invalid_cron_falls_back(test_config):
    from dataclasses import replace

    bad_cfg = replace(test_config, update_cron="not a cron")
    store = SettingsStore(bad_cfg.settings_file, "stable")
    mgr = YtdlpManager(bad_cfg, store)
    assert mgr.get_status()["update_cron"] == "0 4 * * *"


@pytest.mark.asyncio
async def test_zipapp_precompile_unpacks_and_uses_unpacked_dir(test_config):
    import zipfile

    test_config.ytdlp_seed_path.parent.mkdir(parents=True, exist_ok=True)
    # Build a minimal valid zipapp with shebang + __main__.py
    tmp_zip = test_config.ytdlp_seed_path.with_suffix(".zip")
    with zipfile.ZipFile(tmp_zip, "w") as zf:
        zf.writestr("__main__.py", 'import sys\nif "--version" in sys.argv: print("2026.12.01")\n')
    test_config.ytdlp_seed_path.write_bytes(b"#!/usr/bin/env python3\n" + tmp_zip.read_bytes())
    os.chmod(test_config.ytdlp_seed_path, stat.S_IRWXU | stat.S_IRGRP | stat.S_IXGRP)

    store = SettingsStore(test_config.settings_file, "stable")
    mgr = YtdlpManager(test_config, store)
    await mgr.initialize()

    prefix = mgr.command_prefix()
    assert len(prefix) == 2
    assert "unpacked-" in prefix[1]
    assert (Path(prefix[1]) / "__pycache__").is_dir()
    assert store.get().ytdlp_version == "2026.12.01"
