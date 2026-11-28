"""对话接口层

返回协议（POST /api/chat）
==========================
    请求（conversation_id 可省略，省略则新建会话）
        {"message": "...", "conversation_id": 12}

    响应（HTTP 恒 200，业务结果放 data 里）
        {
          "code":    200,
          "message": str,          与 data.reply 同义，给不读 data 的调用方用
          "data": {
            "conversation_id": int,      会话 id，前端存下来，下次带上
            "call":     dict,            最后一次**工具**决策（见 nlu_service 协议）
            "result":   dict,            最后一次工具返回值
            "results":  list,            每一步工具返回值（多步时长度 >1）
            "reply":    str,             对话通道：模板话术 / 多步总结
            "executed": int,             真正执行成功的工具次数
            "trace":    list,            每步记录 {step, tool, args, ok}
          }
        }

会话接口
========
    GET    /api/conversations         → data: [{id, title, count, last_update}]
    GET    /api/conversations/<id>    → data: {id, last_update, messages:[{id, role, content, at}]}
    DELETE /api/conversations/<id>    → data: {affected: N}

POST /api/chat/cancel
======================
     {request_id} → data:{cancelled: bool}
     前端点「停止」时调用；执行线程在下一个检查点收尾，已执行的步骤保留

POST /api/chat/confirm
======================
    成功 → data: {affected: N}，message: "已删除：X" / "已更改X价格为Y"
    失败 → HTTP 400/404/409，data: null，message: 原因
           （删除影响 0 行 → 409；价格本来就是该值 → 200 但 affected=0）
"""
import uuid

from flask import Blueprint, request

from config import Config
from services import agent_service, rag_services, cancel_service
from response import success, error
from dao import product_dao, conversation_dao

bp = Blueprint("chat", __name__, url_prefix="/api")


@bp.route("/chat", methods=["POST"])
def chat():
    body = request.get_json(silent=True) or {}
    msg = (body.get("message") or "").strip()
    conv_id = body.get("conversation_id")
    if not msg:
        return error("message 不能为空", code=400)

    try:
        conv_id = int(conv_id) if conv_id else conversation_dao.create()
    except (TypeError, ValueError):
        return error("conversation_id 不合法", code=400)
    #获取历史
    history = conversation_dao.history(conv_id, turns=6)
    request_id = (body.get("request_id") or "").strip() or uuid.uuid4().hex
    cancel_ev = cancel_service.begin(request_id)
    try:
        if Config.CHAT_LOOP:
            payload = agent_service.run_loop(msg, history, cancel=cancel_ev)
        else:
            payload = agent_service.run_once(msg, history, cancel=cancel_ev)
    finally:
        cancel_service.finish(request_id)
    #读取模型回复
    shown = payload.get("reply") or payload["result"].get("message") or ""
    #如果没有回复则加上默认值
    if not shown and payload.get("executed"):
        shown = "（已执行）"
    try:
        conversation_dao.add_message(conv_id, "user", msg)
        if shown:
            conversation_dao.add_message(conv_id, "ai", shown)
        # 动作日志落库：历史会话也能看到"AI 干了什么"
        conversation_dao.add_actions(conv_id, payload.get("steps") or [])
    except Exception as e:
        print(f"[会话] 记录失败 conv={conv_id}: {e}")

    payload["conversation_id"] = conv_id
    payload["request_id"] = request_id
    return success(data=payload, message=shown or "（无回复）")


@bp.route("/chat/cancel", methods=["POST"])
def cancel_chat():
    """停止正在跑的这一轮（前端带同一个 request_id）。"""
    body = request.get_json(silent=True) or {}
    rid = (body.get("request_id") or "").strip()
    if not rid:
        return error("request_id 不能为空", code=400)
    hit = cancel_service.cancel(rid)
    return success(data={"cancelled": hit}, message="已停止" if hit else "这轮已经结束")


@bp.route("/conversations", methods=["GET"])
def list_conversations():
    return success(data=conversation_dao.list_conversations(), message="ok")


@bp.route("/conversations/<int:conv_id>", methods=["GET"])
def get_conversation(conv_id):
    data = conversation_dao.get_conversation(conv_id)
    if not data:
        return error("会话不存在", code=404)
    return success(data=data, message="ok")


@bp.route("/conversations/<int:conv_id>", methods=["DELETE"])
def delete_conversation(conv_id):
    rows = conversation_dao.delete(conv_id)
    if rows == 0:
        return error("会话不存在", code=404)
    return success(data={"affected": rows}, message="已删除对话")

    message = payload.get("reply") or payload["result"].get("message", "")
    return success(data=payload, message=message)


@bp.route("/chat/confirm", methods=["POST"])
def chat_confirm():
    body = request.get_json(silent=True) or {}
    action = body.get("action")
    target = (body.get("target") or "").strip()
    data = body.get("data")
    conv_id = body.get("conversation_id")

    def _log_confirm(msg: str, tool: str, payload: dict) -> None:
        """确认类写操作也要进动作日志（否则历史回放少了真正改数据的那一步）。"""
        try:
            cid = int(conv_id) if conv_id is not None else None
        except (TypeError, ValueError):
            cid = None
        if not cid:
            return
        try:
            conversation_dao.add_actions(cid, [
                {"step": 0, "tool": tool, "args": payload,
                 "ok": True, "result": {"ok": True, "message": msg}},
            ])
        except Exception as e:
            print(f"[会话] 确认动作日志写入失败 conv={cid}: {e}")

    if not action or not target:
        return error("缺少 action 或 target", code=400)

    if action == "delete":
        product = product_dao.get_by_name(target)
        if not product:
            return error(f"商品 {target} 不存在", code=404)
        rows = product_dao.delete_product(target)
        # 影响 0 行 = 实际没删掉，不能报"已删除"
        if rows == 0:
            return error(f"{target} 删除失败（可能已被删除）", code=409)
        try:
            rag_services.delete_products([product["id"]])
        except Exception as e:
            print(f"[RAG] 删除同步失败 id={product['id']}: {e}")
        _log_confirm(f"已删除：{target}", "delete_product", {"name": target})
        return success(data={"affected": rows}, message=f"已删除：{target}")
    if action == "discount" and isinstance(data, int | float) and not isinstance(data, bool):
        rows = product_dao.update_product(target, {"price": data})
        # 影响 0 行 = 价格本来就是这个值，不能报"已更改"
        if rows == 0:
            return success(data={"affected": 0},
                           message=f"{target} 的价格已经是 {data}，未做修改")
        _log_confirm(f"已更改{target}价格为{data}", "update_product",
                     {"name": target, "price": data})
        return success(data={"affected": rows}, message=f"已更改{target}价格为{data}")
    return error(f"不支持的确认操作：{action}", code=400)
