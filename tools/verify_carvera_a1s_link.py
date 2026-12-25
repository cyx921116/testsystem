"""A1S 通讯硬化现场联调验证脚本（默认无运动：只读状态/版本、列目录、上传下载与 MD5 核对）。

用法（仓库根目录下，机器旁可安全执行，机器全程不会动）：
    .venv/Scripts/python.exe tools/verify_carvera_a1s_link.py --transport serial --port COM5
    .venv/Scripts/python.exe tools/verify_carvera_a1s_link.py --transport tcp --host 192.168.4.1
    .venv/Scripts/python.exe tools/verify_carvera_a1s_link.py --transport simulator   # 无真机自检脚本本身

覆盖项：
1. 建连 + SN（可选 --expected-sn 正向核对 + 故意填错 SN 验证防串台拒绝）；
2. version / model / ftype 查询与 A1S 镜像预期（ftype = nc）对照；
3. 6 秒内 0x71 固件版本主动推送帧不污染指令应答（期间每秒查一次 status）；
4. list_files 默认（ls -s）与 collect_e_flag（ls -e -s）结果对照；
5. 带空格与中文远端文件名的上传 → verify_md5 真实 md5sum 复核 → skip_same 重复上传跳过 → 下载 strict_md5 核对；
6. 含空行 / CRLF / >130 字符注释行测试文件的往返字节一致性（只传文件，绝不执行 play）。

脚本跑完后，需要人在机器旁盯着做的运动/断线项目会在末尾打印成清单，不在本脚本里自动触发。
"""
from __future__ import annotations

import argparse
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from testsystem.protocols import CarveraProtocol, ProtocolError  # noqa: E402


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="A1S 通讯硬化现场联调验证（默认无运动）")
    p.add_argument("--transport", choices=["serial", "tcp", "usb", "simulator"], default="serial")
    p.add_argument("--port", default="", help="串口号（serial 留空则自动识别 MakeraZ1）")
    p.add_argument("--baudrate", type=int, default=115200)
    p.add_argument("--host", default="", help="设备 IP（tcp 必填）")
    p.add_argument("--tcp-port", type=int, default=2222)
    p.add_argument("--expected-sn", default="", help="可选：期望的设备 SN（启用后先做正向核对，再反向核对错 SN 拒绝）")
    p.add_argument("--timeout-ms", type=int, default=5000)
    p.add_argument("--keep-files", action="store_true", help="保留设备 SD 上的测试文件不删除")
    return p.parse_args()


