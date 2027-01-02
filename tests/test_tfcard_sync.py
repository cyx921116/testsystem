"""P7 出货 TF 卡清单同步/校验回归（仿真器链路端到端）。

- tfcard_sync：首次全量上传；文件不变重跑全部跳过（幂等）；改一个文件只传那一个；
- 固件 ls 点前缀过滤：仿真器对齐真机（.md5/.VCal 不出现在 ls，但 md5sum 照样可读）；
- tfcard_verify：全量 md5 读回校验，篡改后能查出不一致。
"""
from __future__ import annotations

from pathlib import Path

import pytest

from testsystem.protocols import create_protocol


@pytest.fixture()
def protocol():
    p = create_protocol("carvera", {"transport": "simulator", "timeout_ms": 3000})
    p.connect()
    try:
        yield p
    finally:
        p.close()


def _make_source(tmp_path: Path) -> Path:
    source = tmp_path / "machine_files" / "A1SATC"
    (source / "gcodes").mkdir(parents=True)
    (source / "gcodes" / "a.nc").write_bytes(b"color a\n" * 8)
    (source / "gcodes" / "b.nc").write_bytes(b"color b\n" * 16)
    (source / "config.txt").write_bytes(b"key value\n")
    # 点前缀文件：真机 ls 不可见，但 md5sum 按精确路径可校验（出厂校准数据场景）
    (source / ".VCal").mkdir()
    (source / ".VCal" / "VCalInput.json").write_bytes(b'{"points": 5}\n')
    return source


def test_tfcard_sync_uploads_all_then_skips_idempotent(protocol, tmp_path) -> None:
    source = _make_source(tmp_path)
    first = protocol.execute("tfcard_sync", {"variant": "A1SATC", "source_dir": str(source)})
    assert first["ok"] is True, first["summary"]
    assert first["total"] == 4 and first["uploaded"] == 4 and first["skipped"] == 0 and first["failed"] == 0

    # 文件不变重跑：全部 md5 一致跳过（幂等，复测场景秒过）
    second = protocol.execute("tfcard_sync", {"variant": "A1SATC", "source_dir": str(source)})
    assert second["ok"] is True
    assert second["uploaded"] == 0 and second["skipped"] == second["total"] == 4


def test_tfcard_sync_reuploads_only_changed_file(protocol, tmp_path) -> None:
    source = _make_source(tmp_path)
    protocol.execute("tfcard_sync", {"variant": "A1SATC", "source_dir": str(source)})
    (source / "gcodes" / "b.nc").write_bytes(b"color b2\n" * 20)

    res = protocol.execute("tfcard_sync", {"variant": "A1SATC", "source_dir": str(source)})
    assert res["ok"] is True
    assert res["uploaded"] == 1 and res["skipped"] == res["total"] - 1
    changed = [row for row in res["results"] if row["path"] == "gcodes/b.nc"]
    assert changed and changed[0]["action"] == "uploaded"


def test_tfcard_verify_detects_mismatch(protocol, tmp_path) -> None:
    source = _make_source(tmp_path)
    protocol.execute("tfcard_sync", {"variant": "A1SATC", "source_dir": str(source)})
    ok = protocol.execute("tfcard_verify", {"variant": "A1SATC", "source_dir": str(source)})
    assert ok["ok"] is True and ok["total"] == 4 and not ok["mismatch"]

    # 直接动仿真器卡上的内容（绕过上传），校验要能查出不一致
    sim = protocol._io.device
    target = next((path for path in sim.files if path.endswith("gcodes/a.nc")), None)
    assert target
    sim.files[target] = b"tampered\n"

    bad = protocol.execute("tfcard_verify", {"variant": "A1SATC", "source_dir": str(source)})
    assert bad["ok"] is False
    assert any("a.nc" in item for item in bad["mismatch"])


def test_simulator_ls_hides_dot_entries_like_firmware(protocol) -> None:
    """固件 ls 对点前缀名直接跳过（SimpleShell.cpp:435）：仿真器对齐该行为。"""
    entries = protocol.request("ls /sd", timeout_ms=3000)
    text = entries if isinstance(entries, str) else "\n".join(str(item) for item in entries)
    assert ".VCal" not in text and ".md5" not in text


def test_tfcard_sync_missing_source_dir_fails_clearly(protocol, tmp_path) -> None:
    with pytest.raises(Exception, match="出货 TF 卡源目录"):
        protocol.execute("tfcard_sync", {"variant": "NOPE", "source_dir": str(tmp_path / "absent")})
