"""Unified native LLM engine for PaperLoom Deep Read:
bilingual academic translation, structured Paper Map synthesis, and contextual annotation Q&A.

Uses PaperLoom's single encrypted AI configuration (OpenAI-compatible / OpenAI / DeepSeek / GLM).
"""
from __future__ import annotations

import ipaddress
import json
import logging
import re
import socket
import threading
import time
import uuid
from typing import Any
from urllib.parse import urlsplit

import httpx
from cryptography.exceptions import InvalidTag

from . import config, db, security, taste

log = logging.getLogger("paperscroll.reader_ai")

SUPPORTED_AI_PROVIDERS = ("openai_compatible", "openai", "deepseek", "glm")
_PROVIDER_DEFAULT_BASE = {
    "openai": "https://api.openai.com/v1",
    "deepseek": "https://api.deepseek.com/v1",
    "glm": "https://open.bigmodel.cn/api/paas/v4",
}

DEFAULT_TRANSLATION_PROMPT = (
    "你是一名严谨的顶会计算机与人工智能领域科研论文译者。请将给定的英文学术论文段落准确、"
    "自然、流畅地翻译为专业简体中文：\n"
    "1. 严格保留所有 LaTeX 数学公式（如 $...$、$$...$$）、变量名、模型/数据集专有名词与引用标记（如 [1]、Figure 2），不要篡改公式语法。\n"
    "2. 术语精准统一（例如 attention→注意力、ablation→消融实验、baseline→基线方法、latency→延迟），语句符合中文学术期刊表达习惯。\n"
    "3. 忠实原文，不遗漏关键数值与实验结论，不添加额外解释或前言。"
)

DEFAULT_MAP_QUESTIONS: list[dict[str, str]] = [
    {
        "key": "core_problem",
        "dimension": "问题定义",
        "text": "这篇论文要解决的核心瓶颈是什么？现有方法为什么失效？",
        "rationale": "抓住动机与问题边界，避免陷入实现细节。",
    },
    {
        "key": "key_method",
        "dimension": "核心方法",
        "text": "作者提出的核心机制/算法洞察是什么？最关键的设计选择有哪些？",
        "rationale": "提炼可迁移的方法论与公式直觉。",
    },
    {
        "key": "evidence_results",
        "dimension": "实验证据",
        "text": "主实验与消融实验分别验证了哪些核心声明？有哪些关键定量提升？",
        "rationale": "核验结论是否扎实、增益来源是否清晰。",
    },
    {
        "key": "limits_takeaway",
        "dimension": "局限与启发",
        "text": "该方法的适用前提、计算代价或未解决的局限是什么？",
        "rationale": "识别真实落地约束与后续研究机会。",
    },
]

_active_trans_lock = threading.Lock()
_active_trans_papers: set[str] = set()
_active_map_lock = threading.Lock()
_active_map_papers: set[str] = set()


def normalize_provider(raw: str | None) -> str:
    p = (raw or "openai_compatible").strip().lower()
    if p in {"custom", "openrouter", ""}:
        return "openai_compatible"
    return p


def effective_translation_prompt(cfg: dict | None = None) -> str:
    c = cfg or config.load()
    custom = str((c.get("reader") or {}).get("translation_system_prompt") or "").strip()
    return custom if len(custom) >= 20 else DEFAULT_TRANSLATION_PROMPT


def list_all_map_questions() -> list[dict[str, Any]]:
    """Return built-in Paper Map questions followed by user-defined questions."""
    out = [
        {"key": q["key"], "dimension": q["dimension"], "text": q["text"], "rationale": q["rationale"], "user_defined": False}
        for q in DEFAULT_MAP_QUESTIONS
    ]
    con = db.connect()
    try:
        rows = con.execute(
            "SELECT question_key, dimension, text FROM reader_custom_questions ORDER BY created_at ASC"
        ).fetchall()
        for r in rows:
            out.append({
                "key": r["question_key"],
                "dimension": r["dimension"] or "自定义",
                "text": r["text"],
                "rationale": "用户自定义必问清单",
                "user_defined": True,
            })
    finally:
        con.close()
    return out


