"""NLPilot Agent 评测（重构版）

一句话：**能自动判的自动判，判不了的交人工；对的只占一行，错的展开思考过程。**

用法
----
    cd backend
    python tests/agent_eval.py                 # 默认 dry-run；TTY 下交互复核开放题
    python tests/agent_eval.py --no-review     # 不交互，开放题写入待复核队列
    python tests/agent_eval.py --set enhanced   # 跑增强测试集
    python tests/agent_eval.py --set all        # 两套都跑
    python tests/agent_eval.py --only 推荐     # 只跑某一类（匹配 id / 分类 / 问题）
    python tests/agent_eval.py --max 10        # 先跑 10 条冒烟
    python tests/agent_eval.py --verbose       # 失败时打印更多日志
    python tests/agent_eval.py --json out.json # 导出完整报告
    python tests/agent_eval.py --live          # 真的执行写操作（会改库，慎用！）

判定方式
--------
    自动判：工具是否选对、参数是否填对、结果条数/商品名、多步链路与步数、
            写操作是否走“提案-确认”、回答里是否说到了工具返回的真实数字、
            知识回答是否带《文件 · 小节》引用、回答与“预想答案”的相似度
    人工判：推荐是否贴切、知识回答是否切题、经营建议是否靠谱（用例里标 manual）
    环境错：MySQL / ChromaDB / Ollama 掉链子导致的请求失败，单独标记、不计入准确度

为什么默认 dry-run
------------------
评测要能反复跑。写操作如果真执行，每跑一次就改一遍库存和销售记录。
默认把 create/update/record_sale/record_purchase 换成**同形的假成功**
（含 new_stock / affected / message），只记录不落库；
删除/打折本来只返回提案，照常执行。
"""
from __future__ import annotations

import argparse
import os
import sys
import time

_BACKEND = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _BACKEND not in sys.path:
    sys.path.insert(0, _BACKEND)

_DEFAULT_BASELINE = 0.80
_SET_LABELS = {"basic": "初级", "enhanced": "增强", "all": "初级 + 增强"}

# 这些错误来自环境（MySQL / ChromaDB / Ollama），不能算成“模型答错”
_INFRA_HINTS = (
    "readonly database", "rustbindingsapi", "operationalerror", "internalerror",
    "interfaceerror", "connection refused", "connectionerror", "connection reset",
    "chromadb", "sqlite", "lost connection", "timed out", "timeout",
)


def _is_infra_error(message: str) -> bool:
    low = (message or "").lower()
    return any(hint in low for hint in _INFRA_HINTS)


def _reconfigure_stdout() -> None:
    """Windows 控制台默认 GBK，emoji 会抛 UnicodeEncodeError。"""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except Exception:
            pass


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="NLPilot Agent 评测：自动判定 + 人工复核开放题")
    parser.add_argument("--live", action="store_true",
                        help="真的执行写操作（会改库，慎用）")
    parser.add_argument("--verbose", action="store_true",
                        help="失败时打印更多后端日志")
    parser.add_argument("--review", dest="review", action="store_true", default=None,
                        help="强制交互式人工复核")
    parser.add_argument("--no-review", dest="review", action="store_false",
                        help="不交互，开放题写入待复核队列")
    parser.add_argument("--set", dest="set", default="basic",
                        choices=("basic", "enhanced", "all"),
                        help="测试集：basic=初级（默认），enhanced=增强，all=两套")
    parser.add_argument("--only", default="",
                        help="只跑匹配的用例（逗号分隔，匹配 id/分类/问题/多轮原文）")
    parser.add_argument("--max", type=int, default=0, help="最多跑多少条")
    parser.add_argument("--sim-threshold", type=float, default=None,
                        help="回答相似度阈值（默认 0.68）")
    parser.add_argument("--no-embed", action="store_true",
                        help="不用向量相似度，退回字面相似度")
    parser.add_argument("--baseline", type=float, default=_DEFAULT_BASELINE,
                        help="通过基线（默认 0.80）")
    parser.add_argument("--json", default="", help="把完整报告写到这个路径")
    return parser


