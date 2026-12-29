import os
import re
import select
import subprocess
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
MENU = r'''
source ./ttytools || exit 1
clear() { :; }
sleep() { :; }
show_header() { echo "=== screen ==="; }
system_monitor() { echo "route monitor"; }
ttytools_optimization_menu() { echo "route lite"; }
ttytools_gpu_fan_menu() { echo "route fan"; }
python3() { echo "route ${1##*/}"; }
update_toolbox() { exit 99; }
main
'''


class MainMenuTests(unittest.TestCase):
    def navigate(self, keys):
        # The entry point requires both input and output to be terminals.
        master, slave = os.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        os.write(master, keys)
        subprocess.run(["bash", "-c", MENU], cwd=ROOT, stdin=slave, stdout=slave,
                       stderr=slave, timeout=5, check=True)
        data = bytearray()
        while select.select([master], [], [], 0)[0]:
            data.extend(os.read(master, 4096))
        return data.decode().replace("\r", "")

    def test_home_and_system_tools_routes(self):
        output = self.navigate(b"1\n2\n3\n1\n2\n3\n0\n2\n0\n")
        home = output.split("=== screen ===")[1]
        self.assertIn("  2. 模型管理\n  3. 系统工具\n  9. 更新工具箱\n  0. 退出", home)
        self.assertNotIn("AI 精简模式", home)
        self.assertIn("  1. AI 精简模式（可恢复）\n"
                      "  2. GPU 温控风扇（20–100°C 动态曲线）\n"
                      "  3. 磁盘空间分析（ncdu）\n  0. 返回主菜单", output)
        self.assertEqual(re.findall(r"route (\S+)", output),
                         ["monitor", "model-publish.py", "lite", "fan",
                          "disk-analysis.py", "model-publish.py"])
        self.assertNotIn("无效选项", output)
        self.assertIn("再见。", output)

    def test_old_shortcuts_and_submenu_back(self):
        output = self.navigate(b"4\n5\n3\n9\nq\n2\n0\n")
        self.assertEqual(output.count("无效选项，请输入 1、2、3、9 或 0。"), 2)
        self.assertIn("无效选项，请输入 0-3。", output)
        self.assertEqual(re.findall(r"route (\S+)", output), ["model-publish.py"])


if __name__ == "__main__":
    unittest.main()
