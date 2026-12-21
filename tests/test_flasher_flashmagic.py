from __future__ import annotations

import sys
import time
from pathlib import Path

import pytest

from testsystem.flasher import FlashError, register_firmware
from testsystem.flashers import flashmagic
from testsystem.flashers.flashmagic import FlashMagicFlasher

# fm.exe 成功输出里的关键行（真机实测：逐行 STATUS + 最后的 RESULT: File verified）
FM_OK = (
    "STATUS: Connecting to LPC1768 on COM3 at 57600...\n"
    "STATUS: Using DTR/RTS with 240ms/120ms\n"
    "STATUS: Erasing device...\n"
    "STATUS: Programming 0x00000000...\n"
    "STATUS: Programming 0x00000800...\n"
    "STATUS: Verifying 0x00000800...\n"
    "RESULT: File verified"
)


@pytest.fixture(autouse=True)
def assume_ports_present(monkeypatch):
    """单测关注命令行与工具调用：默认视作串口在位，专门的用例再覆盖。"""
    monkeypatch.setattr(flashmagic, "_port_exists", lambda port: True)


@pytest.fixture()
def firmware_repo(tmp_path, monkeypatch):
    monkeypatch.setenv("TESTSYSTEM_DATA_DIR", str(tmp_path))
    source = tmp_path / "bench_serfix_0x0.hex"
    # 两段数据：0x0000 起 16 字节、0x0800 起 16 字节（进度换算按 0x0–0x810）
    source.write_bytes(
        b":10000000104E0020AD080008AD080008AD080008D4\n"
        b":10080000AABBCCDDEEFF00112233445566778899E8\n"
        b":00000001FF\n"
    )
    register_firmware(source, version="1.0.0")
    return source


@pytest.fixture()
def fm_exe(tmp_path):
    """造一个假的 fm.exe（只需要文件存在，不会真的执行）。"""
    tool = tmp_path / "tools" / "Flash Magic" / "fm.exe"
    tool.parent.mkdir(parents=True)
    tool.write_bytes(b"MZ fake")
    return tool


#: 正常的 LPC1768 向量表：SP=0x10008000、复位向量=0x00002001（Thumb）
VECTOR_TABLE = bytes.fromhex("0080001001200000")


class FakeStream:
    """替身 _run_streaming：回放输出行/心跳，记录命令行与工作目录。

    设备级向量表校验默认内联在主命令里（--read 任务）：主命令跑完时按
    ``vector_table`` 写一个最小的 Intel HEX 结果文件，模拟 fm.exe 的读回产出；
    单独的读回命令（回退路径）也按同样方式写。两类命令分别记在 calls / read_calls。
    """

    def __init__(self, returncode: int = 0, output: str = FM_OK, timed_out: bool = False,
                 heartbeats: tuple[float, ...] = (), vector_table: bytes | None = VECTOR_TABLE,
                 write_vector_on_main: bool = True):
        self.returncode = returncode
        self.output = output
        self.timed_out = timed_out
        self.heartbeats = heartbeats
        self.vector_table = vector_table
        self.write_vector_on_main = write_vector_on_main
        self.calls: list[str] = []
        self.read_calls: list[str] = []
        self.cwds: list[str] = []
        self.timeouts: list[float] = []

    def _write_vector(self, command: str) -> None:
        _, _, raw_path = command.split('--read="', 1)[1].rsplit('"', 1)[0].split(",", 2)
        table = self.vector_table
        data_hex = table.hex().upper() if table else ""
        Path(raw_path).write_text(f":08{0:04X}00{data_hex}00\n:00000001FF\n", encoding="ascii")

    def __call__(self, command: str, timeout_s: float, cwd: str, on_line=None, on_heartbeat=None):
        if "--program=" not in command and "--read=" in command:
            self.read_calls.append(command)
            self._write_vector(command)
            return 0, "RESULT: Read completed", False, 0.05
        self.calls.append(command)
        self.cwds.append(cwd)
        self.timeouts.append(timeout_s)
        if "--read=" in command and self.write_vector_on_main:
            self._write_vector(command)
        for line in self.output.splitlines(keepends=True):
            if on_line:
                on_line(line)
        if on_heartbeat:
            for elapsed in self.heartbeats:
                on_heartbeat(elapsed)
        return self.returncode, self.output, self.timed_out, 0.25


#: 真机写中途丢通讯的 fm.exe 输出：先回显执行到哪一步，再给原因行
FM_COMM_LOSS = (
    "STATUS: Connecting to LPC1768 on COM3 at 57600...\n"
    "STATUS: Programming 0x00059400...\n"
    "ERROR: Executing '--program=\"C:/fw/bench.hex\"'\n"
    "ERROR: Unable to communicate. (transmit/receive)\n"
)


class RetryStream(FakeStream):
    """按次序回放多次尝试的（返回码, 输出）：通讯中断自动重试用。

    调用次数超出回放清单直接报错——防止重试逻辑失控时测试静默通过。
    """

    def __init__(self, attempts: list[tuple[int, str]]):
        super().__init__()
        self.attempts = list(attempts)

    def __call__(self, command: str, timeout_s: float, cwd: str, on_line=None, on_heartbeat=None):
        if "--program=" not in command and "--read=" in command:
            return super().__call__(command, timeout_s, cwd, on_line, on_heartbeat)
        assert self.attempts, "fm.exe 调用次数超出回放清单"
        returncode, output = self.attempts.pop(0)
        self.calls.append(command)
        self.cwds.append(cwd)
        self.timeouts.append(timeout_s)
        if "--read=" in command:
            self._write_vector(command)
        for line in output.splitlines(keepends=True):
            if on_line:
                on_line(line)
        return returncode, output, False, 0.25


