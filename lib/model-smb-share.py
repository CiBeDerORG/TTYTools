#!/usr/bin/env python3
"""Headless SMB share manager for the TTYTools model repository.

Uses macOS built-in sharing(8), launchd, pwpolicy and dscl. Passwords are
never accepted as command-line arguments or written to TTYTools config.
"""

from __future__ import annotations

import getpass
import json
import os
import pty
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import model_repository as common

CONFIG_DIR = common.CONFIG_DIR
REPOSITORY_CONFIG = common.REPOSITORY_CONFIG
SMB_CONFIG = CONFIG_DIR / "model-smb-share.json"
SMBD_PLIST = Path("/System/Library/LaunchDaemons/com.apple.smbd.plist")
SHARING = "/usr/sbin/sharing"
LAUNCHCTL = "/bin/launchctl"
PWPolicy = "/usr/bin/pwpolicy"
DSCL = "/usr/bin/dscl"
SMBUTIL = "/usr/bin/smbutil"
SERVICE = "system/com.apple.smbd"
RECORD_PREFIX = "TTYTools-ModelRepository"


def run(command: list[str], *, capture: bool = True, check: bool = False) -> subprocess.CompletedProcess:
    return subprocess.run(
        command,
        text=True,
        capture_output=capture,
        check=check,
    )


def sudo_ready() -> bool:
    if os.geteuid() == 0:
        return True
    print("需要管理员权限配置 macOS SMB 服务。")
    return run(["/usr/bin/sudo", "-v"], capture=False).returncode == 0


def sudo_run(command: list[str], *, capture: bool = True) -> subprocess.CompletedProcess:
    if os.geteuid() == 0:
        return run(command, capture=capture)
    return run(["/usr/bin/sudo", *command], capture=capture)


def repository_path() -> Path | None:
    try:
        return common.configured_path(REPOSITORY_CONFIG)
    except (OSError, ValueError):
        return None


