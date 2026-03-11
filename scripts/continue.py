#!/usr/bin/env python3
"""continue.py

A helper script for LLM Agent to:
- Report execution summary to a human supervisor via Feishu interactive card.
- Optionally include detailed task information directly in the card.
- Poll chat history via Feishu HTTP OpenAPI (no SDK) to detect replies to that card.
- Extract reply text as the next instruction and output a structured JSON.

All Feishu interactions are implemented with plain HTTP using the `requests` library.

使用说明（示例）:
- 通过直接传入字符串汇报摘要，仅发送卡片:
    python3 continue.py --summary-md "当前任务已完成 50%，等待负责人确认下一步。"

- 通过 @ 文件路径方式传入摘要与细节:
    python3 continue.py --summary-md "@summary.md" --detail-md "@detail.md"

  上述命令会：
  - 将 summary.md 的内容作为卡片中的“任务摘要”展示；
  - 将 detail.md 的内容作为卡片中的“任务细节”展示。

环境变量（卡片与鉴权）:
- CLIENT_ID / CLIENT_SECRET: 飞书应用的 App ID 与 App Secret，用于获取 tenant_access_token。
- TARGET_EMAIL: 卡片接收人的邮箱地址。

脚本输出:
- 成功时，stdout 仅输出形如 {"instruction": "..."} 的 JSON；
- 失败或超时时，stdout 输出 {"error": "..."}；
- 所有调试信息（包括 X-Tt-Logid、权限/限频提示）均打印到 stderr。
"""

import argparse
import json
import os
import sys
import time
from typing import Any, Dict, Optional

import requests

# ==========================
# Configuration constants
# ==========================
# You can override these constants with environment variables of the same name.

CLIENT_ID: str = os.getenv("CLIENT_ID", "cli_xxxxx")  # Lark App ID
CLIENT_SECRET: str = os.getenv("CLIENT_SECRET", "xxxxx")  # Lark CLIENT_SECRET
TARGET_EMAIL: str = os.getenv("TARGET_EMAIL", "xxxxx@bytedance.com")  # Target receiver email

# Maximum time to wait for a reply (in seconds)
MAX_POLL_SECONDS: int = int(os.getenv("MAX_POLL_SECONDS", "300"))
# Interval between two polling requests (in seconds)
POLL_INTERVAL_SECONDS: float = float(os.getenv("POLL_INTERVAL_SECONDS", "5"))

BASE_URL = "https://open.feishu.cn"

def log_debug(message: str) -> None:
    """Print debug information to stderr.

    This is used for observability without polluting the JSON output on stdout.
    """

    print(f"[DEBUG] {message}", file=sys.stderr)

def ensure_basic_config() -> Optional[str]:
    """Check that mandatory configuration values look reasonable.

    Returns an error message string if configuration seems invalid, otherwise None.
    """

    if CLIENT_ID.startswith("YOUR_") or CLIENT_SECRET.startswith("YOUR_"):
        return "CLIENT_ID / CLIENT_SECRET 未正确配置，请设置环境变量或修改脚本常量。"
    if "@" not in TARGET_EMAIL:
        return "TARGET_EMAIL 未配置为有效邮箱地址，请设置环境变量或修改脚本常量。"
    if MAX_POLL_SECONDS <= 0:
        return "MAX_POLL_SECONDS 必须为正整数。"
    if POLL_INTERVAL_SECONDS <= 0:
        return "POLL_INTERVAL_SECONDS 必须为正数。"
    return None

def parse_markdown_arg(value: Optional[str], name: str) -> Optional[str]:
    """Parse a markdown-type CLI argument.

    - If value is None: return None.
    - If value starts with '@', treat the rest as a file path and read it.
    - Otherwise return the value as-is.
    """

    if value is None:
        return None
    value = value.strip()
    if not value:
        return None
    if value.startswith("@"):
        path = value[1:]
        try:
            with open(path, "r", encoding="utf-8") as f:
                content = f.read()
        except OSError as exc:
            raise RuntimeError(f"读取参数 {name} 指定的文件失败: {path}: {exc}") from exc
        return content
    return value

def safe_json_loads(raw: str) -> Any:
    """Safely parse JSON string, returning original string on failure."""

    try:
        return json.loads(raw)
    except Exception:
        return raw