# ------------------------------------------------------------------ Unified AI Credentials & Transport

def resolve_ai_runtime(
    *,
    provider: str | None = None,
    api_base: str | None = None,
    model: str | None = None,
    api_key: str | None = None,
) -> dict[str, Any]:
    cfg = config.load()
    judge = cfg.get("llm_judge") or {}
    prov = normalize_provider(provider if provider is not None else judge.get("provider"))
    base = (api_base if api_base is not None else judge.get("api_base") or "").strip().rstrip("/")
    if not base and prov in _PROVIDER_DEFAULT_BASE:
        base = _PROVIDER_DEFAULT_BASE[prov]
    mdl = (model if model is not None else judge.get("model") or "").strip()
    key = (api_key or "").strip()
    if not key and judge.get("api_key_enc"):
        try:
            key = security.decrypt_secret(judge["api_key_enc"], aad="llm_judge_key")
        except (ValueError, InvalidTag):
            key = ""
    trusted_hosts = list(judge.get("trusted_local_hosts") or [])
    return {
        "provider": prov,
        "api_base": base,
        "model": mdl,
        "api_key": key,
        "trusted_local_hosts": trusted_hosts,
        "configured": bool(base and mdl and key),
    }


def validate_ai_base(api_base: str, trusted_local_hosts: list[str]) -> None:
    try:
        parsed = urlsplit(api_base)
        _ = parsed.port
        valid = (
            parsed.scheme in {"http", "https"}
            and bool(parsed.hostname)
            and not parsed.username
            and not parsed.password
            and not parsed.query
            and not parsed.fragment
        )
        local = taste._is_local_url(api_base, trusted_local_hosts)
        if not local:
            valid = valid and parsed.scheme == "https"
            try:
                valid = valid and ipaddress.ip_address(parsed.hostname or "").is_global
            except ValueError:
                pass
        if valid:
            return
    except ValueError:
        pass
    raise ValueError("网关地址须为 HTTPS 或明确受信任的本地 HTTP 地址，且不能含账号、查询参数或片段。")


def _check_dns_safety(api_base: str, trusted_local_hosts: list[str]) -> None:
    if taste._is_local_url(api_base, trusted_local_hosts):
        return
    parsed = urlsplit(api_base)
    addresses = socket.getaddrinfo(parsed.hostname, parsed.port or 443, type=socket.SOCK_STREAM)
    if not addresses or any(not ipaddress.ip_address(addr[4][0]).is_global for addr in addresses):
        raise ValueError("该地址指向未受信任的内部网络；如需访问本地网关请配置受信任的本地主机。")


def unwrap_json_fence(text: str) -> str:
    s = (text or "").strip()
    lines = s.splitlines()
    if len(lines) >= 3 and lines[0].strip().lower() in {"```", "```json"} and lines[-1].strip() == "```":
        return "\n".join(lines[1:-1]).strip()
    # Also extract first JSON object if model wrapped it with brief prose
    if not s.startswith("{") and not s.startswith("["):
        m = re.search(r"(\{[\s\S]*\})", s)
        if m:
            return m.group(1).strip()
    return s


def chat_completion(
    messages: list[dict[str, str]],
    *,
    runtime: dict[str, Any] | None = None,
    max_tokens: int = 2048,
    temperature: float = 0.2,
    timeout: float = 60.0,
) -> str:
    rt = runtime or resolve_ai_runtime()
    if not rt["configured"]:
        raise RuntimeError("请先在「设置 → AI 与精读引擎」中配置模型、网关地址和 API Key。")
    validate_ai_base(rt["api_base"], rt["trusted_local_hosts"])
    _check_dns_safety(rt["api_base"], rt["trusted_local_hosts"])

    endpoint = rt["api_base"]
    if not endpoint.endswith("/chat/completions"):
        endpoint = endpoint + "/chat/completions"

    payload: dict[str, Any] = {
        "model": rt["model"],
        "messages": messages,
        "temperature": temperature,
        "max_tokens": max_tokens,
        "stream": False,
    }
    with httpx.Client(timeout=timeout, follow_redirects=False, trust_env=False) as client:
        r = client.post(
            endpoint,
            headers={"Authorization": f"Bearer {rt['api_key']}", "Content-Type": "application/json"},
            json=payload,
        )
    if not r.is_success:
        raise RuntimeError(f"AI 网关返回 HTTP {r.status_code}")
    body = r.json()
    content = body["choices"][0]["message"]["content"]
    if not isinstance(content, str) or not content.strip():
        raise RuntimeError("AI 网关返回了空回复")
    return content.strip()


