import sys

# Windows 控制台默认 GBK，日志里的 emoji 会抛 UnicodeEncodeError；这里只把
# 无法编码的字符替换掉，不改编码本身。
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(errors="replace")
    except Exception:
        pass

from flask import Flask
from flask_cors import CORS
from config import Config
from routes.product_routes import bp as product_bp
from routes.purchases_routes import bp as purchases_bp
from routes.chat_routes import bp as chat_bp
from routes.asr_routes import bp as asr_bp
from routes.log_routes import bp as log_bp
from routes.sales_routes import bp as sales_bp
from response import success
from dao import product_dao
from services import logbus, rag_services
app = Flask(__name__)
CORS(app, resources={r"/api/*": {"origins": "*"}})

# 接管 stdout：之后所有 print 都会进前端日志面板（业务代码不用改）
if Config.LOG_TEE:
    logbus.install(console=Config.LOG_CONSOLE)

app.register_blueprint(product_bp)
app.register_blueprint(chat_bp)
app.register_blueprint(sales_bp)
app.register_blueprint(purchases_bp)
app.register_blueprint(asr_bp)
app.register_blueprint(log_bp)

# 上传音频的上限（聊天 JSON 很小，不受影响）
app.config["MAX_CONTENT_LENGTH"] = 8 * 1024 * 1024

def _boot_check():
    """启动自检：同步索引 + 报告标签覆盖率。任何异常都不阻止启动。"""
    # 动作日志表：旧库自动补齐（幂等），不手动跑 SQL 也能用
    try:
        from dao import conversation_dao as _cd
        _cd.ensure_table()
    except Exception as e:
        print(f"[自检] action_logs 建表失败（历史日志不可用）: {e}")
    try:
        rows = product_dao.query_products()
        import time as _t
        _t0 = _t.time()
        changed = rag_services.init_product([{
            "id": r["id"], "name": r["name"], "category": r.get("category"),
            "tags": r.get("tags"), "description": r.get("description"),
        } for r in rows])
        _cost = (_t.time() - _t0) * 1000
        if changed:
            print(f"[自检] 向量索引增量更新 {changed} 条（{_cost:.0f}ms）")
        else:
            print(f"[自检] 向量索引已是最新（{len(rows)} 条，{_cost:.0f}ms）")

        missing = [r["name"] for r in rows if not (r.get("description") or "").strip()]
        total = len(rows)
        if missing:
            print(f"[自检] ⚠️ {len(missing)}/{total} 个商品缺描述，语义检索对它们无效：")
            for n in missing[:5]:
                print(f" - {n}" + (" …" if len(missing) > 5 else ""))
            print(f"   补全命令：cd backend && python scripts/auto_tag.py")
        else:
            print(f"[自检]{total}/{total} 个商品都有描述，语义检索完整")
    except Exception as e:
        print(f"[自检] RAG 初始化失败，降级为纯 SQL 模式: {e}")

    # 店铺知识库：与商品库分开建索引（kb_v2），失败不影响商品功能
    try:
        from services import kb_service as _kb
        _n = _kb.index()
        print(f"[自检] 知识库索引更新 {_n} 块" if _n else "[自检] 知识库已是最新")
    except Exception as e:
        print(f"[自检] 知识库索引失败（不影响商品功能）: {e}")

with app.app_context():
    _boot_check()

# 语音模型后台预热（不阻塞启动）
if Config.ASR_ENABLED:
    import threading as _th
    from services import asr_service as _asr
    _th.Thread(target=_asr.preheat, daemon=True).start()

@app.route("/api/health")
def health():
    stats = {"products": 0, "with_description": 0}
    try:
        rows = product_dao.query_products()
        stats["products"] = len(rows)
        stats["with_description"] = sum(
            1 for r in rows if (r.get("description") or "").strip())
    except Exception as e:
        stats["error"] = str(e)
    rag_stats = {"ok": False}
    try:
        col = rag_services._get()
        rag_stats = {"ok": True, "vectors": col.count()}
    except Exception as e:
        rag_stats["error"] = str(e)
    return success(data={"service": "NLPilot running",
                         "data_quality": stats, "rag": rag_stats})


# ---------------- 托管前端（可选）----------------
# 前端构建产物在 frontend/dist/frontend/browser。
# 存在就一起提供：这样演示只开一个进程、一个网址，刷新/深链接都不会 404。
import os as _os
from flask import send_from_directory as _send

_DIST = _os.path.normpath(_os.path.join(
    _os.path.dirname(_os.path.abspath(__file__)),
    "..", "frontend", "dist", "frontend", "browser"))


def _has_dist():
    return _os.path.isfile(_os.path.join(_DIST, "index.html"))


@app.route("/")
def index():
    if not _has_dist():
        return ("前端还没构建：在 frontend/ 下执行 npm run build，然后刷新本页", 503)
    return _send(_DIST, "index.html")


@app.route("/<path:path>")
def spa(path):
    # /api/* 由蓝图处理，不会走到这里；这里只兜前端路由和静态文件
    if path.startswith("api/"):
        return error("接口不存在", code=404)
    full = _os.path.normpath(_os.path.join(_DIST, path))
    if full.startswith(_DIST) and _os.path.isfile(full):
        return _send(_DIST, path)
    # 其余路径一律回 index.html（SPA 深链接）
    return index()


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=Config.PORT, debug=Config.DEBUG)