def test_command_line_construction(fm_exe):
    """命令行按 Flash Magic CLI 语法拼装：器件/串口/波特率/自动进 ISP/擦除/烧录/校验。

    默认按固件覆盖的扇区擦（--eraseneeded）：烧应用保留引导程序、烧引导程序保留应用；
    通道勾了整片擦除才用 --erasedevice。
    """
    flasher = FlashMagicFlasher({"tool_path": str(fm_exe), "serialport": "COM3"})
    line = flasher._command_line(r"C:\fw dir\bench.hex")
    assert line.startswith(f'"{fm_exe}"')
    assert '--device "LPC1768"' in line
    assert '--serialport "COM3"' in line
    assert "--baudrate 57600" in line  # LPC1768 实测只有 57600 autobaud 可靠
    assert "--hardwareispentry" in line
    assert "--erasedevice" not in line
    assert '--eraseneeded="C:\\fw dir\\bench.hex"' in line
    assert '--program="C:\\fw dir\\bench.hex"' in line  # 含空格路径整段引号包住
    assert line.index("--eraseneeded") < line.index("--program") < line.index("--verify")

    full = flasher._command_line(r"C:\fw\bench.hex", erase=True)
    assert "--erasedevice" in full and "--eraseneeded" not in full


def test_custom_device_baudrate_and_extra_args(fm_exe):
    flasher = FlashMagicFlasher({"tool_path": str(fm_exe), "serialport": "COM7",
                                 "device": "LPC1769", "baudrate": 115200,
                                 "extra_args": "--logfile=\"C:\\log.txt\""})
    line = flasher._command_line(r"C:\fw.hex")
    assert '--device "LPC1769"' in line and "--baudrate 115200" in line
    assert line.endswith('--logfile="C:\\log.txt"')


def test_full_flash_flow(firmware_repo, fm_exe, monkeypatch):
    """一条命令完成擦除 → 烧录 → 校验；输出带 RESULT: File verified 才算已校验。"""
    fake = FakeStream()
    monkeypatch.setattr(flashmagic, "_run_streaming", fake)
    ticks: list[tuple[int, str]] = []
    flasher = FlashMagicFlasher({"tool_path": str(fm_exe), "serialport": "COM3"})
    result = flasher.flash({"firmware": "bench_serfix_0x0.hex", "sn": "SN-FM", "options": {}},
                           on_progress=lambda percent, message: ticks.append((percent, message)))

    assert result["ok"] is True
    assert result["details"]["verified"] is True
    assert len(fake.calls) == 1
    assert "--eraseneeded=" in fake.calls[0] and '--program=' in fake.calls[0]
    # 设备级向量表校验内联在主命令里（--read 任务）：一次 ISP 会话跑完，不再单独跑一轮
    assert '--read="0x0,0x3FF,' in fake.calls[0]
    assert fake.read_calls == []
    assert result["details"]["device_verify"] == "inline"
    # 工作目录设成工具所在目录（fm.exe 从自己的目录加载器件定义）
    assert fake.cwds[0] == str(fm_exe.parent)
    assert result["details"]["device"] == "LPC1768"
    assert result["details"]["serialport"] == "COM3"
    # 烧录后读回 0x0 向量表做设备级校验
    assert result["details"]["bootloader_present"] is True
    # 进度：开始 10%，中间按擦除/烧录/校验地址推进，最后 100%
    percents = [percent for percent, _ in ticks]
    assert percents[0] == 10 and percents[-1] == 100
    assert percents == sorted(percents)  # 只增不减
    labels = " ".join(message for _, message in ticks)
    assert "擦除整片" in labels and "烧录" in labels and "校验" in labels


def test_line_event_parsing():
    assert flashmagic._line_event("STATUS: Erasing device...") == ("erase_device", None, "擦除整片")
    assert flashmagic._line_event("STATUS: Erasing sector 3...") == ("erase_sector", 3, "擦除扇区 3")
    kind, address, label = flashmagic._line_event("STATUS: Programming 0x00008000...")
    assert kind == "program" and address == 0x8000 and label.startswith("烧录")
    kind, address, label = flashmagic._line_event("STATUS: Verifying 0x00008000...")
    assert kind == "verify" and address == 0x8000 and label.startswith("校验")
    assert flashmagic._line_event("RESULT: File verified")[0] == "verified"
    assert flashmagic._line_event("STATUS: Connecting to LPC1768 on COM3...") == ("", None, "")