def get_tenant_access_token(app_id: str, app_secret: str) -> str:
    """Obtain tenant_access_token via Feishu auth API.

    Raises RuntimeError on failure.
    """

    url = f"{BASE_URL}/open-apis/auth/v3/tenant_access_token/internal"
    payload = {"app_id": app_id, "app_secret": app_secret}
    try:
        resp = requests.post(url, json=payload, timeout=10)
    except requests.RequestException as exc:
        raise RuntimeError(f"获取 tenant_access_token 时发生网络错误: {exc}") from exc

    log_id = resp.headers.get("X-Tt-Logid") or resp.headers.get("X-Logid")
    if log_id:
        log_debug(f"auth X-Tt-Logid={log_id}")

    if resp.status_code != 200:
        raise RuntimeError(
            f"获取 tenant_access_token 失败，HTTP {resp.status_code}, 响应: {resp.text}"
        )

    data = safe_json_loads(resp.text)
    if not isinstance(data, dict):
        raise RuntimeError("鉴权接口返回格式异常，非 JSON 对象。")

    code = data.get("code")
    if code != 0:
        msg = data.get("msg", "")
        raise RuntimeError(f"获取 tenant_access_token 失败，code={code}, msg={msg}")

    token = data.get("tenant_access_token")
    if not isinstance(token, str) or not token:
        raise RuntimeError("鉴权接口未返回有效的 tenant_access_token。")

    return token

def build_card(summary_md: str, detail_md: Optional[str]) -> Dict[str, Any]:
    """Build a Schema 2.0 style interactive card payload.

    Card contains a summary markdown and guidance for replying.
    If detail_md is provided, append it as a markdown element.
    """

    elements: list[Dict[str, Any]] = [
        {
            "tag": "markdown",
            "content": f"**任务摘要**\n{summary_md}",
        }
    ]

    if detail_md:
        elements.append(
            {
                "tag": "markdown",
                "content": detail_md,
            }
        )

    elements.append(
        {
            "tag": "markdown",
            "content": "请直接回复下一步指令，Agent 将自动继续执行。",
        }
    )

    card: Dict[str, Any] = {
        "schema": "2.0",
        "config": {"wide_screen_mode": True},
        "header": {
            "template": "yellow",
            "title": {"tag": "plain_text", "content": "Agent 任务摘要"},
        },
        "body": {
            "direction": "vertical",
            "elements": elements,
        },
    }

    return card

def send_card_message(tenant_token: str, email: str, card: Dict[str, Any]) -> Dict[str, Any]:
    """Send an interactive card message to the specified email.

    Returns a dict with keys: message_id, chat_id.
    """

    url = f"{BASE_URL}/open-apis/im/v1/messages"
    params = {"receive_id_type": "email"}

    headers = {
        "Authorization": f"Bearer {tenant_token}",
        "Content-Type": "application/json; charset=utf-8",
    }

    body = {
        "receive_id": email,
        "msg_type": "interactive",
        "content": json.dumps(card, ensure_ascii=False),
    }

    try:
        resp = requests.post(url, params=params, headers=headers, json=body, timeout=10)
    except requests.RequestException as exc:
        raise RuntimeError(f"发送卡片消息时发生网络错误: {exc}") from exc

    log_id = resp.headers.get("X-Tt-Logid") or resp.headers.get("X-Logid")
    if log_id:
        log_debug(f"send_message X-Tt-Logid={log_id}")

    if resp.status_code != 200:
        raise RuntimeError(
            f"发送卡片消息失败，HTTP {resp.status_code}, 响应: {resp.text}"
        )

    data = safe_json_loads(resp.text)
    if not isinstance(data, dict):
        raise RuntimeError("发送消息接口返回格式异常，非 JSON 对象。")

    code = data.get("code")
    if code != 0:
        msg = data.get("msg", "")
        raise RuntimeError(f"发送卡片消息失败，code={code}, msg={msg}")

    inner = data.get("data") or {}
    if not isinstance(inner, dict):
        raise RuntimeError("发送消息接口 data 字段格式异常。")

    message_id = inner.get("message_id")
    chat_id = inner.get("chat_id")

    if not isinstance(message_id, str) or not isinstance(chat_id, str):
        raise RuntimeError("发送消息接口未返回有效的 message_id/chat_id。")

    return {"message_id": message_id, "chat_id": chat_id}

