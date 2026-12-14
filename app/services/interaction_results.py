"""发布后互动与历史补量共用的逐项核验口径。"""


def action_status(entry: dict, action: str) -> str:
    """缺项或状态未知都不能认作已到位。"""
    status = ((entry.get("actions") or {}).get(action) or {}).get("status")
    return status if status in ("done", "skipped") else "error"


def summarize_actions(results: list[dict]) -> dict:
    counts = {key: {"done": 0, "skipped": 0, "error": 0} for key in ("like", "collect")}
    complete = 0
    for entry in results:
        like = action_status(entry, "like")
        collect = action_status(entry, "collect")
        counts["like"][like] += 1
        counts["collect"][collect] += 1
        if like != "error" and collect != "error" and not entry.get("error"):
            complete += 1

    handled = len(results)
    stats = {
        "handled": handled,
        "complete": complete,
        "failed": handled - complete,
        "liked": handled - counts["like"]["error"],
        "collected": handled - counts["collect"]["error"],
        "action_counts": counts,
    }
    # worker 和进程内执行器都用 error 决定终态。保留已验证项，禁止把部分完成报成 done。
    if stats["failed"]:
        state = "部分完成" if stats["liked"] or stats["collected"] else "未确认成功"
        stats["error"] = (
            f"本轮{state}，点赞到位 {stats['liked']}/{handled} 篇，"
            f"收藏到位 {stats['collected']}/{handled} 篇，均到位 {complete}/{handled} 篇"
        )
    return stats