def test_firmware_block_count(tmp_path):
    """块数按实际覆盖的 512 字节块统计（与地址顺序无关）。"""
    from testsystem.flasher import firmware_block_count

    path = tmp_path / "fw.hex"
    path.write_text(
        ":100000000102030405060708090A0B0C0D0E0F1000\n"
        ":10080000112233445566778899AABBCCDDEEFF0000\n"
        ":00000001FF\n",
        encoding="ascii",
    )
    assert firmware_block_count(path) == 2  # 0x0 与 0x800 各一块
    binary = tmp_path / "fw.bin"
    binary.write_bytes(b"\x00" * 1024)
    assert firmware_block_count(binary) == 2


def test_progress_uses_block_count_not_address_order(firmware_repo, fm_exe, monkeypatch):
    """fm.exe 从高地址往低地址烧时，进度应随已完成块数推进，而不是一开始就跳到 90%。"""
    output = (
        "STATUS: Programming 0x00000800...\n"
        "STATUS: Programming 0x00000000...\n"
        "STATUS: Verifying 0x00000800...\n"
        "STATUS: Verifying 0x00000000...\n"
        "RESULT: File verified\n"
    )
    fake = FakeStream(output=output)
    monkeypatch.setattr(flashmagic, "_run_streaming", fake)
    ticks: list[tuple[int, str]] = []
    flasher = FlashMagicFlasher({"tool_path": str(fm_exe), "serialport": "COM3"})
    flasher.flash({"firmware": "bench_serfix_0x0.hex", "sn": "", "options": {}},
                  on_progress=lambda percent, message: ticks.append((percent, message)))
    program_ticks = [percent for percent, message in ticks if message.startswith("Flash Magic：烧录")]
    assert program_ticks and program_ticks[0] < 60  # 旧算法对 0x800 会直接算成 ~84%
    assert program_ticks == sorted(program_ticks)


def test_firmware_extent(tmp_path):
    hex_file = tmp_path / "fw.hex"
    hex_file.write_text(
        ":0400000001020304F2\n"
        ":0400100005060708DE\n"
        ":00000001FF\n",
        encoding="ascii",
    )
    assert flashmagic._firmware_extent(hex_file) == (0, 0x14)
    bin_file = tmp_path / "fw.bin"
    bin_file.write_bytes(b"\x00" * 16)
    assert flashmagic._firmware_extent(bin_file) is None


def test_erase_heartbeat_creeps_progress(firmware_repo, fm_exe, monkeypatch):
    """擦除整片没有细分输出：心跳按时间推进进度并显示“已 N 秒”，界面不像卡死。"""
    def fake_stream(command, timeout_s, cwd, on_line=None, on_heartbeat=None):
        if on_line:
            on_line("STATUS: Erasing device...\n")
        if on_heartbeat:  # 擦除过程中 fm.exe 长时间不出新行：靠心跳更新
            on_heartbeat(10.0)
            on_heartbeat(60.0)
        if on_line:
            on_line("RESULT: File verified\n")
        return 0, "STATUS: Erasing device...\nRESULT: File verified", False, 65.0

    monkeypatch.setattr(flashmagic, "_run_streaming", fake_stream)
    ticks: list[tuple[int, str]] = []
    # 这个用例只测擦除心跳：读回校验用不着，关掉避免额外命令
    flasher = FlashMagicFlasher({"tool_path": str(fm_exe), "serialport": "COM3", "verify_device": False})
    flasher.flash({"firmware": "bench_serfix_0x0.hex", "sn": "", "options": {}},
                  on_progress=lambda percent, message: ticks.append((percent, message)))
    messages = " ".join(message for _, message in ticks)
    assert "已 60 秒" in messages
    erase_ticks = [percent for percent, message in ticks if "擦除整片" in message]
    assert erase_ticks and max(erase_ticks) > 12  # 心跳把擦除阶段从 12% 往前推


def _write_hex(path: Path, records: list[tuple[int, bytes]]) -> None:
    """写一个最小 Intel HEX（校验和随便填，地址解析不校验内容）。"""
    lines = [f":10{offset:04X}00{payload.hex().upper()}00" for offset, payload in records]
    lines.append(":00000001FF")
    path.write_bytes(("\n".join(lines) + "\n").encode("ascii"))


def _register_hex(tmp_path, name: str, offset: int, version: str = "1.0.0") -> Path:
    path = tmp_path / name
    _write_hex(path, [(offset, bytes(range(16)))])
    register_firmware(path, version=version)
    return path


def test_classify_firmware_roles(tmp_path):
    """按 Intel HEX 地址范围区分：bootloader（0x0 起 ≤16KB）/ 应用（≥0x4000）/ 整片 / bin。"""
    boot = tmp_path / "boot.hex"
    _write_hex(boot, [(0x0, bytes(16))])
    app = tmp_path / "app.hex"
    _write_hex(app, [(0x4000, bytes(16))])
    combined = tmp_path / "all.hex"
    _write_hex(combined, [(0x0, bytes(16)), (0x4000, bytes(16))])
    binary = tmp_path / "app.bin"
    binary.write_bytes(bytes(16))

    assert flashmagic._classify_firmware(boot, 0x4000)[0] == "bootloader"
    assert flashmagic._classify_firmware(app, 0x4000)[0] == "application"
    assert flashmagic._classify_firmware(combined, 0x4000)[0] == "combined"
    assert flashmagic._classify_firmware(binary, 0x4000)[0] == "unknown"


