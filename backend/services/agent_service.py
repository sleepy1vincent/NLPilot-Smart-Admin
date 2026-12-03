"""Agent 执行层
对外只有两个函数
----------------
    run_once(msg, history)  单步（多个 tool_calls 时只执行第一个）
    run_loop(msg, history)  多步；一次响应里的多个 tool_calls 会按顺序批量执行
返回协议
============================================
    {
      "call":     dict,          工具决策，具体内容由对话层决定
      "result":   dict,          最后一次工具返回值；没执行为 {"ok":False,"kind":"none"}
      "steps":    list,          每一步的记录
      "reply":    str,           ai的实际回复（胡说八道/实际总结）
      "executed": int,           真正执行成功的工具次数
    }
    steps 每条三选一：
        {"step": int, "tool": str, "args": dict, "ok": True,  "result": dict}   执行成功
        {"step": int, "tool": str, "args": dict, "ok": False}                   执行失败
        {"step": int, "tool": str, "args": dict, "skipped": str}                被拦下（重复调用 / 写预算）
"""
import json
import time

from config import Config
from services import nlu_service, product_service, guard_service, reply_templates, timing
from dao import sales_dao
# 多步循环上限
MAX_STEPS = 5
# 只读工具
READ_ONLY = {
    "query_products",
    "recommend_products",
    "discount_candidates",
    "query_sales",
    "sales_report",
    "query_purchases",
    "search_knowledge",
}
#封装对话结果
def _none_result() -> dict:
    """没有执行任何工具时的"事实通道"内容。"""
    return {"ok": False, "kind": "none", "executed": False}
#单商品查询补上日均销量和可售天数：换算是确定性的，不该让模型算
def _enrich(result: dict) -> dict:
    data = result.get("data")
    if not isinstance(data, list) or len(data) != 1:
        return result
    row = data[0]
    if not isinstance(row, dict) or "stock" not in row or not row.get("name"):
        return result
    sold = sales_dao.total_sold(product_name=row["name"], days=30)
    daily = round(sold / 30, 2)
    row["daily_sold"] = daily
    row["days_left"] = round(row["stock"] / daily) if daily > 0 else None
    return result
#判断ai是否是文字的需要确认或者拒绝执行
def _dialog_text(call: dict):
    tool = call.get("tool")
    args = call.get("args") or {}
    if tool == "clarify":
        return reply_templates.render_clarify(args.get("slots", ""), args.get("candidates", ""))
    if tool == "refuse":
        return reply_templates.render_refuse(args.get("reason", ""))
    return None
#兜底函数，没用工具时候的返回
def _no_tool_text(call: dict) -> str:
    if call.get("kind") == "error":
        return call.get("message") or reply_templates.FALLBACK
    return reply_templates.FALLBACK
#打包函数——封装（llm的决策、最后一次结果、llm的回复、执行次数、每步记录）
def _pack(call, result, reply, executed, steps=None) -> dict:
    """统一返回结构。

    只有一条 `steps` 记录每一步；不再有 trace/results 两条平行数组
    （它们前三个字段完全重复，只是一个记 ok、一个记 result）。
    """
    return {
        "call": call or {},
        "result": result or _none_result(),
        "reply": reply,
        "executed": executed,
        "steps": steps or [],
    }


BLOCKED = "抱歉，这句我还没能处理。可以换个说法，或直接告诉我商品名、要查的指标。"


def _fallback_reply(result: dict, executed: int) -> str:
    """模型没给总结时，用最后一条工具结果说一句人话，绝不返回空串。"""
    if not executed:
        return reply_templates.FALLBACK
    if isinstance(result, dict):
        msg = (result.get("message") or "").strip()
        if msg:
            return msg
        for key in ("data", "first"):
            rows = result.get(key)
            if rows and isinstance(rows[0], dict):
                row = rows[0]
                name = row.get("name") or row.get("product_name")
                stock = row.get("stock")
                if name and stock is not None:
                    return f"{name} 当前库存 {stock} 件。"
                if name:
                    return f"查到 {name}。"
    return "已完成查询，但没有生成总结。"