def probe_ai(
    *,
    provider: str | None = None,
    api_base: str | None = None,
    model: str | None = None,
    api_key: str | None = None,
) -> dict[str, Any]:
    rt = resolve_ai_runtime(provider=provider, api_base=api_base, model=model, api_key=api_key)
    saved_rt = resolve_ai_runtime()
    result = {
        "ok": False,
        "model": rt["model"],
        "api_base": rt["api_base"],
        "latency_ms": 0,
        "detail": "请先配置模型和 API 密钥。",
        "engine_llm_configured": saved_rt["configured"],
        "engine_provider": saved_rt["provider"] if saved_rt["configured"] else None,
        "ai_configured": saved_rt["configured"],
    }
    if not rt["api_base"]:
        result["detail"] = "请先配置网关地址、模型和 API 密钥。"
        return result
    validate_ai_base(rt["api_base"], rt["trusted_local_hosts"])
    if not rt["model"] or not rt["api_key"]:
        return result

    started = time.monotonic()
    try:
        reply = chat_completion(
            [{"role": "user", "content": "Reply OK."}],
            runtime=rt,
            max_tokens=12,
            temperature=0.0,
            timeout=15.0,
        )
        result["ok"] = bool(reply)
        result["detail"] = "网关连接成功，精读翻译、理解图与 AI 精排均可直接使用。"
    except httpx.TimeoutException:
        result["detail"] = "网关请求超时（15 秒），请检查网络或稍后重试。"
    except ValueError as ex:
        raise ex
    except Exception as ex:
        result["detail"] = str(ex) or "无法连接网关，请检查地址、模型和密钥。"
    finally:
        result["latency_ms"] = round((time.monotonic() - started) * 1000)
    return result


# ------------------------------------------------------------------ Bilingual Translation Worker

def translation_progress(paper_id: str) -> dict[str, int]:
    con = db.connect()
    try:
        rows = con.execute(
            "SELECT translation_status, COUNT(*) c FROM reader_blocks "
            "WHERE paper_id=? AND translation_status != 'skipped' GROUP BY translation_status",
            (paper_id,),
        ).fetchall()
    finally:
        con.close()
    counts = {r["translation_status"]: int(r["c"]) for r in rows}
    succeeded = counts.get("succeeded", 0)
    pending = counts.get("pending", 0)
    running = counts.get("running", 0)
    failed = counts.get("failed", 0)
    return {
        "eligible": succeeded + pending + running + failed,
        "succeeded": succeeded,
        "pending": pending,
        "running": running,
        "failed": failed,
    }


