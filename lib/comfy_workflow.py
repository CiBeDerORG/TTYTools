"""Submit API-format graphs to the local ComfyUI server and inspect its queue."""
from __future__ import annotations

import http.client
import json
from pathlib import Path
import shlex

from comfy_runtime import OUTPUT_DIR


MAX_WORKFLOW = 4 * 1024 * 1024
MAX_RESPONSE = 48 * 1024 * 1024  # /history includes the original workflows.


def _display(value):
    return "".join(c if c.isprintable() else " " for c in str(value))


def _request(path, body=None, *, port=8188):
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=2 if path == "/queue" else 15)
    try:
        if body is None:
            connection.request("GET", path)
        else:
            connection.request("POST", path, body, {"Content-Type": "application/json"})
        response = connection.getresponse()
        raw = response.read(MAX_RESPONSE + 1)
    except (OSError, http.client.HTTPException) as exc:
        hint = "请先查看队列，避免重复提交。" if body else "请检查服务状态。"
        raise RuntimeError(f"无法确认本机 ComfyUI {path} 的响应。{hint}（{exc}）") from exc
    finally:
        connection.close()
    if len(raw) > MAX_RESPONSE:
        raise RuntimeError(f"ComfyUI {path} 响应过大，请按任务 ID 查询历史。")
    try:
        result = json.loads(raw)
    except (ValueError, RecursionError) as exc:
        raise RuntimeError(f"ComfyUI {path} 未返回有效 JSON（HTTP {response.status}）。") from exc
    if not isinstance(result, dict):
        raise RuntimeError(f"ComfyUI {path} 的响应格式异常。")
    if response.status != 200 or result.get("error"):
        error = result.get("error") or "请查看 ComfyUI 日志。"
        if isinstance(error, dict):
            error = " ".join(str(error.get(k) or "") for k in ("message", "details")).strip() or error
        raise RuntimeError(f"ComfyUI {path} 请求失败（HTTP {response.status}）：{_display(error)[:500]}")
    return result


def _read_graph(path):
    if not path.is_file():
        raise ValueError("找不到工作流文件，请输入 Mac 上 JSON 文件的完整路径。")
    try:
        with path.open("rb") as file:
            raw = file.read(MAX_WORKFLOW + 1)
    except OSError as exc:
        raise ValueError(f"无法读取工作流文件：{exc}") from exc
    if len(raw) > MAX_WORKFLOW:
        raise ValueError("工作流文件不能超过 4 MiB。")
    try:
        data = json.loads(raw.decode("utf-8-sig"))
    except (ValueError, RecursionError) as exc:
        raise ValueError("无法解析工作流，请检查文件是否为有效的 UTF-8 JSON。") from exc
    graph = data.get("prompt", data) if isinstance(data, dict) else None
    if not isinstance(graph, dict) or not graph:
        raise ValueError("工作流为空或格式错误，请提供 API 格式的 JSON。")
    if isinstance(graph.get("nodes"), list):
        raise ValueError("这是画布工作流，请使用 API 格式（Export (API)）的 JSON。可在其他电脑上导出。")
    for node in graph.values():
        if (not isinstance(node, dict) or not isinstance(node.get("class_type"), str)
                or not node["class_type"].strip() or not isinstance(node.get("inputs"), dict)):
            raise ValueError("API 工作流的每个节点都需要 class_type 和 inputs，请重新导出。")
    return graph


def submit(send=None):
    name = input("Mac 上的 ComfyUI 工作流 JSON 路径（回车取消）：").strip()
    if not name:
        return
    # Terminal drag-and-drop quotes paths or escapes spaces. Never invoke a shell.
    if name.startswith(("'", '"')) or ("\\" in name and not Path(name).is_file()):
        try:
            name, = shlex.split(name)
        except ValueError as exc:
            raise ValueError("请只输入一个工作流文件路径，并检查引号。") from exc
    path = Path(name).expanduser().absolute()
    graph = _read_graph(path)
    # Only the graph is imported. Never replay extra_data, queue priority or client IDs.
    try:
        body = json.dumps({"prompt": graph}, ensure_ascii=False, allow_nan=False).encode("utf-8")
    except (ValueError, RecursionError) as exc:
        raise ValueError("工作流包含无效字符、数值或过深的嵌套。") from exc
    print(f"工作流：{_display(path)}\n共 {len(graph)} 个节点。请只运行可信来源的工作流。")
    if input("确认提交到本机 ComfyUI 队列？[y/N]：").strip().lower() not in ("y", "yes"):
        return
    prompt_id = (send or post_prompt)(body)
    print(f"已加入 ComfyUI 队列，任务 ID：{_display(prompt_id)}")


def post_prompt(body):
    prompt_id = _request("/prompt", body).get("prompt_id")
    if not isinstance(prompt_id, str) or not prompt_id.strip():
        raise RuntimeError("ComfyUI 未返回任务 ID，请先查看队列，避免重复提交。")
    return prompt_id


def _queue(port=8188):
    data = _request("/queue", port=port)
    running, pending = data.get("queue_running"), data.get("queue_pending")
    if not isinstance(running, list) or not isinstance(pending, list):
        raise RuntimeError("ComfyUI 队列响应格式异常，无法确认是否空闲。")
    return running, pending


def queue_counts(port=8188) -> tuple[int, int]:
    running, pending = _queue(port)
    return len(running), len(pending)


def _output_paths(outputs):
    for node in outputs.values():
        images = node.get("images") if isinstance(node, dict) else None
        if not isinstance(images, list):
            continue
        for item in images:
            if not isinstance(item, dict) or item.get("type") != "output":
                continue
            folder, name = item.get("subfolder", ""), item.get("filename")
            if not isinstance(folder, str) or not isinstance(name, str) or not name:
                continue
            relative = Path(folder) / name
            if not relative.is_absolute() and ".." not in relative.parts:
                yield OUTPUT_DIR / relative


def history():
    running, pending = _queue()
    print(f"运行中 {len(running)} 项，等待中 {len(pending)} 项。")
    for state, jobs in (("运行中", running), ("等待中", pending)):
        for job in jobs:
            if isinstance(job, list) and len(job) >= 2:
                print(f"  {state}  {_display(job[1])}")
    records = _request("/history?max_items=10")
    print("最近 10 条任务记录：" if records else "暂无任务记录。")
    for task_id, record in reversed(records.items()):
        if not isinstance(record, dict) or not isinstance(record.get("outputs"), dict):
            raise RuntimeError("ComfyUI 任务记录格式异常，请检查服务日志。")
        status = record.get("status") or {}
        code = status.get("status_str") if isinstance(status, dict) else None
        state = {"success": "已完成", "error": "失败或中断"}.get(str(code), "状态未知")
        print(f"  {state}  {_display(task_id)}")
        for path in _output_paths(record["outputs"]):
            print(f"    {_display(path)}")