def _cancelled_pack(executed: int = 0, steps: list | None = None) -> dict:
    """用户中途点停止：保留已执行的步骤，明确告诉前端这轮没跑完。"""
    return {**_pack({}, _none_result(), "已停止本次操作（后面的步骤没有再执行）。",
                     executed, steps or []), "cancelled": True}
#压缩上文总结(收到的结果、最大容量、最大字符数）
def _shrink(result: dict, max_items: int = 10, max_chars: int = 2000) -> str:
    #如果不是字典类型，则直接说明是文本返回，直接返回
    if not isinstance(result, dict):
        return str(result)[:max_chars]
    out = {}
    for k, v in result.items():
        #如果是多条，则截取部分
        if isinstance(v, list):
            out[k] = v[:max_items]
            if len(v) > max_items:
                out["_note"] = f"共 {len(v)} 条，只显示前 {max_items} 条"
        #如果是一条，则截取一般
        elif isinstance(v, str) and len(v) > 200:
            out[k] = v[:200] + "…"
        else:
            out[k] = v
    # message 是给用户的文案：有明细时模型看数据就够，别让它读文案（防照抄指令）
    if "data" in out or "first" in out:
        out.pop("message", None)
    #将字典类型转为字符串
    s = json.dumps(out, ensure_ascii=False, default=str)
    return s if len(s) <= max_chars else s[:max_chars] + "…（已截断）"
def run_once(msg: str, history: list | None = None, cancel=None, on_step=None) -> dict:
    """单步：模型决策一次→执行一次→结束。
    这就是多步循环的 max_steps=1 特例，只是不产生"观察回灌"。
    """
    if cancel is not None and cancel.is_set():
        return _cancelled_pack()
    #发送给模型端信息
    call = nlu_service.recognize(msg, history=history, cancel=cancel)
    #输出内容经过幻觉守卫处理，主要用来区分模型是否真的调用了工具
    decision = guard_service.inspect(call)
    tool = decision["tool"]
    #ai明确拒绝或者反问
    dialog = _dialog_text(call)
    if dialog is not None:
        step = {"step": 1, "tool": tool, "args": call.get("args") or {}, "ok": False}
        if on_step:
            on_step(step)
        return _pack(call, _none_result(), dialog, 0, [step])
    #并没有任何调用
    if not decision["executed"]:
        # 没有工具调用 ⇒ 没有任何可陈述的事实（闲聊也应由 refuse 工具表达）
        return _pack(call, _none_result(), _no_tool_text(call), 0, [])
    if cancel is not None and cancel.is_set():
        return _cancelled_pack()
    #没用明显则交由工具端
    _tool_t0 = time.perf_counter()
    result = _enrich(product_service.handle(call))
    timing.add("tool_ms", (time.perf_counter() - _tool_t0) * 1000)
    step = {"step": 1, "tool": tool, "args": call.get("args") or {},
            "ok": bool(result.get("ok"))}
    if on_step:
        on_step(step)
    #如果工具调取中需要确认选项
    if result.get("need_confirm") or result.get("need_clarify"):
        return _pack(call, {**result, "kind": "none", "executed": False},
                     result.get("message", ""), 0, [step])
    result.setdefault("kind", "tool")
    #记录已经执行过一遍
    executed = 1 if result.get("ok") else 0
    if executed:
        step["result"] = result
    return _pack(call, result, "", executed, [step])
#多步函数
def _kb_block(hits: list) -> str:
    """把预检索到的资料拼成一段系统上下文（不是答案，只是备料）。"""
    body = "\n\n".join(
        f"[{i + 1}]《{h['title']} · {h['section']}》\n{h['text']}"
        for i, h in enumerate(hits)
    )
    return ("【已检索资料（系统预取，可能相关，不是答案）】\n" + body + "\n\n"
            "涉及做法/政策时据此回答，并标注《标题 · 小节》；"
            "资料已经检索过，不要再调用 search_knowledge；"
            "商品的价格、库存、销量必须调用工具查，资料里的示例数字不能当真实数据。")