def _translate_batch(
    blocks: list[dict[str, Any]],
    *,
    paper_title: str,
    system_prompt: str,
    runtime: dict[str, Any],
) -> dict[str, str]:
    """Translate a small batch of adjacent blocks in one structured JSON call, with single-block fallback."""
    items = [{"id": b["block_id"], "type": b["block_type"], "text": b["source_text"][:2800]} for b in blocks]
    user_msg = (
        f"论文标题：{paper_title}\n"
        "请将以下 JSON 数组中的每个英文条目翻译为简体中文，严格保留所有 `$...$` / `$$...$$` 数学公式与引用标记。\n"
        '仅返回一个 JSON 对象，格式为 `{"translations": {"<id>": "<中文译文>", ...}}`，不要输出多余说明：\n'
        + json.dumps(items, ensure_ascii=False)
    )
    raw = chat_completion(
        [{"role": "system", "content": system_prompt}, {"role": "user", "content": user_msg}],
        runtime=runtime,
        max_tokens=min(4096, sum(len(x["text"]) for x in items) * 2 + 400),
        temperature=0.15,
        timeout=75.0,
    )
    parsed = json.loads(unwrap_json_fence(raw))
    mapping = parsed.get("translations") if isinstance(parsed, dict) else None
    if not isinstance(mapping, dict):
        if isinstance(parsed, dict):
            mapping = parsed
        else:
            raise ValueError("Invalid batch translation JSON")
    out: dict[str, str] = {}
    for b in blocks:
        val = mapping.get(b["block_id"])
        if isinstance(val, str) and val.strip():
            out[b["block_id"]] = val.strip()
    return out


def run_translation_sync(paper_id: str, *, only_missing: bool = True) -> dict[str, int]:
    """Translate pending/failed blocks for paper_id in batches and persist incrementally."""
    rt = resolve_ai_runtime()
    if not rt["configured"]:
        return {"queued": 0, "translated": 0}

    with _active_trans_lock:
        if paper_id in _active_trans_papers:
            return {"queued": 0, "translated": 0}
        _active_trans_papers.add(paper_id)

    translated_count = 0
    try:
        sys_prompt = effective_translation_prompt()
        con = db.connect()
        try:
            prow = con.execute("SELECT title FROM reader_papers WHERE paper_id=?", (paper_id,)).fetchone()
            cond = "translation_status IN ('pending', 'failed')" if only_missing else "translation_status != 'skipped'"
            todo = [
                dict(r)
                for r in con.execute(
                    f"SELECT block_id, block_type, source_text FROM reader_blocks "
                    f"WHERE paper_id=? AND {cond} ORDER BY seq ASC",
                    (paper_id,),
                )
            ]
        finally:
            con.close()

        if not prow or not todo:
            return {"queued": 0, "translated": 0}
        paper_title = prow["title"] or paper_id

        # Chunk into batches of ~5 blocks or ~3200 chars so each call is fast and streams smoothly
        batches: list[list[dict[str, Any]]] = []
        cur: list[dict[str, Any]] = []
        cur_chars = 0
        for b in todo:
            blen = len(b["source_text"] or "")
            if cur and (len(cur) >= 5 or cur_chars + blen > 3200):
                batches.append(cur)
                cur, cur_chars = [], 0
            cur.append(b)
            cur_chars += blen
        if cur:
            batches.append(cur)

        for batch in batches:
            bids = [b["block_id"] for b in batch]
            with db.writer() as con:
                q = ",".join("?" * len(bids))
                con.execute(
                    f"UPDATE reader_blocks SET translation_status='running', translation_error=NULL "
                    f"WHERE paper_id=? AND block_id IN ({q})",
                    [paper_id, *bids],
                )
            try:
                res = _translate_batch(batch, paper_title=paper_title, system_prompt=sys_prompt, runtime=rt)
            except Exception as ex:
                log.warning("Batch translate failed for %s (%s), retrying single blocks: %r", paper_id, bids, ex)
                res = {}
                for b in batch:
                    try:
                        single = chat_completion(
                            [
                                {"role": "system", "content": sys_prompt},
                                {"role": "user", "content": f"请翻译以下段落：\n\n{b['source_text'][:3000]}"},
                            ],
                            runtime=rt,
                            max_tokens=2048,
                            temperature=0.15,
                            timeout=45.0,
                        )
                        if single:
                            res[b["block_id"]] = single
                    except Exception as single_ex:
                        with db.writer() as con:
                            con.execute(
                                "UPDATE reader_blocks SET translation_status='failed', translation_error=? "
                                "WHERE paper_id=? AND block_id=?",
                                (str(single_ex)[:240], paper_id, b["block_id"]),
                            )

            with db.writer() as con:
                for b in batch:
                    bid = b["block_id"]
                    if bid in res:
                        con.execute(
                            "UPDATE reader_blocks SET translated_text=?, translation_status='succeeded', "
                            "translation_error=NULL WHERE paper_id=? AND block_id=?",
                            (res[bid], paper_id, bid),
                        )
                        translated_count += 1
                    else:
                        con.execute(
                            "UPDATE reader_blocks SET translation_status='failed', "
                            "translation_error=COALESCE(translation_error, '未返回译文') "
                            "WHERE paper_id=? AND block_id=? AND translation_status='running'",
                            (paper_id, bid),
                        )
        return {"queued": len(todo), "translated": translated_count}
    finally:
        with _active_trans_lock:
            _active_trans_papers.discard(paper_id)


