"""审计日志（hub_audit_logs）。"""
from __future__ import annotations

import ipaddress
import json


def _norm_ip(ip: str | None) -> str | None:
    """把来源地址规整为可写入 inet 的字符串；非 IP（如测试客户端 'testclient'）记为 NULL。"""
    if not ip:
        return None
    s = str(ip).strip()
    if not s:
        return None
    try:
        return str(ipaddress.ip_address(s))
    except ValueError:
        return None


def add_audit(cur, actor: str, action: str, entity_type: str | None = None,
              entity_id: str | None = None, book_id: str | None = None,
              detail: dict | None = None, ip: str | None = None):
    cur.execute(
        """INSERT INTO public.hub_audit_logs (actor, action, entity_type, entity_id, book_id, detail, ip)
           VALUES (%s, %s, %s, %s, %s, %s::jsonb, %s)""",
        (actor or "system", action, entity_type, None if entity_id is None else str(entity_id),
         book_id, json.dumps(detail or {}, ensure_ascii=False),
         _norm_ip(ip)),
    )