def test_flash_application_defaults_to_sector_erase(firmware_repo, tmp_path, fm_exe, monkeypatch):
    """单独烧应用程序：默认按扇区擦（保留引导程序），消息里说明擦除方式。"""
    _register_hex(tmp_path, "lpc1768_app.hex", 0x4000)
    fake = FakeStream()
    monkeypatch.setattr(flashmagic, "_run_streaming", fake)
    flasher = FlashMagicFlasher({"tool_path": str(fm_exe), "serialport": "COM3"})
    result = flasher.flash({"firmware": "lpc1768_app.hex", "sn": "", "options": {}})
    assert result["details"]["erase"] == "needed"
    assert "--erasedevice" not in fake.calls[0]
    assert "--eraseneeded=" in fake.calls[0]
    assert result["details"]["main_role"] == "application"
    assert "按扇区擦除" in result["message"]


def test_flash_bootloader_also_preserves_application(firmware_repo, tmp_path, fm_exe, monkeypatch):
    """单独烧引导程序：同样按扇区擦，不清掉已有应用程序。"""
    boot = tmp_path / "A1S_bootloader.hex"
    _write_hex(boot, [(0x0, bytes(16))])
    register_firmware(boot, version="1.0.0")
    fake = FakeStream()
    monkeypatch.setattr(flashmagic, "_run_streaming", fake)
    flasher = FlashMagicFlasher({"tool_path": str(fm_exe), "serialport": "COM3"})
    result = flasher.flash({"firmware": "A1S_bootloader.hex", "sn": "", "options": {}})
    assert result["details"]["main_role"] == "bootloader"
    assert "--erasedevice" not in fake.calls[0]
    assert "--eraseneeded=" in fake.calls[0]
    assert "引导程序" in result["message"]


def test_flash_full_erase_channel_option(firmware_repo, tmp_path, fm_exe, monkeypatch):
    """通道勾选「整片擦除」：--erasedevice（会清空引导程序+应用，需按顺序分别烧）。"""
    _register_hex(tmp_path, "lpc1768_app.hex", 0x4000)
    fake = FakeStream()
    monkeypatch.setattr(flashmagic, "_run_streaming", fake)
    flasher = FlashMagicFlasher({"tool_path": str(fm_exe), "serialport": "COM3", "full_erase": True})
    result = flasher.flash({"firmware": "lpc1768_app.hex", "sn": "", "options": {}})
    assert result["details"]["erase"] == "device"
    assert "--erasedevice" in fake.calls[0]
    assert "--eraseneeded" not in fake.calls[0]


def test_missing_success_token_fails(firmware_repo, fm_exe, monkeypatch):
    """退出码 0 但输出没有 File verified（比如烧了没校验）按失败处理，不静默声称成功。"""
    fake = FakeStream(returncode=0, output="RESULT: 2 operations OK")
    monkeypatch.setattr(flashmagic, "_run_streaming", fake)
    flasher = FlashMagicFlasher({"tool_path": str(fm_exe), "serialport": "COM3"})
    with pytest.raises(FlashError, match="返回码 0"):
        flasher.flash({"firmware": "bench_serfix_0x0.hex", "sn": "", "options": {}})


def test_verify_disabled_skips_file_readback(firmware_repo, fm_exe, monkeypatch):
    """verify=false：命令行没有回读任务（省 57600 波特率下约一半时间），结果如实标记未校验。"""
    # 没有 --verify 任务时 fm.exe 不会打 RESULT: File verified
    output = "STATUS: Programming 0x00000000...\nRESULT: Programmed OK"
    fake = FakeStream(output=output)
    monkeypatch.setattr(flashmagic, "_run_streaming", fake)
    flasher = FlashMagicFlasher({"tool_path": str(fm_exe), "serialport": "COM3"})
    result = flasher.flash({"firmware": "bench_serfix_0x0.hex", "sn": "", "options": {"verify": False}})
    assert "--verify=" not in fake.calls[0]
    assert result["ok"] is True
    assert result["details"]["verified"] is False
    assert result["details"]["verify_task"] is False
    assert "未校验" in result["message"]


def test_verify_disabled_error_output_fails(firmware_repo, fm_exe, monkeypatch):
    """verify=false 时成功判定看返回码与 ERROR 行：工具报错照样判失败。"""
    fake = FakeStream(returncode=1, output="ERROR: Operation Failed.  Failed to autobaud - step 1.")
    monkeypatch.setattr(flashmagic, "_run_streaming", fake)
    flasher = FlashMagicFlasher({"tool_path": str(fm_exe), "serialport": "COM3"})
    with pytest.raises(FlashError, match="返回码 1"):
        flasher.flash({"firmware": "bench_serfix_0x0.hex", "sn": "", "options": {"verify": False}})


def test_read_task_failure_falls_back_to_separate_read(firmware_repo, fm_exe, monkeypatch):
    """程序+校验成功、只有主命令末尾的读回任务失败：不算烧录失败，回退单独读一轮。"""
    # write_vector_on_main=False 模拟 fm.exe 没产出读回文件（组合读回不被支持/读任务失败）
    fake = FakeStream(returncode=1, output=FM_OK, write_vector_on_main=False)
    monkeypatch.setattr(flashmagic, "_run_streaming", fake)
    flasher = FlashMagicFlasher({"tool_path": str(fm_exe), "serialport": "COM3"})
    result = flasher.flash({"firmware": "bench_serfix_0x0.hex", "sn": "", "options": {}})
    assert result["ok"] is True
    assert result["details"]["device_verify"] == "separate"
    assert "读回任务失败" in result["details"]["read_task_error"]
    assert len(fake.read_calls) == 1  # 回退单独读跑了一轮