def enqueue_translation(paper_id: str, *, only_missing: bool = True) -> dict[str, int]:
    rt = resolve_ai_runtime()
    if not rt["configured"]:
        raise RuntimeError("请先在「设置 → AI 与精读引擎」中配置统一 AI 模型与 API Key。")
    prog = translation_progress(paper_id)
    queued = prog["pending"] + prog["failed"] if only_missing else prog["eligible"]
    if queued <= 0:
        return {"queued": 0}
    from . import jobs
    jobs.spawn_tracked(lambda: run_translation_sync(paper_id, only_missing=only_missing), f"paperloom-trans-{paper_id[:16]}")
    return {"queued": queued}


# ------------------------------------------------------------------ Paper Map Synthesis Worker

def _build_paper_digest_context(paper_id: str, max_chars: int = 16000) -> tuple[dict[str, Any], str]:
    con = db.connect()
    try:
        prow = con.execute("SELECT title, abstract, outline_json FROM reader_papers WHERE paper_id=?", (paper_id,)).fetchone()
        blocks = [
            dict(r)
            for r in con.execute(
                "SELECT block_id, block_type, display_number, source_text FROM reader_blocks "
                "WHERE paper_id=? AND block_type IN ('SECTION', 'PARAGRAPH', 'FIGURE', 'TABLE', 'THEOREM', 'ALGORITHM', 'LIST') "
                "ORDER BY seq ASC",
                (paper_id,),
            )
        ]
    finally:
        con.close()
    if not prow:
        raise ValueError(f"Paper {paper_id} not found")
    header = f"Title: {prow['title']}\nAbstract: {prow['abstract']}\n\n"
    lines = [header]
    total = len(header)
    for b in blocks:
        prefix = f"[{b['block_id']} {b['block_type']}{(' ' + b['display_number']) if b['display_number'] else ''}] "
        snippet = (b["source_text"] or "").strip()[:520]
        if not snippet:
            continue
        line = prefix + snippet + "\n"
        if total + len(line) > max_chars:
            break
        lines.append(line)
        total += len(line)
    return dict(prow), "".join(lines)


