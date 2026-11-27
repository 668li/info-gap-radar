"""
tests/test_ps1_encoding.py — PowerShell 脚本编码回归（2026-10-05）

**这条测试是被一次真实事故逼出来的**：2026-10-05 早上 doctor 报 CRIT「每日自动化
连续缺勤 36h」，而主心跳日志自 2026-10-04 10:40 起一行未增。根因不是逻辑坏了，
是 **编码**：

    Windows PowerShell 5.1 读 .ps1 时，若文件**没有 UTF-8 BOM**，就按系统 ANSI 代码页
    （简体中文机器 = GBK/CP936）解码。scheduled_heartbeat.ps1 第 59 行有中文参数
    （`"--topic", "AI羊毛信息差"`），GBK 解码后字节错位 → 引号配对错乱 → **整个脚本
    语法错误、一行都不执行** → 日志零写入、任务退出码非零。

    它的阴险之处在于**没有任何一行代码出错**：Python 侧全绿、任务状态 Ready、
    路径存在、mode 判定单独跑也正常。只有真正让 PS 解析器读一遍整个文件才会暴露
    （实测 6 个语法错误 → 加 BOM 后 0 个）。而且它静默了 36 小时没人发现。

所以这里锁死**触发条件**（含非 ASCII 的 .ps1 必须带 UTF-8 BOM），而不是等下次
再花 36 小时去查。若本机有 powershell，再顺带做一次真实语法解析（跳过式，非
Windows/CI 环境不失败）。
"""
import os
import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PS_DIR = ROOT / "scripts"
UTF8_BOM = b"\xef\xbb\xbf"


def _has_cjk(data: bytes) -> bool:
    """UTF-8 解码后是否含中日韩字符（决定 Windows PowerShell 会不会解码错位）。"""
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return True  # 连 UTF-8 都不是，中文风险更高，必须要求 BOM
    return any("一" <= ch <= "鿿" for ch in text)


class TestPs1Encoding(unittest.TestCase):
    def test_no_ps1_files(self):
        self.assertTrue(list(PS_DIR.glob("*.ps1")), "scripts/ 下应至少有 .ps1 脚本")

    def test_non_ascii_ps1_must_have_utf8_bom(self):
        offenders = []
        for path in sorted(PS_DIR.glob("*.ps1")):
            data = path.read_bytes()
            if not _has_cjk(data):
                continue
            if not data.startswith(UTF8_BOM):
                offenders.append(path.name)
        self.assertEqual(
            offenders, [],
            "含中文的 .ps1 必须带 UTF-8 BOM，否则 Windows PowerShell 5.1 按 GBK "
            "解码会导致整脚本语法错误（2026-10-05 事故：主心跳静默缺勤 36h）")

    def test_bom_is_not_duplicated(self):
        for path in sorted(PS_DIR.glob("*.ps1")):
            data = path.read_bytes()
            self.assertFalse(
                data.startswith(UTF8_BOM * 2),
                f"{path.name} 出现了重复 BOM")

    def test_files_are_utf8_decodable(self):
        for path in sorted(PS_DIR.glob("*.ps1")):
            data = path.read_bytes()
            body = data[len(UTF8_BOM):] if data.startswith(UTF8_BOM) else data
            try:
                body.decode("utf-8")
            except UnicodeDecodeError as e:  # pragma: no cover - 失败即回归
                self.fail(f"{path.name} 不是合法 UTF-8: {e}")


class TestPs1Parses(unittest.TestCase):
    """真机语法解析：非 Windows 或无 powershell 时跳过（CI 不因此红）。"""

    def setUp(self):
        self.powershell = shutil.which("powershell") or shutil.which("pwsh")
        if not self.powershell:
            self.skipTest("本机无 powershell，跳过真实语法解析")

    def test_every_ps1_parses(self):
        # 两个坑，都在实测里踩过：
        # ① PowerShell 控制台默认 GBK，subprocess 用 text=True 会 UnicodeDecodeError；
        #    再用 `or "0"` 兜底就会把「读不到结果」伪装成「解析通过」——那是假绿。
        # ② 路径**不能**用 `powershell -Command <script> <path>` 传：PowerShell 会把尾随
        #    参数并进命令并回显，$args[0] 拿不到预期值，ParseFile 恒返回 1 个错误。
        #    实测：参数传参 4 个文件全报 ERRS=1，改环境变量后全部 ERRS=0。
        #    故强制 UTF-8 输出 + 路径走环境变量（环境变量是 UTF-16，无 ANSI 解码问题）。
        script = (
            "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8; "
            "$errs=$null; "
            "$null=[System.Management.Automation.Language.Parser]::"
            "ParseFile($env:RADAR_PS1_TARGET,[ref]$null,[ref]$errs); "
            "Write-Output ('ERRS=' + $errs.Count + ' EXISTS=' + (Test-Path $env:RADAR_PS1_TARGET))"
        )
        for path in sorted(PS_DIR.glob("*.ps1")):
            with self.subTest(ps1=path.name):
                env = dict(os.environ, RADAR_PS1_TARGET=str(path))
                out = subprocess.run(
                    [self.powershell, "-NoProfile", "-Command", script],
                    capture_output=True, env=env, timeout=120)
                text = (out.stdout or b"").decode("utf-8", errors="replace")
                marker = [ln for ln in text.splitlines() if ln.startswith("ERRS=")]
                self.assertTrue(
                    marker,
                    f"{path.name} 语法检查没返回可读结果（疑似解码失败，"
                    f"stderr={(out.stderr or b'').decode('utf-8', errors='replace')[:200]}）")
                line = marker[-1]
                self.assertIn("EXISTS=True", line,
                              f"{path.name} 在子进程里读不到，检查本身失效：{line}")
                count = int(line.split("ERRS=")[1].split()[0])
                self.assertEqual(count, 0,
                                 f"{path.name} 有 {count} 个 PowerShell 语法错误")


if __name__ == "__main__":
    unittest.main()