def poll_for_reply(
    tenant_token: str,
    chat_id: str,
    root_message_id: str,
    max_seconds: int,
    interval_seconds: float,
) -> Optional[Dict[str, Any]]:
    """Poll chat history to find a reply message.

    Returns the message object (from list API) if found, otherwise None.
    """

    deadline = time.time() + max_seconds

    headers = {
        "Authorization": f"Bearer {tenant_token}",
        "Content-Type": "application/json; charset=utf-8",
    }

    while time.time() < deadline:
        params = {
            "container_id_type": "chat",
            "container_id": chat_id,
            "sort_type": "ByCreateTimeDesc",
            "page_size": 10,
        }

        url = f"{BASE_URL}/open-apis/im/v1/messages"
        try:
            resp = requests.get(url, headers=headers, params=params, timeout=10)
        except requests.RequestException as exc:
            log_debug(f"轮询消息时网络错误: {exc}")
            time.sleep(interval_seconds)
            continue

        log_id = resp.headers.get("X-Tt-Logid") or resp.headers.get("X-Logid")
        if log_id:
            log_debug(f"message_list X-Tt-Logid={log_id}")

        if resp.status_code != 200:
            log_debug(
                f"轮询消息失败，HTTP {resp.status_code}, 响应: {resp.text}"
            )
            time.sleep(interval_seconds)
            continue

        data = safe_json_loads(resp.text)
        if not isinstance(data, dict):
            log_debug("message.list 返回非 JSON 对象，忽略本次结果。")
            time.sleep(interval_seconds)
            continue

        if data.get("code") != 0:
            log_debug(
                f"message.list 返回错误，code={data.get('code')}, msg={data.get('msg')}"
            )
            time.sleep(interval_seconds)
            continue

        inner = data.get("data") or {}
        if not isinstance(inner, dict):
            log_debug("message.list data 字段格式异常，忽略本次结果。")
            time.sleep(interval_seconds)
            continue

        items = inner.get("items") or []
        if not isinstance(items, list):
            log_debug("message.list items 字段格式异常，忽略本次结果。")
            time.sleep(interval_seconds)
            continue

        log_debug(f"本次轮询获取到 {len(items)} 条消息，正在检查是否有针对卡片 {root_message_id} 的回复...")

        for item in items:
            if not isinstance(item, dict):
                continue
            parent_id = item.get("parent_id")
            sender = item.get("sender") or {}
            sender_id = sender.get("id")
            # 检查是否是针对卡片的直接回复, 且不是机器人自己的回复
            if parent_id == root_message_id and sender_id != CLIENT_ID:
                log_debug(f"检测到回复消息: {item.get('message_id')}")
                # Found a reply to our card.
                return item

        log_debug("未检测到目标回复，继续等待...")
        time.sleep(interval_seconds)

    return None

def extract_reply_text(item: Dict[str, Any]) -> str:
    """从回复条目中提取纯文本指令"""
    # 适配消息列表返回的结构: item['body']['content']
    body = item.get("body") or {}
    content_raw = body.get("content") or item.get("content") or ""

    obj = safe_json_loads(content_raw)
    if isinstance(obj, dict) and "text" in obj:
        return str(obj["text"]).strip()

    return str(obj) if obj else f"(无法解析内容) 原始数据: {content_raw}"

def build_timeout_output() -> Dict[str, Any]:
    """构建超时返回对象"""
    return {"error": "timeout"}

def build_error_output(message: str) -> Dict[str, Any]:
    """构建错误返回对象"""
    return {"error": message}

def parse_args(argv: Optional[list] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Report LLM Agent task summary to Feishu and wait for a reply as next instruction."
        )
    )
    parser.add_argument(
        "--summary-md",
        required=True,
        help=(
            "任务摘要的 Markdown 内容，可以直接传字符串，"
            "或以 '@path/to/summary.md' 的形式从文件读取。"
        ),
    )
    parser.add_argument(
        "--detail-md",
        required=False,
        help=(
            "可选的任务细节 Markdown 内容，可以直接传字符串，"
            "或以 '@path/to/detail.md' 的形式从文件读取。"
            "若提供，将作为单独的 Markdown 元素展示在卡片中。"
        ),
    )
    return parser.parse_args(argv)

def main(argv: Optional[list] = None) -> int:
    args = parse_args(argv)

    config_error = ensure_basic_config()
    if config_error:
        result = build_error_output(config_error)
        print(json.dumps(result, ensure_ascii=False))
        return 1

    try:
        summary_md = parse_markdown_arg(args.summary_md, "--summary-md")
        detail_md = parse_markdown_arg(args.detail_md, "--detail-md")
    except RuntimeError as exc:
        result = build_error_output(str(exc))
        print(json.dumps(result, ensure_ascii=False))
        return 1

    if not summary_md:
        result = build_error_output("--summary-md 内容为空，必须提供任务摘要。")
        print(json.dumps(result, ensure_ascii=False))
        return 1

    try:
        tenant_token = get_tenant_access_token(CLIENT_ID, CLIENT_SECRET)
    except RuntimeError as exc:
        result = build_error_output(str(exc))
        print(json.dumps(result, ensure_ascii=False))
        return 1

    card = build_card(summary_md, detail_md)

    try:
        send_result = send_card_message(tenant_token, TARGET_EMAIL, card)
    except RuntimeError as exc:
        result = build_error_output(str(exc))
        print(json.dumps(result, ensure_ascii=False))
        return 1

    card_message_id = send_result["message_id"]
    chat_id = send_result["chat_id"]

    log_debug(
        f"卡片已发送，card_message_id={card_message_id}, chat_id={chat_id}; 开始轮询回复..."
    )

    reply_item = poll_for_reply(
        tenant_token,
        chat_id,
        card_message_id,
        max_seconds=MAX_POLL_SECONDS,
        interval_seconds=POLL_INTERVAL_SECONDS,
    )

    if reply_item is None:
        result = build_timeout_output()
        print(json.dumps(result, ensure_ascii=False))
        return 1

    # 成功获取回复
    instruction = extract_reply_text(reply_item)
    print(json.dumps({"instruction": instruction}, ensure_ascii=False))
    return 0

if __name__ == "__main__":
    sys.exit(main())