def run_paper_map_sync(paper_id: str) -> dict[str, Any]:
    """Generate structured Paper Map (nodes, edges, summary, and answers to all questions) with evidence block IDs."""
    rt = resolve_ai_runtime()
    if not rt["configured"]:
        raise RuntimeError("请先在「设置 → AI 与精读引擎」中配置统一 AI 模型与 API Key。")

    with _active_map_lock:
        if paper_id in _active_map_papers:
            return {"status": "RUNNING"}
        _active_map_papers.add(paper_id)

    try:
        now = db.now_iso()
        with db.writer() as con:
            con.execute(
                "INSERT INTO reader_paper_maps(paper_id, status, updated_at) VALUES(?, 'RUNNING', ?) "
                "ON CONFLICT(paper_id) DO UPDATE SET status='RUNNING', error_message=NULL, updated_at=excluded.updated_at",
                (paper_id, now),
            )

        _prow, context_text = _build_paper_digest_context(paper_id)
        questions = list_all_map_questions()
        q_spec = [{"key": q["key"], "dimension": q["dimension"], "text": q["text"]} for q in questions]

        prompt = (
            "你是一位资深顶会论文审稿人与科研导师。请基于下面带 `[block_id ...]` 编号的论文内容，生成结构化中文「论文理解图（Paper Map）」。\n"
            "严格返回一个合法 JSON 对象，字段如下：\n"
            "{\n"
            '  "summary_zh": "2-3句高度凝练的中文核心总结",\n'
            '  "nodes": [\n'
            '    {"id": "n1", "node_type": "problem|method|insight|experiment|limitation", "label": "简短标题(<=18字)", '
            '"summary": "清晰深入的中文解析(50-120字，可含$...$公式)", "evidence_block_ids": ["b0003"]}\n'
            "  ],\n"
            '  "edges": [\n'
            '    {"source": "n1", "target": "n2", "relation": "针对解决|核心采用|实验验证|关键消融|受限于"}\n'
            "  ],\n"
            '  "answers": [\n'
            '    {"key": "问题key", "answer": "扎实具体的中文回答(80-180字)", "evidence_block_ids": ["b0004"]}\n'
            "  ]\n"
            "}\n"
            "要求：\n"
            "- nodes 生成 5 到 7 个核心节点，覆盖 problem → method → insight → experiment → limitation，edges 串联其因果逻辑。\n"
            "- 每个 evidence_block_ids 必须严格引用文本中真实存在的 `bXXXX` 编号。\n"
            "- answers 必须逐一回答以下全部问题：\n"
            + json.dumps(q_spec, ensure_ascii=False)
            + "\n\n论文内容：\n"
            + context_text
        )

        raw = chat_completion(
            [
                {"role": "system", "content": "你擅长将前沿学术论文提炼为严谨、有证据锚点的中文结构化知识图谱。仅输出纯 JSON。"},
                {"role": "user", "content": prompt},
            ],
            runtime=rt,
            max_tokens=3200,
            temperature=0.2,
            timeout=90.0,
        )
        data = json.loads(unwrap_json_fence(raw))
        summary_zh = str(data.get("summary_zh") or "").strip()
        nodes = [n for n in (data.get("nodes") or []) if isinstance(n, dict) and n.get("label")]
        edges = [e for e in (data.get("edges") or []) if isinstance(e, dict) and e.get("source") and e.get("target")]
        ans_by_key = {
            str(a.get("key")): a
            for a in (data.get("answers") or [])
            if isinstance(a, dict) and a.get("key")
        }

        now = db.now_iso()
        with db.writer() as con:
            con.execute(
                "INSERT INTO reader_paper_maps(paper_id, status, summary_zh, nodes_json, edges_json, error_message, updated_at) "
                "VALUES(?, 'COMPLETED', ?, ?, ?, NULL, ?) "
                "ON CONFLICT(paper_id) DO UPDATE SET status='COMPLETED', summary_zh=excluded.summary_zh, "
                "nodes_json=excluded.nodes_json, edges_json=excluded.edges_json, error_message=NULL, updated_at=excluded.updated_at",
                (paper_id, summary_zh, json.dumps(nodes, ensure_ascii=False), json.dumps(edges, ensure_ascii=False), now),
            )
            con.execute("DELETE FROM reader_map_questions WHERE paper_id=?", (paper_id,))
            for q in questions:
                a = ans_by_key.get(q["key"]) or {}
                ans_txt = str(a.get("answer") or "").strip()
                ev = [str(x) for x in (a.get("evidence_block_ids") or []) if isinstance(x, str)][:6]
                qid = f"mq_{uuid.uuid4().hex[:12]}"
                con.execute(
                    "INSERT INTO reader_map_questions("
                    "question_id, paper_id, question_key, dimension, text, rationale, answer, evidence_block_ids_json, status, updated_at) "
                    "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        qid, paper_id, q["key"], q["dimension"], q["text"], q.get("rationale") or "",
                        ans_txt, json.dumps(ev, ensure_ascii=False),
                        "COMPLETED" if ans_txt else "PENDING", now,
                    ),
                )
            con.execute("UPDATE reader_papers SET map_ready=1, updated_at=? WHERE paper_id=?", (now, paper_id))
            con.execute(
                "UPDATE paper_links SET map_ready=1, updated_at=? WHERE bound_identity='native' AND academate_paper_id=?",
                (now, paper_id),
            )
        return {"status": "COMPLETED", "nodes": len(nodes)}
    except Exception as ex:
        log.exception("Paper Map synthesis failed for %s", paper_id)
        with db.writer() as con:
            con.execute(
                "INSERT INTO reader_paper_maps(paper_id, status, error_message, updated_at) VALUES(?, 'FAILED', ?, ?) "
                "ON CONFLICT(paper_id) DO UPDATE SET status='FAILED', error_message=excluded.error_message, updated_at=excluded.updated_at",
                (paper_id, str(ex)[:300], db.now_iso()),
            )
        return {"status": "FAILED", "error": str(ex)}
    finally:
        with _active_map_lock:
            _active_map_papers.discard(paper_id)