def test_nonzero_exit_reports_output_tail(firmware_repo, fm_exe, monkeypatch):
    fake = FakeStream(returncode=1, output="(E) Error: Unable to autobaud")
    monkeypatch.setattr(flashmagic, "_run_streaming", fake)
    flasher = FlashMagicFlasher({"tool_path": str(fm_exe), "serialport": "COM3"})
    with pytest.raises(FlashError, match="返回码 1.*autobaud"):
        flasher.flash({"firmware": "bench_serfix_0x0.hex", "sn": "", "options": {}})


def test_timeout(firmware_repo, fm_exe, monkeypatch):
    fake = FakeStream(timed_out=True)
    monkeypatch.setattr(flashmagic, "_run_streaming", fake)
    flasher = FlashMagicFlasher({"tool_path": str(fm_exe), "serialport": "COM3", "timeout_ms": 1000})
    with pytest.raises(FlashError, match="超时.*timeout_ms"):
        flasher.flash({"firmware": "bench_serfix_0x0.hex", "sn": "", "options": {}})
    assert fake.timeouts == [1.0]  # timeout_ms 换算成秒传给流式执行器
    assert len(fake.calls) == 1  # 超时不重试：工具/驱动挂死重试只会白等同样的时间


def test_transient_comm_loss_retries_then_succeeds(firmware_repo, fm_exe, monkeypatch):
    """写中途丢通讯（Unable to communicate）自动重试：第二次成功则任务照常成功。"""
    monkeypatch.setattr(time, "sleep", lambda _s: None)
    fake = RetryStream([(1, FM_COMM_LOSS), (0, FM_OK)])
    monkeypatch.setattr(flashmagic, "_run_streaming", fake)
    ticks: list[tuple[int, str]] = []
    flasher = FlashMagicFlasher({"tool_path": str(fm_exe), "serialport": "COM3"})
    result = flasher.flash({"firmware": "bench_serfix_0x0.hex", "sn": "", "options": {}},
                           on_progress=lambda percent, message: ticks.append((percent, message)))
    assert result["ok"] is True
    assert len(fake.calls) == 2
    assert result["details"]["attempts"] == 2
    labels = " ".join(message for _, message in ticks)
    assert "自动重试" in labels


def test_transient_comm_loss_exhausts_retries(firmware_repo, fm_exe, monkeypatch):
    """重试次数用完仍丢通讯：失败消息带尝试次数，摘要取原因行而不是命令回显。"""
    monkeypatch.setattr(time, "sleep", lambda _s: None)
    fake = RetryStream([(1, FM_COMM_LOSS), (1, FM_COMM_LOSS)])
    monkeypatch.setattr(flashmagic, "_run_streaming", fake)
    flasher = FlashMagicFlasher({"tool_path": str(fm_exe), "serialport": "COM3", "retries": 1})
    with pytest.raises(FlashError, match=r"已自动重试 1 次仍失败.*Unable to communicate"):
        flasher.flash({"firmware": "bench_serfix_0x0.hex", "sn": "", "options": {}})
    assert len(fake.calls) == 2


def test_configured_timeout_honored_exactly(firmware_repo, fm_exe, monkeypatch):
    """保存的 timeout_ms 原样生效，不做静默钳制：显式填 80000000 就等 80000 秒。"""
    fake = FakeStream()
    monkeypatch.setattr(flashmagic, "_run_streaming", fake)
    flasher = FlashMagicFlasher({"tool_path": str(fm_exe), "serialport": "COM3",
                                 "timeout_ms": 80_000_000})
    result = flasher.flash({"firmware": "bench_serfix_0x0.hex", "sn": "", "options": {}})
    assert fake.timeouts == [80_000.0]
    assert result["details"]["timeout_ms"] == 80_000_000
    assert result["details"]["timeout_source"] == "config"


def test_request_timeout_overrides_channel_config(firmware_repo, fm_exe, monkeypatch):
    """请求级 options.timeout_ms 优先于通道配置，同样按原值生效。"""
    fake = FakeStream()
    monkeypatch.setattr(flashmagic, "_run_streaming", fake)
    flasher = FlashMagicFlasher({"tool_path": str(fm_exe), "serialport": "COM3", "timeout_ms": 500000})
    result = flasher.flash({"firmware": "bench_serfix_0x0.hex", "sn": "",
                            "options": {"timeout_ms": 1234000}})
    assert fake.timeouts == [1234.0]
    assert result["details"]["timeout_ms"] == 1234000
    assert result["details"]["timeout_source"] == "request"