def run_loop(msg: str, history: list | None = None, max_steps: int = MAX_STEPS,
             cancel=None, on_step=None, kb_hits: list | None = None) -> dict:
    """多步：决策 → 执行 → 观察回灌 → 再决策……直到模型收尾或触顶。
六个出口：
      1. 模型不调工具       → 文字作为总结
      2. 同名同参重复       → 停（防原地打转）
      3. 本轮已写过一次      → 再要写就停（防一次请求连写多笔）
      4. need_confirm       → 立刻交前端弹窗
      5. need_clarify       → 立刻反问用户
      6. 步数用尽           → 用最后一次工具结果收口

注意：写操作成功 **不会** 结束循环（否则"创建 X，再推荐 Y"只能做一半）；
改用"写预算"——整轮最多成功写一次，之后的写请求被掐断，只读的照常执行。
    """
    #压缩上文
    messages = nlu_service.build_messages(msg, history)
    # 预检索的资料放在 system 之后：模型看得到，但工具照样全开
    if kb_hits:
        messages.insert(1, {"role": "system", "content": _kb_block(kb_hits)})

    steps, seen = [], set()

    def emit(item):
        steps.append(item)
        if on_step:
            try:
                on_step(item)
            except Exception as e:
                print(f"[stream] on_step 失败: {e}")
        return item

    executed = 0
    grounding_nudged = False
    skip_nudged = False
    # 上一轮用户原话：省略式追问（"那价格呢"）补提示时带上，模型才知道查谁
    prev_user = ""
    for _m in reversed(history or []):
        if _m.get("role") == "user":
            prev_user = (_m.get("content") or "").strip()[:60]
            break
    # 上一轮已经把资料查出来了：记账一条，前端/评测都看得到
    if kb_hits:
        emit({"step": 1, "tool": "search_knowledge", "args": {"query": msg}, "ok": True,
              "result": {"ok": True, "internal": True, "count": len(kb_hits),
                         "data": kb_hits, "message": ""}})
        executed += 1
    #记录是否已经进行一次写操作了
    write_done = False
    #记录上次内容
    last_call, last_result = {}, None

    for step in range(max_steps):
        if cancel is not None and cancel.is_set():
            return _cancelled_pack(executed, steps)
        # 只在“本轮还没调用过任何工具”时强制重试；调用过之后（含失败）的文字就是总结。
        # 用 steps 而不是 executed：调了但失败也算“调用过”，不能再逼它重复调。
        call = nlu_service.recognize(messages, max_retries=2,
                                   retry_text=(len(steps) == 0), cancel=cancel)
        decision = guard_service.inspect(call)

        #模型决定直接说话
        if not decision["executed"]:
            text = (call.get("message") or "").strip()[:500]
            # 本轮已经调过工具（含预检索）：这段文字当总结
            if executed:
                return _pack(last_call, last_result, text or _no_tool_text(call),
                             executed, steps)
            # 一步都没调：不许直接陈述事实，先补一句提示，再给一轮机会
            if not grounding_nudged:
                grounding_nudged = True
                print(f"[agent] 没有调用任何工具，要求先查：{text[:60]}")
                messages.append({
                    "role": "user",
                    "content": ("（系统）停止直接回答。" +
                                (f"上一轮用户问的是：{prev_user}。" if prev_user else "") +
                                "请立刻调用工具：商品用 query_products，进货用 query_purchases，"
                                "销售用 query_sales，运营做法用 search_knowledge；拿到结果再回答。"),
                })
                continue
            return _pack(last_call, last_result, BLOCKED, executed, steps)

        last_call = call
        tool, args = decision["tool"], call.get("args") or {}
        # 一次响应里可能带多个工具调用；没有就退回单条
        batch = call.get("calls") or [{"tool": tool, "args": args}]

        #大模型要求clarify / refuse（对话动作不和工具混跑，先处理）
        dialog = _dialog_text(call)
        if dialog is not None:
            emit({"step": len(steps) + 1, "tool": tool, "args": args, "ok": False})
            return _pack(call, _none_result(), dialog, executed, steps)

        # 一轮最多执行 4 个：再多就是模型在扫库，没意义还压 DB
        # 按调用顺序逐个处理：跳过的当场记账，执行完的也当场记账，步骤号才不乱
        results = []
        for c in batch[:4]:
            if cancel is not None and cancel.is_set():
                return _cancelled_pack(executed, steps)
            c_tool, c_args = c["tool"], c.get("args") or {}
            key = (str(c_tool), json.dumps(c_args, sort_keys=True, ensure_ascii=False, default=str))
            if key in seen:
                emit({"step": len(steps) + 1, "tool": c_tool, "args": c_args,
                      "skipped": "重复调用"})
                continue
            if c_tool not in READ_ONLY and write_done:
                emit({"step": len(steps) + 1, "tool": c_tool, "args": c_args,
                      "skipped": "本轮已执行过写操作，不再重复写"})
                continue
            seen.add(key)
            _tool_t0 = time.perf_counter()
            result = _enrich(product_service.handle(
                {"kind": "tool", "tool": c_tool, "args": c_args}))
            timing.add("tool_ms", (time.perf_counter() - _tool_t0) * 1000)
            ok = bool(result.get("ok"))
            entry = {"step": len(steps) + 1, "tool": c_tool, "args": c_args, "ok": ok}
            if ok:
                executed += 1
                entry["result"] = result
            emit(entry)
            last_result = result
            results.append((c, result))
            # 工具提问或反问：交给前端，本批剩余的不再执行
            if result.get("need_confirm") or result.get("need_clarify"):
                return _pack(c, {**result, "kind": "none", "executed": False},
                             result.get("message", ""), executed, steps)
            if c_tool not in READ_ONLY and ok:
                write_done = True

        # 整批都被跳过（重复调用 / 写预算）：先提示一句让模型用已有结果收口
        if not results:
            if skip_nudged:
                break
            skip_nudged = True
            messages.append({
                "role": "user",
                "content": "（系统）这些调用刚做过、或本轮不能再写。请直接用已有结果回答，不要重复调用。",
            })
            continue

        # 观察回灌：一条 assistant（本批全部调用）+ 每条工具一个 tool 结果
        messages.append({
            "role": "assistant", "content": "",
            "tool_calls": [
                {"id": f"call_{i}", "type": "function",
                 "function": {"name": c["tool"], "arguments": c.get("args") or {}}}
                for i, (c, _) in enumerate(results)
            ],
        })
        for i, (c, r) in enumerate(results):
            messages.append({
                "role": "tool", "tool_call_id": f"call_{i}",
                "tool_name": c["tool"], "content": _shrink(r),
            })
        # 知识类结果：直接做一次不带工具的总结，模型想再调也没得调
        if any(r.get("internal") for _, r in results):
            reply = nlu_service.summarize(messages, cancel=cancel)
            return _pack(last_call, last_result, reply, executed, steps)

        # 业务工具：允许继续多步，同时提示别重复调同一个
        messages.append({
            "role": "user",
            "content": "（系统）先核对用户问题里的每一项是否都已有数据：缺哪项就继续调用对应工具，"
                       "不要只用一句话打发；全部齐了再用中文回答，先给结论、不要复述原文。"
                       "不要重复调用同一个工具。",
        })

    # 收口：没有模型的总结，就用最后一次工具结果当事实
    result = last_result or _none_result()
    result.setdefault("kind", "tool" if executed else "none")
    return _pack(last_call, result, _fallback_reply(result, executed), executed, steps)