def load_config() -> dict[str, Any]:
    try:
        data = json.loads(SMB_CONFIG.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_config(data: dict[str, Any]) -> None:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    temporary = SMB_CONFIG.with_suffix(".tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.chmod(temporary, 0o600)
    os.replace(temporary, SMB_CONFIG)
    os.chmod(SMB_CONFIG, 0o600)


def current_user() -> str:
    candidate = os.environ.get("SUDO_USER", "").strip()
    if not candidate or candidate == "root":
        candidate = getpass.getuser()
    if not re.fullmatch(r"[A-Za-z0-9._-]+", candidate):
        raise ValueError(f"无法安全识别当前 macOS 用户名：{candidate!r}")
    return candidate


def user_guid(username: str) -> str | None:
    result = run([DSCL, ".", "-read", f"/Users/{username}", "GeneratedUID"])
    if result.returncode:
        return None
    match = re.search(r"GeneratedUID:\s*([0-9A-Fa-f-]+)", result.stdout)
    return match.group(1) if match else None


def smb_hash_status(username: str) -> tuple[bool | None, str]:
    if not Path(PWPolicy).exists():
        return None, "系统没有 pwpolicy 命令"
    result = run([PWPolicy, "-u", username, "-gethashtypes"])
    output = (result.stdout + result.stderr).strip()
    if result.returncode:
        return None, output or f"pwpolicy 退出状态 {result.returncode}"
    if not output:
        return None, "pwpolicy 未返回密码哈希类型"
    # pwpolicy output varies by macOS release. Do not claim enabled unless
    # SMB-NT is explicitly present and not explicitly marked disabled.
    lines = [line.strip() for line in output.splitlines() if "SMB-NT" in line.upper()]
    if not lines:
        return False, output or "未报告 SMB-NT 密码哈希"
    disabled = any(re.search(r"(SMB-NT\s*[:=]?\s*(off|false|0|disabled))", line, re.I) for line in lines)
    return (not disabled), output


def add_user_to_smb_sacl(username: str) -> tuple[bool, str]:
    group = run([DSCL, ".", "-read", "/Groups/com.apple.access_smb"])
    if group.returncode:
        return True, "系统未设置 SMB 专用访问限制组，无需修改 SACL"
    guid = user_guid(username)
    if not guid:
        return False, "无法读取当前用户 GeneratedUID，未修改 SMB 访问控制组"
    members = set(re.findall(r"[A-Za-z0-9._-]+", group.stdout))
    if username not in members:
        result = sudo_run([DSCL, "/Local/Default", "-append",
                           "/Groups/com.apple.access_smb", "GroupMembership", username])
        if result.returncode:
            return False, "添加 SMB GroupMembership 失败：" + result.stderr.strip()
    if guid not in members:
        result = sudo_run([DSCL, "/Local/Default", "-append",
                           "/Groups/com.apple.access_smb", "GroupMembers", guid])
        if result.returncode:
            return False, "添加 SMB GroupMembers 失败：" + result.stderr.strip()
    return True, "已确认当前用户在 SMB 服务访问控制组中"


def initialize_smb_user_auth() -> bool:
    """Enable legacy SMB-NT hash generation and re-apply the same user password.

    This is intentionally interactive: dscl prompts on the controlling TTY;
    the password never passes through Python argv, environment, or config.
    """
    try:
        username = current_user()
    except ValueError as exc:
        print(exc)
        return False

    print("\n========== 初始化 SMB 用户认证 ==========")
    print(f"macOS 用户：{username}")
    print("此操作会让 macOS 重新写入该账户的密码，并启用 SMB-NT 兼容哈希。")
    print("请在 dscl 的安全提示中输入该账户当前密码作为新密码，保持登录密码不变。")
    print("密码不会传入命令行参数，也不会保存到 TTYTools 配置或日志。")
    print("\n安全说明：SMB-NT 属于较旧的兼容认证哈希，Apple 提醒 Windows 文件共享密码")
    print("可能以较弱方式保存。只建议在可信任的家庭/局域网启用。")
    if input("\n确认启用 SMB 用户认证？[y/N]：").strip().casefold() not in ("y", "yes"):
        print("已取消。")
        return False
    if not sudo_ready():
        print("未获得管理员权限。")
        return False

    before, detail = smb_hash_status(username)
    print("当前 SMB-NT 状态：" + ("已启用" if before else "未确认启用"))
    if detail:
        print(detail)

    enable = sudo_run([PWPolicy, "-u", username, "-sethashtypes", "SMB-NT", "on"])
    if enable.returncode:
        print("无法启用 SMB-NT 哈希类型。")
        print((enable.stderr or enable.stdout).strip())
        print("此 macOS 版本可能不再支持该旧接口；未尝试修改用户密码。")
        return False

    print("\n现在进入 dscl 交互终端。")
    print(f"在 dscl 的 > 提示符下输入：passwd /Users/{username}")
    print("随后按 dscl 提示输入密码；新密码请再次输入当前 Mac 登录密码。")
    print("完成后输入 quit 退出 dscl。密码只由 dscl 在终端中读取。")
    command = [DSCL, "."] if os.geteuid() == 0 else ["/usr/bin/sudo", DSCL, "."]
    wait_status = pty.spawn(command)
    reset_code = os.waitstatus_to_exitcode(wait_status)
    after, after_detail = smb_hash_status(username) if not reset_code else (None, "")
    if after is not True:
        if reset_code:
            print("dscl 密码初始化失败。请检查 macOS 的密码策略及 FileVault 状态。")
        else:
            print("密码命令已执行，但系统无法确认 SMB-NT 已启用。")
            print(after_detail)
        if before is False:
            rollback = sudo_run([PWPolicy, "-u", username, "-sethashtypes", "SMB-NT", "off"])
            if rollback.returncode:
                print("未能恢复原来的 SMB-NT 设置，请手动检查。")
        return False

    sacl_ok, sacl_message = add_user_to_smb_sacl(username)
    print(sacl_message)
    if not sacl_ok:
        print("用户密码哈希已处理，但 SMB 服务访问控制仍需检查。")
        return False
    print("SMB 用户认证初始化命令已完成。建议继续执行本机 SMB 登录测试。")
    return True


def ensure_smb_service() -> bool:
    if not sudo_ready():
        return False
    status = run([LAUNCHCTL, "print", SERVICE])
    if status.returncode == 0:
        return True
    if not SMBD_PLIST.is_file():
        print(f"找不到系统 SMB 服务配置：{SMBD_PLIST}")
        return False

    enabled = sudo_run([LAUNCHCTL, "enable", SERVICE])
    if enabled.returncode:
        print("无法启用 SMB launchd 服务：" + (enabled.stderr or enabled.stdout).strip())
        return False

    boot = sudo_run([LAUNCHCTL, "bootstrap", "system", str(SMBD_PLIST)])
    if boot.returncode:
        # A concurrent or pre-existing launchd job may report "already loaded".
        status = run([LAUNCHCTL, "print", SERVICE])
        if status.returncode:
            print("无法启动 macOS SMB 服务：" + (boot.stderr or boot.stdout).strip())
            return False
    return run([LAUNCHCTL, "print", SERVICE]).returncode == 0


def list_share_records() -> tuple[list[dict[str, Any]], str]:
    # The human-readable format is stable across macOS releases; the JSON
    # schema is not documented and has changed between system versions.
    result = sudo_run([SHARING, "-l"])
    return [], result.stdout or ""


def share_text_has_record(raw: str, record_name: str, path: str) -> bool:
    blocks = re.split(r"(?=^\s*name:\s*)", raw, flags=re.M)
    for block in blocks:
        name_match = re.search(r"^\s*name:\s*(.*?)\s*$", block, re.M)
        path_match = re.search(r"^\s*path:\s*(.*?)\s*$", block, re.M)
        if (name_match and path_match and name_match.group(1) == record_name
                and os.path.realpath(path_match.group(1)) == os.path.realpath(path)):
            return True
    return False


def find_share_record(record_name: str, path: str) -> bool:
    _, raw = list_share_records()
    return share_text_has_record(raw, record_name, path)


def get_lan_addresses() -> list[tuple[str, str]]:
    result = run(["/usr/sbin/networksetup", "-listallhardwareports"])
    ports: list[tuple[str, str]] = []
    current_port = ""
    for line in result.stdout.splitlines():
        if line.startswith("Hardware Port:"):
            current_port = line.split(":", 1)[1].strip()
        elif line.startswith("Device:"):
            device = line.split(":", 1)[1].strip()
            if current_port and device:
                ports.append((current_port, device))

    default_route = run(["/sbin/route", "-n", "get", "default"])
    preferred = ""
    match = re.search(r"interface:\s*(\S+)", default_route.stdout)
    if match:
        preferred = match.group(1)

    addresses: list[tuple[str, str]] = []
    for port, device in sorted(ports, key=lambda item: item[1] != preferred):
        result = run(["/usr/sbin/ipconfig", "getifaddr", device])
        address = result.stdout.strip()
        if result.returncode == 0 and address and not address.startswith("169.254."):
            addresses.append((port, address))
    return addresses


def validate_share_name(name: str) -> bool:
    return bool(name and len(name) <= 80 and not re.search(r"[\\/:\x00-\x1f]", name))


def create_or_update_share(repository: Path, share_name: str, read_only: bool, *, edit_only: bool = False) -> bool:
    repository = repository.resolve()
    if not repository.is_dir():
        print(f"模型仓库不存在或磁盘未挂载：{repository}")
        return False
    config = load_config()
    record_name = str(config.get("record_name") or RECORD_PREFIX)
    existing_config_path = str(config.get("path") or "")
    if edit_only and (not config.get("record_name") or existing_config_path != str(repository)):
        print("共享配置与当前模型仓库不匹配，未修改共享。")
        return False
    if not sudo_ready() or (not edit_only and not ensure_smb_service()):
        return False
    if existing_config_path and os.path.realpath(existing_config_path) != str(repository):
        if find_share_record(record_name, existing_config_path):
            print("检测到 TTYTools 之前管理的共享指向另一个目录。")
            print("请先关闭旧共享，再重新开启，避免覆盖或删除其他共享。")
            return False

    _, listing = list_share_records()
    record_blocks = re.split(r"(?=^\s*name:\s*)", listing, flags=re.M)
    for block in record_blocks:
        name_match = re.search(r"^\s*name:\s*(.*?)\s*$", block, re.M)
        path_match = re.search(r"^\s*path:\s*(.*?)\s*$", block, re.M)
        if name_match and name_match.group(1) == record_name:
            if not path_match or os.path.realpath(path_match.group(1)) != str(repository):
                print(f"共享记录名称 {record_name!r} 已被其他目录占用；为避免修改其他共享，操作已停止。")
                return False

    args = [SHARING]
    if share_text_has_record(listing, record_name, str(repository)):
        args.extend(["-e", record_name])
    elif edit_only:
        print("未找到匹配的系统共享记录，请先选择「开启 / 更新 SMB 共享」。")
        return False
    else:
        args.extend(["-a", str(repository)])

    args.extend([
        "-n", record_name,
        "-S", share_name,
        "-s", "001",
        "-g", "000",
        "-R", "1" if read_only else "0",
    ])
    result = sudo_run(args)
    if result.returncode:
        print("创建/更新 SMB 共享失败：" + (result.stderr or result.stdout).strip())
        return False

    config.update({
        "path": str(repository),
        "record_name": record_name,
        "share_name": share_name,
        "read_only": bool(read_only),
        "managed_by": "TTYTools",
    })
    save_config(config)
    print("SMB 共享已创建/更新。")
    try:
        username = current_user()
        auth_enabled, auth_detail = smb_hash_status(username)
        if auth_enabled is not True:
            print("注意：当前 Mac 用户的 SMB-NT 认证尚未确认启用。")
            print("请先在 SMB 菜单执行「6. 初始化 / 检查 Mac 用户 SMB 认证」，再从 Windows 登录。")
            if auth_detail:
                print(auth_detail)
    except ValueError as exc:
        print("无法检查 SMB 用户认证：" + str(exc))
    return True


def disable_share() -> bool:
    config = load_config()
    path = str(config.get("path") or "")
    record_name = str(config.get("record_name") or "")
    if not path or not record_name:
        print("没有找到 TTYTools 管理的 SMB 共享记录。")
        return False
    if not find_share_record(record_name, path):
        print("未找到与配置路径完全匹配的共享记录。为避免误删其他共享，不执行删除。")
        return False
    if not sudo_ready():
        return False
    result = sudo_run([SHARING, "-r", record_name])
    if result.returncode:
        print("删除 SMB 共享失败：" + (result.stderr or result.stdout).strip())
        return False
    try:
        SMB_CONFIG.unlink()
    except FileNotFoundError:
        pass
    print("TTYTools 管理的共享已关闭。macOS 全局 SMB 服务保持运行，以免影响其他共享。")
    return True


def test_local_authentication() -> None:
    username = current_user()
    print(f"即将测试当前用户 {username} 对本机 SMB 服务的认证。")
    print("smbutil 会在终端中提示输入密码；密码不会传入命令参数。")
    result = run([SMBUTIL, "view", f"//{username}@127.0.0.1"], capture=False)
    if result.returncode == 0:
        print("本机 SMB 身份验证成功。")
    else:
        print("本机 SMB 身份验证失败，请检查 SMB 用户认证是否初始化、共享服务是否运行。")


def status() -> None:
    config = load_config()
    print("\n========== SMB 状态 ==========")
    print("用户：" + current_user())
    service = run([LAUNCHCTL, "print", SERVICE])
    print("SMB 服务：" + ("运行中" if service.returncode == 0 else "未运行"))
    path = str(config.get("path") or "")
    name = str(config.get("share_name") or "")
    record = str(config.get("record_name") or "")
    if path and record and find_share_record(record, path):
        print("共享状态：已发布")
        print("共享目录：" + path)
        print("共享名称：" + name)
        print("访问权限：" + ("只读" if config.get("read_only", True) else "读写"))
    else:
        print("共享状态：未由 TTYTools 发布")
    try:
        print("认证用户：" + current_user())
        enabled, detail = smb_hash_status(current_user())
        print("SMB-NT 认证哈希：" + ("已启用（pwpolicy 报告）" if enabled else "未确认启用"))
        if detail:
            print("认证检测：" + detail)
    except ValueError as exc:
        print(str(exc))
    addresses = get_lan_addresses()
    if addresses:
        print("局域网地址：")
        for port, address in addresses:
            print(f"  {port}: {address}")
            if name:
                print(f"    Windows: \\\\{address}\\{name}")
    else:
        print("局域网地址：未检测到")


def smb_menu() -> None:
    while True:
        config = load_config()
        repository = repository_path()
        print("\n========== SMB 网络共享 ==========")
        print("模型仓库：" + (str(repository) if repository else "未设置"))
        print("共享状态：" + ("已配置" if config.get("path") else "未配置"))
        print("  1. 开启 / 更新 SMB 共享")
        print("  2. 关闭 TTYTools SMB 共享")
        print("  3. 设置共享名称")
        print("  4. 设置访问权限（只读 / 读写）")
        print("  5. 查看连接信息与服务状态")
        print("  6. 初始化 / 检查 Mac 用户 SMB 认证")
        print("  7. 测试本机 SMB 登录")
        print("  0. 返回")
        choice = input("请选择：").strip()

        if choice == "0":
            return
        if choice in ("1", "3", "4"):
            if choice != "1" and not config.get("path"):
                print("请先开启 SMB 共享。")
                continue
            try:
                repository = common.repository_module().active_repository()
            except (OSError, ValueError, RuntimeError) as exc:
                print(f"模型仓库不可用：{exc}")
                continue
        if choice == "1":
            default_name = str(config.get("share_name") or repository.name)
            name = input(f"共享名称 [{default_name}]：").strip() or default_name
            if not validate_share_name(name):
                print("共享名称无效：不能包含斜杠、冒号、反斜杠或控制字符，且不超过 80 字符。")
                continue
            access = input("访问权限：1=只读（默认），2=读写：").strip()
            if access not in ("", "1", "2"):
                print("无效选项。")
                continue
            create_or_update_share(repository, name, access != "2")
        elif choice == "2":
            if input("确认关闭 TTYTools 管理的共享？[y/N]：").strip().casefold() in ("y", "yes"):
                disable_share()
        elif choice == "3":
            name = input("输入新的 Windows 共享名称：").strip()
            if not validate_share_name(name):
                print("共享名称无效。")
                continue
            create_or_update_share(repository, name, bool(config.get("read_only", True)), edit_only=True)
        elif choice == "4":
            print("  1. 只读（默认，防止 Windows 误删模型）")
            print("  2. 读写")
            print("  0. 返回")
            access = input("请选择：").strip()
            if access == "0":
                continue
            if access in ("1", "2"):
                create_or_update_share(repository, str(config.get("share_name") or repository.name),
                                       access == "1", edit_only=True)
            else:
                print("无效选项。")
        elif choice == "5":
            status()
            input("\n按回车返回当前菜单...")
        elif choice == "6":
            initialize_smb_user_auth()
            input("\n按回车返回当前菜单...")
        elif choice == "7":
            test_local_authentication()
            input("\n按回车返回当前菜单...")
        else:
            print("无效选项，请输入 0–7。")


if __name__ == "__main__":
    if sys.platform != "darwin":
        print("SMB 共享管理仅支持 macOS。")
        raise SystemExit(1)
    try:
        smb_menu()
    except KeyboardInterrupt:
        print("\n已取消。")
        raise SystemExit(130)