def test_default_timeout_used_when_not_configured(firmware_repo, fm_exe, monkeypatch):
    """没配 timeout_ms（前端留空）时走按固件大小自动估算，不再被固定 300s 覆盖。"""
    fake = FakeStream()
    monkeypatch.setattr(flashmagic, "_run_streaming", fake)
    monkeypatch.setattr(flashmagic, "firmware_address_range", lambda _path: (0x4000, 0x81000))
    flasher = FlashMagicFlasher({"tool_path": str(fm_exe), "serialport": "COM3"})
    result = flasher.flash({"firmware": "bench_serfix_0x0.hex", "sn": "", "options": {}})
    expected_ms = 240_000 + (0x81000 - 0x4000 + 1) * 2 * 1000 // 1024
    assert fake.timeouts == [expected_ms / 1000]
    assert result["details"]["timeout_ms"] == expected_ms
    assert result["details"]["timeout_source"] == "auto"


def test_default_timeout_scales_with_firmware_size(firmware_repo, fm_exe, monkeypatch):
    """默认超时按固件大小估算：小固件保底 300s，~500KB 应用按烧录+校验各一遍放大。"""
    flasher = FlashMagicFlasher({"tool_path": str(fm_exe), "serialport": "COM3"})
    assert flasher._default_timeout_ms(firmware_repo) == 300_000  # 小固件走 300s 下限
    monkeypatch.setattr(flashmagic, "firmware_address_range", lambda _path: (0x4000, 0x81000))
    total_bytes = 0x81000 - 0x4000 + 1
    assert flasher._default_timeout_ms(firmware_repo) == 240_000 + total_bytes * 2 * 1000 // 1024


def test_os_error_wrapped(firmware_repo, fm_exe, monkeypatch):
    def boom(command: str, timeout_s: float, cwd: str, on_line=None, on_heartbeat=None):
        raise OSError("access denied")

    monkeypatch.setattr(flashmagic, "_run_streaming", boom)
    flasher = FlashMagicFlasher({"tool_path": str(fm_exe), "serialport": "COM3"})
    with pytest.raises(FlashError, match="启动失败"):
        flasher.flash({"firmware": "bench_serfix_0x0.hex", "sn": "", "options": {}})


def test_run_streaming_real_process():
    """真实子进程验证逐行回调与超时杀进程（fm.exe 也是逐行吐输出）。"""
    lines: list[str] = []
    code, output, timed_out, _elapsed = flashmagic._run_streaming(
        [sys.executable, "-c", "print('one', flush=True); print('two', flush=True)"],
        10.0,
        cwd=str(Path.cwd()),
        on_line=lines.append,
    )
    assert code == 0 and not timed_out
    assert len(lines) == 2 and "one" in output and "two" in output

    code, _output, timed_out, _elapsed = flashmagic._run_streaming(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        0.5,
        cwd=str(Path.cwd()),
    )
    assert timed_out is True


def test_missing_serialport_rejected(firmware_repo, fm_exe):
    flasher = FlashMagicFlasher({"tool_path": str(fm_exe)})
    with pytest.raises(FlashError, match="serialport"):
        flasher.flash({"firmware": "bench_serfix_0x0.hex", "sn": "", "options": {}})


def test_probe_and_resource_key(fm_exe):
    probe = FlashMagicFlasher({"tool_path": str(fm_exe), "serialport": "COM3"}).probe()
    assert probe["ok"] is True and "COM3" in probe["message"] and "在位" in probe["message"]
    assert FlashMagicFlasher({"tool_path": str(fm_exe / "missing.exe"),
                              "serialport": "COM3"}).probe()["ok"] is False
    assert FlashMagicFlasher({"tool_path": str(fm_exe), "serialport": "COM3"}).resource_keys() == ["serial:COM3"]
    assert FlashMagicFlasher({"serialport": r"\\.\COM10"}).resource_keys() == ["serial:COM10"]


def test_probe_without_serialport_reports(fm_exe):
    probe = FlashMagicFlasher({"tool_path": str(fm_exe)}).probe()
    assert probe["ok"] is False and "serialport" in probe["message"]


def test_missing_port_rejected_before_running_tool(firmware_repo, fm_exe, monkeypatch):
    """串口不在位：不启动 fm.exe，直接给“不存在 + 当前可用口”的可读错误（产线不猜原始输出）。"""
    monkeypatch.setattr(flashmagic, "_port_exists", lambda port: False)
    monkeypatch.setattr(flashmagic, "_available_ports", lambda: ["COM5", "COM6"])
    fake = FakeStream()
    monkeypatch.setattr(flashmagic, "_run_streaming", fake)

    flasher = FlashMagicFlasher({"tool_path": str(fm_exe), "serialport": "COM3"})
    with pytest.raises(FlashError, match="串口 COM3 不存在.*COM5、COM6"):
        flasher.flash({"firmware": "bench_serfix_0x0.hex", "sn": "", "options": {}})
    assert fake.calls == []  # 没有白跑一次 fm.exe


def test_probe_reports_missing_port(fm_exe, monkeypatch):
    monkeypatch.setattr(flashmagic, "_port_exists", lambda port: False)
    monkeypatch.setattr(flashmagic, "_available_ports", lambda: ["COM5"])
    probe = FlashMagicFlasher({"tool_path": str(fm_exe), "serialport": "COM3"}).probe()
    assert probe["ok"] is False and "COM3" in probe["message"] and "COM5" in probe["message"]