def _select(loader_cases, only: str, limit: int):
    cases = list(loader_cases)
    keys = [k.strip().lower() for k in only.split(",") if k.strip()]
    if keys:
        def _hay(case) -> list[str]:
            return ([case.id.lower(), case.tag.lower(), case.msg.lower()]
                    + [t.lower() for t in case.turns])

        cases = [c for c in cases
                 if any(k in text for k in keys for text in _hay(c))]
    if limit and limit > 0:
        cases = cases[:limit]
    return cases


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    _reconfigure_stdout()
    started = time.time()

    from evalkit.cases import CASE_SETS
    from evalkit.judge import Check, Verdict, judge
    from evalkit.report import (Record, queue_manual, render_error, render_fail,
                                render_manual_block, render_pass, render_pending,
                                render_review_intro, render_summary, save_failures,
                                save_json)
    from evalkit.runner import EvalRunner
    from evalkit.similarity import SimModel

    cases = _select(CASE_SETS[args.set], args.only, args.max)
    if not cases:
        print("[错误] 没有匹配的用例，检查 --only / --max")
        return 2

    runner = EvalRunner(live=args.live)
    try:
        info = runner.boot()
    except ModuleNotFoundError as exc:
        # 最常见：用系统 py/python 跑，依赖其实装在项目 .venv 里
        print(f"[错误] 当前 Python 缺少依赖：{exc.name}")
        print("       请用项目虚拟环境运行（不要用系统 py / python）：")
        print(r"       ..\..\.venv\Scripts\python.exe agent_eval.py")
        runner.close()
        return 2
    except Exception as exc:
        print(f"[错误] 后端初始化失败（MySQL / Ollama 起来了吗？）：{exc}")
        runner.close()
        return 2

    runnable, skipped = [], []
    for case in cases:
        if case.requires == "kb" and not info["kb_ready"]:
            skipped.append((case, "知识库未就绪"))
        elif case.requires == "rag" and not info["rag_ready"]:
            skipped.append((case, "向量索引不可用"))
        elif case.requires == "loop" and not info["loop_ready"]:
            skipped.append((case, "未开启多步循环"))
        elif case.requires_any and not any(
                info.get(f"{cap}_ready") for cap in case.requires_any):
            skipped.append((case, "知识库/向量索引均不可用"))
        else:
            runnable.append(case)

    auto_n = sum(1 for c in runnable if not c.manual)
    manual_n = len(runnable) - auto_n
    sim = SimModel(use_embedding=not args.no_embed)

    print("=" * 62)
    print("NLPilot Agent 评测")
    print(f"测试集  {args.set}（{_SET_LABELS[args.set]}）")
    print(f"模式  {info['mode']}    链路  "
          f"{'多步循环' if info['loop_ready'] else '单步'}")
    print(f"用例  {len(runnable)} 条（自动 {auto_n} · 人工 {manual_n}"
          + (f" · 跳过 {len(skipped)}" if skipped else "") + "）")
    print(f"相似度  "
          f"{args.sim_threshold if args.sim_threshold is not None else 0.68:.2f}"
          f"（{'字面兜底' if args.no_embed else 'bge-m3 向量，不可用自动降级'}）")
    if args.live:
        print("⚠️  --live：写操作会真实落库！")
    print("=" * 62)
    print()

    records: list[Record] = []
    total = len(runnable)
    try:
        for idx, case in enumerate(runnable, 1):
            sample, turn_samples = runner.ask_case(case)
            if sample.error and _is_infra_error(sample.error):
                # 环境错误不算模型错题：单独标记、从准确度里剔除
                verdict = Verdict("error", [Check("环境", False, sample.error)],
                                  [f"环境错误：{sample.error}"])
            else:
                try:
                    verdict = judge(case, sample, sim, args.sim_threshold)
                except Exception as exc:  # 判定器自身异常也不能吞掉用例
                    verdict = Verdict("fail", [Check("判定", False, str(exc))],
                                      [f"判定器异常：{exc}"])

            record = Record(case, sample, verdict, status=verdict.status,
                            history=turn_samples[:-1])
            records.append(record)
            if verdict.status == "pass":
                render_pass(record, idx, total)
            elif verdict.status == "fail":
                render_fail(record, idx, total, args.verbose)
            elif verdict.status == "error":
                render_error(record, idx, total)
            else:
                render_pending(record, idx, total)
    except KeyboardInterrupt:
        print("\n[中断] 已停止，保留已完成的结果")
    finally:
        runner.close()

    # ---------------- 人工复核 ----------------
    pending = [r for r in records if r.status == "manual"]
    review = args.review if args.review is not None else sys.stdin.isatty()
    if pending and review:
        render_review_intro(len(pending))
        for k, rec in enumerate(list(pending), 1):
            render_manual_block(rec, k, len(pending))
            try:
                ans = input("   判定 [y/n/s/q]：").strip().lower()
            except (EOFError, KeyboardInterrupt):
                print("\n  （复核中断，剩余记为待人工）")
                break
            if ans in ("y", "yes", "是", "对", "1"):
                rec.status = "manual_pass"
            elif ans in ("n", "no", "错", "不对", "不是", "0"):
                rec.status = "manual_fail"
                try:
                    rec.note = input("   备注（可空）：").strip()
                except (EOFError, KeyboardInterrupt):
                    rec.note = ""
            elif ans in ("q", "quit", "退出"):
                break
        left = sum(1 for r in records if r.status == "manual")
        if left:
            print(f"\n  还有 {left} 条待人工（结束后写入待复核队列）")

    # ---------------- 汇总 ----------------
    elapsed = time.time() - started
    passed, meta = render_summary(records, elapsed, runner.dry_calls, args.baseline)
    meta.update({
        "set": args.set,
        "mode": info["mode"],
        "loop": info["loop_ready"],
        "kb": info["kb_ready"],
        "rag": info["rag_ready"],
        "skipped": [{"id": c.id, "why": why} for c, why in skipped],
        "dry_calls": len(runner.dry_calls),
    })

    # ---------------- 落盘 ----------------
    tests_dir = os.path.dirname(os.path.abspath(__file__))
    failed_path = os.path.join(tests_dir, "eval_failures.jsonl")
    try:
        n = save_failures(records, failed_path)
        if n:
            print(f"失败详情已追加：{failed_path}")
    except Exception as exc:
        print(f"⚠️ 写失败日志出错：{exc}")

    left = [r for r in records if r.status == "manual"]
    if left:
        queue_path = os.path.join(tests_dir, "eval_manual_queue.jsonl")
        try:
            n = queue_manual(records, queue_path)
            if n:
                print(f"待人工 {n} 条已写入：{queue_path}")
        except Exception as exc:
            print(f"⚠️ 写待复核队列出错：{exc}")

    if args.json:
        path = args.json if os.path.isabs(args.json) else os.path.join(os.getcwd(), args.json)
        try:
            save_json(records, path, meta)
            print(f"完整报告：{path}")
        except Exception as exc:
            print(f"⚠️ 写 JSON 报告出错：{exc}")

    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
