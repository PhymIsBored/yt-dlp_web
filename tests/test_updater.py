import io
import os
import stat
import time
import zipfile
from dataclasses import replace
from pathlib import Path

import pytest

from app.config import SettingsStore
from app.ytdlp_manager import YtdlpManager

FAKE_YTDLP = """
import re, sys
from pathlib import Path
args, me = sys.argv[1:], Path(__file__).resolve()
vers = {"nightly@latest": "2026.12.03.230000", "stable@latest": "2026.12.01"}
if "--version" in args:
    print("2026.11.01")
elif "--update-to" in args and (ch := args[args.index("--update-to") + 1]) in vers:
    me.write_text(re.sub(r'print\\("2026\\.[^"]+"\\)', f'print("{vers[ch]}")', me.read_text()))
    print(f"Updated yt-dlp to {ch.split('@')[0]}@{vers[ch]}")
else:
    sys.exit(1)
"""

@pytest.mark.asyncio
async def test_atomic_updater_and_channel_switch(test_config, write_script):
    write_script(test_config.ytdlp_seed_path, FAKE_YTDLP, mode=0o750)
    store, events = SettingsStore(test_config.settings_file, "stable"), []
    async def _on_change(st):
        events.append(st)
    mgr = YtdlpManager(test_config, store, on_status_change=_on_change)
    await mgr.initialize()
    assert test_config.ytdlp_bin.is_file()
    assert (store.get().ytdlp_version, store.get().ytdlp_channel) == ("2026.11.01", "stable")
    st = await mgr.set_channel_and_update("nightly")
    assert (st["ytdlp_channel"], st["ytdlp_version"], st["last_update_status"]) == (
        "nightly", "2026.12.03.230000", "ok")
    rel = SettingsStore(test_config.settings_file, "stable").get()
    assert (rel.ytdlp_channel, rel.ytdlp_version) == ("nightly", "2026.12.03.230000")
    st2 = await mgr.set_channel_and_update("stable")
    assert (st2["ytdlp_channel"], st2["ytdlp_version"]) == ("stable", "2026.12.01") and len(events) >= 4
    write_script(test_config.ytdlp_bin, "import sys\nsys.exit(1)\n")
    fail = await mgr.set_channel_and_update("nightly")
    assert (fail["last_update_status"], fail["ytdlp_channel"]) == ("error", "stable")
    assert SettingsStore(test_config.settings_file, "stable").get().ytdlp_channel == "stable"

def test_invalid_cron_falls_back(test_config):
    bad_cfg = replace(test_config, update_cron="not a cron")
    assert YtdlpManager(bad_cfg, SettingsStore(bad_cfg.settings_file, "stable")).get_status()[
        "update_cron"] == "0 4 * * *"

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
    assert len(prefix) == 2 and "unpacked-" in prefix[1] and (Path(prefix[1]) / "__pycache__").is_dir()
    assert store.get().ytdlp_version == "2026.12.01"


@pytest.mark.asyncio
async def test_active_unpacked_lease_prevents_pruning_and_cleans_stale_tmp(test_config):
    def _write_zipapp(dest: Path, ver: str) -> None:
        tmp_zip = dest.with_suffix(".zip")
        with zipfile.ZipFile(tmp_zip, "w") as zf:
            zf.writestr("__main__.py", f'import sys\nif "--version" in sys.argv: print("{ver}")\n')
        dest.write_bytes(b"#!/usr/bin/env python3\n" + tmp_zip.read_bytes())
        tmp_zip.unlink()
        os.chmod(dest, stat.S_IRWXU | stat.S_IRGRP | stat.S_IXGRP)

    test_config.ytdlp_seed_path.parent.mkdir(parents=True, exist_ok=True)
    _write_zipapp(test_config.ytdlp_seed_path, "2026.01.01")

    # Seed a stale crashed .unpacked-* temp dir older than 10 minutes
    stale_tmp = test_config.ytdlp_dir / ".unpacked-crashed-12345678"
    stale_tmp.mkdir(parents=True, exist_ok=True)
    old_ts = time.time() - 3600
    os.utime(stale_tmp, (old_ts, old_ts))

    store = SettingsStore(test_config.settings_file, "stable")
    mgr = YtdlpManager(test_config, store)
    await mgr.initialize()
    assert not stale_tmp.exists()

    # Hold a lease on version 1 while two newer versions are unpacked
    with mgr.acquire_command_prefix() as leased_prefix:
        leased_dir = Path(leased_prefix[1])
        assert leased_dir.is_dir()

        for ver in ("2026.02.01", "2026.03.01"):
            _write_zipapp(test_config.ytdlp_bin, ver)
            await mgr._prepare_unpacked(test_config.ytdlp_bin)
            assert leased_dir.is_dir(), "Active leased unpacked dir must not be pruned!"

    # Once lease is released, a subsequent unpack can prune the old unreferenced dir
    _write_zipapp(test_config.ytdlp_bin, "2026.04.01")
    await mgr._prepare_unpacked(test_config.ytdlp_bin)
    assert not leased_dir.exists()