def enqueue_paper_map(paper_id: str) -> dict[str, Any]:
    rt = resolve_ai_runtime()
    if not rt["configured"]:
        raise RuntimeError("请先在「设置 → AI 与精读引擎」中配置统一 AI 模型与 API Key。")
    now = db.now_iso()
    with db.writer() as con:
        con.execute(
            "INSERT INTO reader_paper_maps(paper_id, status, updated_at) VALUES(?, 'PENDING', ?) "
            "ON CONFLICT(paper_id) DO UPDATE SET status='PENDING', error_message=NULL, updated_at=excluded.updated_at",
            (paper_id, now),
        )
    from . import jobs
    jobs.spawn_tracked(lambda: run_paper_map_sync(paper_id), f"paperloom-map-{paper_id[:16]}")
    return {"status": "PENDING", "paper_id": paper_id}


def run_answer_map_question(question_id: str) -> None:
    con = db.connect()
    try:
        qrow = con.execute("SELECT * FROM reader_map_questions WHERE question_id=?", (question_id,)).fetchone()
    finally:
        con.close()
    if not qrow:
        return
    try:
        _prow, ctx = _build_paper_digest_context(qrow["paper_id"], max_chars=12000)
        raw = chat_completion(
            [
                {"role": "system", "content": "你是一名顶会科研助手，请基于论文内容精准回答问题，并标注引用段落编号（JSON 格式）。"},
                {
                    "role": "user",
                    "content": (
                        f"问题：{qrow['text']}\n"
                        '请返回 JSON：`{"answer": "中文回答(80-220字，可含$...$公式)", "evidence_block_ids": ["b0003"]}`。\n\n'
                        + ctx
                    ),
                },
            ],
            max_tokens=1000,
        )
        data = json.loads(unwrap_json_fence(raw))
        ans = str(data.get("answer") or raw).strip()
        ev = [str(x) for x in (data.get("evidence_block_ids") or []) if isinstance(x, str)][:6]
        with db.writer() as con:
            con.execute(
                "UPDATE reader_map_questions SET answer=?, evidence_block_ids_json=?, status='COMPLETED', updated_at=? "
                "WHERE question_id=?",
                (ans, json.dumps(ev, ensure_ascii=False), db.now_iso(), question_id),
            )
    except Exception as ex:
        with db.writer() as con:
            con.execute(
                "UPDATE reader_map_questions SET answer=?, status='FAILED', updated_at=? WHERE question_id=?",
                (f"回答失败：{ex}", db.now_iso(), question_id),
            )