def test_probe_warns_when_gui_running(fm_exe, monkeypatch):
    """Flash Magic 图形界面挂着串口会让命令行烧录一口都打不开：probe 阶段就提醒先关掉。"""
    monkeypatch.setattr(flashmagic, "_gui_running", lambda: True)
    probe = FlashMagicFlasher({"tool_path": str(fm_exe), "serialport": "COM3"}).probe()
    assert probe["ok"] is True and "图形界面" in probe["message"] and "先关闭" in probe["message"]
    monkeypatch.setattr(flashmagic, "_gui_running", lambda: False)
    probe = FlashMagicFlasher({"tool_path": str(fm_exe), "serialport": "COM3"}).probe()
    assert "图形界面" not in probe["message"]


def test_failed_to_open_hint(firmware_repo, fm_exe, monkeypatch):
    """端口存在但打不开（被占用）：错误信息补一句“多半被其他程序占用”；占用不重试。"""
    fake = FakeStream(returncode=1, output="ERROR: Unable to communicate. Failed to open COM3")
    monkeypatch.setattr(flashmagic, "_run_streaming", fake)
    flasher = FlashMagicFlasher({"tool_path": str(fm_exe), "serialport": "COM3"})
    with pytest.raises(FlashError, match="Failed to open COM3.*占用"):
        flasher.flash({"firmware": "bench_serfix_0x0.hex", "sn": "", "options": {}})
    assert len(fake.calls) == 1  # 占用不会因为重试消失，不白跑


def test_failure_summary_skips_banner():
    """失败摘要跳过横幅/驱动清单，只留一行 ERROR + 处理提示，网页链接也去掉。"""
    output = (
        "FlashMagic\n13.65 build 6730\n(c) Embedded Systems Academy, Inc. 2001-2024\n"
        "ARM7 UART Driver 5.06.6367\nCortex UART Driver 8.80.6730\nUSB Driver 3.02\n\n"
        "Use -h to get some help\n\n"
        "STATUS: Connecting to LPC1768 on COM3 at 57600...\n"
        "STATUS: Using DTR/RTS with 240ms/120ms\n"
        "ERROR: Operation Failed.  Failed to autobaud - step 1. See http://www.flashmagictool.com/autobaud.html"
    )
    detail, hint = flashmagic._failure_summary(output)
    assert "autobaud" in detail and "http" not in detail


def test_failure_summary_prefers_reason_over_command_echo():
    """写中途丢通讯时先回显命令再给原因：摘要取原因行，别让操作员对着回显排错。"""
    detail, hint = flashmagic._failure_summary(FM_COMM_LOSS)
    assert "Unable to communicate" in detail
    assert "Executing" not in detail
    assert "失去通讯" in hint
    assert "ISP" in hint
    # 没有 ERROR 行时取最后一条有意义输出，不返回横幅
    detail, hint = flashmagic._failure_summary("FlashMagic\nARM7 UART Driver 5.06\nSTATUS: x\nboom happened")
    assert detail == "boom happened" and hint == ""


def test_failure_carries_log_tail_details(firmware_repo, fm_exe, monkeypatch):
    """失败时原始输出（尾部 2000 字符）放进 FlashError.details，烧录台存进任务供「详情」查看。"""
    output = "FlashMagic\nARM7 UART Driver 5.06.6367\nUSB Driver 3.02\n\nERROR: Operation Failed.  Failed to autobaud - step 1."
    fake = FakeStream(returncode=1, output=output)
    monkeypatch.setattr(flashmagic, "_run_streaming", fake)
    flasher = FlashMagicFlasher({"tool_path": str(fm_exe), "serialport": "COM3"})
    with pytest.raises(FlashError) as excinfo:
        flasher.flash({"firmware": "bench_serfix_0x0.hex", "sn": "", "options": {}})
    assert "\n" not in str(excinfo.value)  # 消息只有一行
    assert excinfo.value.details["returncode"] == 1
    assert "autobaud" in excinfo.value.details["log_tail"]
    assert "ARM7 UART Driver" in excinfo.value.details["log_tail"]  # 原始输出完整保留


def test_bundled_tool_used_when_tool_path_empty(tmp_path, monkeypatch):
    """tool_path 留空：用程序自带的 vendor/flash_magic/fm.exe（发布包自带）。"""
    bundled_dir = tmp_path / "vendor" / "flash_magic"
    bundled_dir.mkdir(parents=True)
    bundled_exe = bundled_dir / "fm.exe"
    bundled_exe.write_bytes(b"MZ fake")
    monkeypatch.setattr(flashmagic, "vendor_dir", lambda name: bundled_dir)

    flasher = FlashMagicFlasher({"serialport": "COM3"})
    probe = flasher.probe()
    assert probe["ok"] is True and "自带" in probe["message"]
    tool, source = flasher._resolve_tool()
    assert source == "bundled" and tool == bundled_exe
    assert str(bundled_exe) in flasher._command_line(r"C:\fw.hex")


def test_bundled_tool_missing_reports_hint(tmp_path, monkeypatch):
    """没有自带工具也没有 tool_path：probe/flash 给出可读的处理指引。"""
    empty_vendor = tmp_path / "vendor" / "flash_magic"
    empty_vendor.mkdir(parents=True)
    monkeypatch.setattr(flashmagic, "vendor_dir", lambda name: empty_vendor)

    probe = FlashMagicFlasher({"serialport": "COM3"}).probe()
    assert probe["ok"] is False and "vendor/flash_magic" in probe["message"]
    with pytest.raises(FlashError, match="vendor/flash_magic"):
        FlashMagicFlasher({"serialport": "COM3"})._command_line(r"C:\fw.hex")


