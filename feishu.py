import json
import re
import time

import httpx

from config import FEISHU_APP_ID, FEISHU_APP_SECRET

FEISHU_BASE = "https://open.feishu.cn/open-apis"

_token_cache: dict = {"value": "", "expires_at": 0.0}


async def get_tenant_access_token() -> str:
    now = time.time()
    if _token_cache["value"] and _token_cache["expires_at"] > now + 60:
        return _token_cache["value"]

    async with httpx.AsyncClient(timeout=10) as client:
        resp = await client.post(
            f"{FEISHU_BASE}/auth/v3/tenant_access_token/internal",
            json={"app_id": FEISHU_APP_ID, "app_secret": FEISHU_APP_SECRET},
        )
        resp.raise_for_status()
        data = resp.json()
        if data.get("code") != 0:
            raise RuntimeError(f"获取 tenant_access_token 失败: {data}")
        _token_cache["value"] = data["tenant_access_token"]
        _token_cache["expires_at"] = now + data["expire"]
        return _token_cache["value"]


_user_name_cache: dict[str, str] = {}


async def get_user_name(open_id: str) -> str:
    """根据 open_id 查飞书联系人，返回姓名。失败时返回 open_id 后 8 位作为兜底。

    需要应用具备「通讯录」相关权限（contact:user.base:readonly 或更高）。
    结果会缓存到进程退出，避免每条消息都打一次接口。
    """
    if not open_id:
        return "?"
    if open_id in _user_name_cache:
        return _user_name_cache[open_id]

    token = await get_tenant_access_token()
    fallback = open_id[-8:]
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.get(
                f"{FEISHU_BASE}/contact/v3/users/{open_id}",
                headers={"Authorization": f"Bearer {token}"},
                params={"user_id_type": "open_id"},
            )
            data = resp.json()
        if data.get("code") != 0:
            print(f"[feishu] get user name failed ({fallback}): {data}")
            _user_name_cache[open_id] = fallback
            return fallback
        name = data.get("data", {}).get("user", {}).get("name") or fallback
        _user_name_cache[open_id] = name
        return name
    except Exception as e:
        print(f"[feishu] get user name error ({fallback}): {e}")
        _user_name_cache[open_id] = fallback
        return fallback


async def reply_text(message_id: str, text: str) -> str | None:
    token = await get_tenant_access_token()
    async with httpx.AsyncClient(timeout=10) as client:
        resp = await client.post(
            f"{FEISHU_BASE}/im/v1/messages/{message_id}/reply",
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json; charset=utf-8",
            },
            json={
                "msg_type": "text",
                "content": json.dumps({"text": text}, ensure_ascii=False),
            },
        )
        data = resp.json()
        if data.get("code") != 0:
            print(f"[feishu] reply failed: {data}")
            return None
        return data.get("data", {}).get("message_id")


async def send_text(open_id: str, text: str, *, uuid: str) -> str | None:
    """主动私聊发文本；同一提醒的重试复用 uuid。"""
    token = await get_tenant_access_token()
    async with httpx.AsyncClient(timeout=10) as client:
        resp = await client.post(
            f"{FEISHU_BASE}/im/v1/messages",
            params={"receive_id_type": "open_id"},
            headers={"Authorization": f"Bearer {token}"},
            json={"receive_id": open_id, "msg_type": "text",
                  "content": json.dumps({"text": text}, ensure_ascii=False), "uuid": uuid},
        )
        resp.raise_for_status()
        data = resp.json()
        if data.get("code") != 0:
            print(f"[feishu] send reminder failed: code={data.get('code')}")
            return None
        return data.get("data", {}).get("message_id")


# 飞书单条文本约 30K 字符上限，留余量
LONG_TEXT_LIMIT = 25000


def _split_text(text: str, limit: int = LONG_TEXT_LIMIT) -> list[str]:
    if len(text) <= limit:
        return [text]

    separators = ("\n## ", "\n# ", "\n\n", "\n", "")
    chunks: list[str] = []
    remaining = text

    while len(remaining) > limit:
        cut_at = limit
        window = remaining[:limit]
        for sep in separators:
            if not sep:
                break
            idx = window.rfind(sep)
            if idx > 0:
                cut_at = idx
                break
        chunks.append(remaining[:cut_at].rstrip())
        remaining = remaining[cut_at:].lstrip()

    if remaining:
        chunks.append(remaining)
    return chunks


async def reply_long_text(message_id: str, text: str) -> str | None:
    chunks = _split_text(text)
    if len(chunks) == 1:
        return await reply_text(message_id, chunks[0])

    total = len(chunks)
    last_id: str | None = None
    for i, chunk in enumerate(chunks, 1):
        last_id = await reply_text(message_id, f"（{i}/{total}）\n{chunk}")
    return last_id


def _normalize_for_feishu_md(text: str) -> str:
    # 飞书 Lark MD 不支持 # 标题，转成 **粗体**
    return re.sub(r"^(#{1,6})\s+(.+?)\s*$", r"**\2**", text, flags=re.MULTILINE)


async def _reply_card(message_id: str, markdown_content: str) -> str | None:
    token = await get_tenant_access_token()
    card = {
        "config": {"wide_screen_mode": True},
        "elements": [
            {"tag": "markdown", "content": _normalize_for_feishu_md(markdown_content)}
        ],
    }
    async with httpx.AsyncClient(timeout=10) as client:
        resp = await client.post(
            f"{FEISHU_BASE}/im/v1/messages/{message_id}/reply",
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json; charset=utf-8",
            },
            json={
                "msg_type": "interactive",
                "content": json.dumps(card, ensure_ascii=False),
            },
        )
        data = resp.json()
        if data.get("code") != 0:
            print(f"[feishu] reply card failed: {data}")
            return None
        return data.get("data", {}).get("message_id")


async def reply_markdown(message_id: str, text: str) -> str | None:
    chunks = _split_text(text)
    if len(chunks) == 1:
        return await _reply_card(message_id, chunks[0])

    total = len(chunks)
    last_id: str | None = None
    for i, chunk in enumerate(chunks, 1):
        last_id = await _reply_card(message_id, f"（{i}/{total}）\n\n{chunk}")
    return last_id