def run_map_followup(followup_id: str) -> None:
    con = db.connect()
    try:
        frow = con.execute("SELECT * FROM reader_map_followups WHERE followup_id=?", (followup_id,)).fetchone()
        mrow = con.execute("SELECT nodes_json FROM reader_paper_maps WHERE paper_id=?", (frow["paper_id"],)).fetchone() if frow else None
    finally:
        con.close()
    if not frow:
        return
    node_ctx = ""
    if mrow:
        for n in json.loads(mrow["nodes_json"] or "[]"):
            if n.get("id") == frow["node_id"]:
                node_ctx = f"节点：{n.get('label')} — {n.get('summary')}\n"
                break
    try:
        _prow, ctx = _build_paper_digest_context(frow["paper_id"], max_chars=10000)
        ans = chat_completion(
            [
                {"role": "system", "content": "你是一名科研论文精读导师，请用清晰深入的中文直接回答追问，保留必要的 LaTeX 公式 `$...$`。"},
                {"role": "user", "content": f"{node_ctx}追问：{frow['question']}\n\n论文节选：\n{ctx}"},
            ],
            max_tokens=1000,
        )
        with db.writer() as con:
            con.execute(
                "UPDATE reader_map_followups SET answer=?, status='COMPLETED' WHERE followup_id=?",
                (ans, followup_id),
            )
    except Exception as ex:
        with db.writer() as con:
            con.execute(
                "UPDATE reader_map_followups SET answer=?, status='FAILED' WHERE followup_id=?",
                (f"追问回答失败：{ex}", followup_id),
            )


# ------------------------------------------------------------------ Contextual Annotation AI Q&A

def run_annotation_qa(annotation_id: str, question_text: str) -> None:
    con = db.connect()
    try:
        arow = con.execute("SELECT * FROM reader_annotations WHERE annotation_id=?", (annotation_id,)).fetchone()
        if not arow:
            return
        pid = arow["paper_id"]
        prow = con.execute("SELECT title, abstract FROM reader_papers WHERE paper_id=?", (pid,)).fetchone()
        brow = con.execute(
            "SELECT seq, source_text, translated_text FROM reader_blocks WHERE paper_id=? AND block_id=?",
            (pid, arow["block_id"]),
        ).fetchone()
        neighbors = []
        if brow:
            neighbors = [
                r["source_text"]
                for r in con.execute(
                    "SELECT source_text FROM reader_blocks WHERE paper_id=? AND seq BETWEEN ? AND ? ORDER BY seq",
                    (pid, max(1, int(brow["seq"]) - 2), int(brow["seq"]) + 2),
                )
            ]
    finally:
        con.close()

    with db.writer() as con:
        con.execute("UPDATE reader_annotations SET ai_status='running', updated_at=? WHERE annotation_id=?", (db.now_iso(), annotation_id))

    try:
        ctx_parts = [f"论文标题：{prow['title'] if prow else pid}"]
        if prow and prow["abstract"]:
            ctx_parts.append(f"摘要：{prow['abstract'][:800]}")
        if neighbors:
            ctx_parts.append("相关上下文段落：\n" + "\n---\n".join(n[:1000] for n in neighbors if n))
        if arow["exact_quote"]:
            ctx_parts.append(f"读者划选片段：\n> {arow['exact_quote']}")
        ctx_parts.append(f"读者提问：{question_text}")

        ans = chat_completion(
            [
                {
                    "role": "system",
                    "content": (
                        "你是一名顶尖科研论文精读助手。请结合论文上下文和读者划选片段，用严谨、清晰、直击要害的中文回答问题。"
                        "数学表达式请使用标准 `$...$` 或 `$$...$$` LaTeX 语法。"
                    ),
                },
                {"role": "user", "content": "\n\n".join(ctx_parts)},
            ],
            max_tokens=1400,
            temperature=0.2,
        )
        with db.writer() as con:
            con.execute(
                "UPDATE reader_annotations SET ai_answer=?, ai_status='succeeded', updated_at=? WHERE annotation_id=?",
                (ans, db.now_iso(), annotation_id),
            )
    except Exception as ex:
        with db.writer() as con:
            con.execute(
                "UPDATE reader_annotations SET ai_answer=?, ai_status='failed', updated_at=? WHERE annotation_id=?",
                (f"AI 回答失败：{ex}", db.now_iso(), annotation_id),
            )