def test_explicit_tool_path_overrides_bundled(fm_exe, tmp_path, monkeypatch):
    """显式 tool_path 优先于自带工具（比如工位装了完整版 Flash Magic）。"""
    bundled_dir = tmp_path / "vendor" / "flash_magic"
    bundled_dir.mkdir(parents=True)
    (bundled_dir / "fm.exe").write_bytes(b"MZ bundled")
    monkeypatch.setattr(flashmagic, "vendor_dir", lambda name: bundled_dir.parent)

    tool, source = FlashMagicFlasher({"tool_path": str(fm_exe)})._resolve_tool()
    assert source == "configured" and tool == Path(fm_exe)


def test_reset_false_note(firmware_repo, fm_exe, monkeypatch):
    """Flash Magic 烧完芯片自动复位运行：reset=false 无法执行，记录说明。"""
    fake = FakeStream()
    monkeypatch.setattr(flashmagic, "_run_streaming", fake)
    flasher = FlashMagicFlasher({"tool_path": str(fm_exe), "serialport": "COM3"})
    result = flasher.flash({"firmware": "bench_serfix_0x0.hex", "sn": "", "options": {"reset": False}})
    assert "reset_note" in result["details"]

def test_app_without_bootloader_never_full_erases(firmware_repo, tmp_path, fm_exe, monkeypatch):
    """只烧应用且通道没配引导程序：默认也绝不能整片擦（会擦掉 bootloader 变砖），自动按扇区擦。"""
    _register_hex(tmp_path, "lpc1768_app.hex", 0x4000)
    fake = FakeStream()
    monkeypatch.setattr(flashmagic, "_run_streaming", fake)
    flasher = FlashMagicFlasher({"tool_path": str(fm_exe), "serialport": "COM3"})
    result = flasher.flash({"firmware": "lpc1768_app.hex", "sn": "", "options": {}})

    assert "--erasedevice" not in fake.calls[0]
    assert "--eraseneeded=" in fake.calls[0]
    assert result["details"]["erase"] == "needed"
    assert "erase_note" in result["details"]  # 请求里的 erase 被忽略时记录说明

def test_device_vector_check_catches_blank_bootloader(firmware_repo, tmp_path, fm_exe, monkeypatch):
    """文件校验通过但 0x0 是空的（引导程序缺失）：必须判失败，不能显示成功。"""
    _register_hex(tmp_path, "lpc1768_app.hex", 0x4000)
    fake = FakeStream(vector_table=b"\xff" * 8)
    monkeypatch.setattr(flashmagic, "_run_streaming", fake)
    flasher = FlashMagicFlasher({"tool_path": str(fm_exe), "serialport": "COM3"})
    with pytest.raises(FlashError, match="引导程序缺失") as excinfo:
        flasher.flash({"firmware": "lpc1768_app.hex", "sn": "", "options": {}})
    assert "文件已写入并校验" in str(excinfo.value)
    assert excinfo.value.details["bootloader_present"] is False


def test_device_vector_check_can_be_disabled(firmware_repo, fm_exe, monkeypatch):
    fake = FakeStream(vector_table=None)  # 一旦读回就会失败
    monkeypatch.setattr(flashmagic, "_run_streaming", fake)
    flasher = FlashMagicFlasher({"tool_path": str(fm_exe), "serialport": "COM3", "verify_device": False})
    result = flasher.flash({"firmware": "bench_serfix_0x0.hex", "sn": "", "options": {}})
    assert result["ok"] is True
    assert fake.read_calls == []


def test_vector_table_problem_rules():
    good = bytes.fromhex("0080001001200000")
    assert flashmagic._vector_table_problem(good, 512) == ""
    assert "为空" in flashmagic._vector_table_problem(b"\xff" * 8, 512)
    assert "Thumb" in flashmagic._vector_table_problem(bytes.fromhex("0080001000200000"), 512)
    assert "超出 Flash" in flashmagic._vector_table_problem(bytes.fromhex("0080001001000C00"), 512)
    assert "SRAM" in flashmagic._vector_table_problem(bytes.fromhex("0000000001200000"), 512)

def test_full_tool_log_saved_for_download(firmware_repo, fm_exe, monkeypatch):
    """烧录（成功/失败）都把 fm.exe 完整输出写到 data/logs/flash/，details 里给相对路径。"""
    fake = FakeStream()
    monkeypatch.setattr(flashmagic, "_run_streaming", fake)
    flasher = FlashMagicFlasher({"tool_path": str(fm_exe), "serialport": "COM3"})
    result = flasher.flash({"firmware": "bench_serfix_0x0.hex", "sn": "AUTO-000001", "options": {}})
    relative = result["details"]["log_file"]
    assert relative.startswith("logs/flash/") and relative.endswith(".log")
    path = Path(__import__("os").environ["TESTSYSTEM_DATA_DIR"]) / relative
    assert path.is_file()
    assert "RESULT: File verified" in path.read_text(encoding="utf-8")
