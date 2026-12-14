import io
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