def main() -> int:
    args = parse_args()
    results: list[tuple[str, bool, str]] = []

    def record(name: str, ok: bool, detail: str = "") -> None:
        results.append((name, bool(ok), detail))
        print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f"：{detail}" if detail else ""), flush=True)

    config = {
        "transport": args.transport,
        "port": args.port,
        "baudrate": args.baudrate,
        "host": args.host,
        "tcp_port": args.tcp_port,
        "timeout_ms": args.timeout_ms,
    }
    if args.expected_sn:
        config["expected_sn"] = args.expected_sn

    proto = CarveraProtocol(config)
    tmp_dir = tempfile.TemporaryDirectory(prefix="a1s-link-verify-")
    remote_path = "/sd/gcodes/testsystem 联调测试.nc"
    try:
        try:
            proto.connect()
            record("建连与 SN 配置核对", True, f"transport={args.transport}")
        except Exception as exc:
            record("建连与 SN 配置核对", False, str(exc))
            return 1

        try:
            sn = proto.execute("sn", {"timeout_ms": args.timeout_ms})
            ver = proto.execute("version", {"timeout_ms": args.timeout_ms})
            model = proto.execute("model", {"timeout_ms": args.timeout_ms})
            ftype = proto.execute("ftype", {"timeout_ms": args.timeout_ms})
            record("身份查询 version/model/sn/ftype", True, f"sn={sn}, version={ver}, model={model}, ftype={ftype}")
        except Exception as exc:
            record("身份查询 version/model/sn/ftype", False, str(exc))

        # 0x71 主动推送观察：期间连续发普通指令，任何一条拿错应答都会被立即发现
        before_v = proto._pushed_version
        errors_071: list[str] = []
        t0 = time.monotonic()
        while time.monotonic() - t0 < 6.0:
            try:
                st = proto.execute("status", {"timeout_ms": 2000})
                if not isinstance(st, dict) or "state" not in st:
                    errors_071.append(f"异常 status 返回：{st!r}")
            except Exception as exc:
                errors_071.append(str(exc))
            time.sleep(1.0)
        after_v = proto._pushed_version
        push_note = f"收到 0x71 推送版本={after_v or before_v or '未观察到'}" if (after_v or before_v) else "6s 内未观察到 0x71 主动推送（部分固件版本周期不同，正常）"
        record("0x71 版本推送帧不干扰 status 应答", not errors_071, push_note if not errors_071 else "；".join(errors_071[:3]))

        try:
            default_ls = proto.execute("list_files", {"path": "/sd/gcodes", "timeout_ms": 8000})
            e_ls = proto.execute("list_files", {"path": "/sd/gcodes", "collect_e_flag": True, "timeout_ms": 8000})
            names_a = sorted(x.get("name") for x in default_ls if isinstance(x, dict))
            names_b = sorted(x.get("name") for x in e_ls if isinstance(x, dict))
            record("list_files 默认 ls -s 可用", isinstance(default_ls, list), f"{len(names_a)} 个目录项")
            record("collect_e_flag（ls -e -s）与默认可选对照", isinstance(e_ls, list),
                   "与默认一致" if names_a == names_b else f"差异：默认 {len(names_a)} 项 vs -e {len(names_b)} 项（按结果选用）")
        except Exception as exc:
            record("list_files 目录读取", False, str(exc))

        # 带 >130 字符注释行 / 空行 / CRLF 的测试文件（注释行不会被加工，本脚本也不 play）
        long_comment = "; " + "X9.9 " * 60 + "\n"
        file_bytes = ("; A1S 通讯联调测试文件\r\n\r\n" + long_comment + "\r\nG21\r\n; end\r\n").encode("utf-8")
        with tempfile.NamedTemporaryFile(dir=tmp_dir.name, suffix=".nc", delete=False) as fh:
            local_in = Path(fh.name)
            fh.write(file_bytes)
        local_out = Path(tmp_dir.name) / "downloaded.nc"
        try:
            up1 = proto.execute("upload_file", {
                "local_path": str(local_in), "path": remote_path, "verify_md5": True, "timeout_ms": 60000,
            })
            record("带空格中文路径上传 + verify_md5 复核", up1.get("md5_ok") is True, f"size={up1.get('size')}")

            up2 = proto.execute("upload_file", {
                "local_path": str(local_in), "path": remote_path, "skip_same": True, "timeout_ms": 60000,
            })
            record("skip_same 相同 MD5 跳过重复上传", up2.get("skipped") is True, f"skipped={up2.get('skipped')}")

            down = proto.execute("download_file", {
                "path": remote_path, "local_path": str(local_out), "strict_md5": True, "timeout_ms": 60000,
            })
            same = local_out.read_bytes() == file_bytes
            record("下载 strict_md5 与字节级一致", same and down.get("md5_ok") is not False,
                   f"size={down.get('size')}, md5_ok={down.get('md5_ok')}")

            md5_info = proto._remote_md5_hex(remote_path, args.timeout_ms)
            record("md5sum 指令读取真实内容 MD5", md5_info[0] == up1.get("md5"), f"device_md5={md5_info[0]}")
        except Exception as exc:
            record("文件上传/复核/下载往返", False, str(exc))
        finally:
            if not args.keep_files:
                try:
                    proto.execute("remove", {"path": remote_path, "timeout_ms": 8000})
                    record("清理测试远端文件", True, remote_path)
                except Exception as exc:
                    record("清理测试远端文件", False, f"请手动删除 {remote_path}：{exc}")

        if args.expected_sn:
            bad = CarveraProtocol({**config, "expected_sn": args.expected_sn + "_MISMATCH"})
            try:
                bad.connect()
                record("错误 SN 防串台拒绝", False, "错误 SN 竟然连上了")
            except ProtocolError as exc:
                record("错误 SN 防串台拒绝", "SN 核对不一致" in str(exc), str(exc)[:100])
            finally:
                bad.close()
    finally:
        proto.close()
        tmp_dir.cleanup()

    failed = [r for r in results if not r[1]]
    print(f"\n汇总：{len(results) - len(failed)}/{len(results)} 项通过")
    print(
        "\n以下项目需要人在机器旁监督（随时能拍急停）手动做，脚本未自动执行：\n"
        "  1. 跑一段非文件刀路/回零/点动时点击「急停」或测试流停止，验证 0x18 立即停住（机器会进 Alarm，需 $X 后 $H）。\n"
        "  2. 上传大文件中途按停止，确认不发文本 abort、0xB5 取消后机器约 1.1s 恢复可通讯、SD 无半截残留文件。\n"
        "  3. 插拔 USB 或断 WiFi 后立刻再发指令，确认重连后不会重复执行非幂等动作。\n"
        "  4. 在研发确认超长 G 代码行（>64/>129 字符）处理策略前，避免把超长非注释刀路行投入实机加工。\n"
    )
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
