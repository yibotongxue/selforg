"""Plot Commit0 score-over-time curves from replayed checkpoint results."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import statistics

REPO_ROOT = Path(__file__).resolve().parents[2]

STYLE = {
    "claude-single": {"label": "Claude Code single", "color": "#2b5aa8", "marker": "o", "ls": "-"},
    "pi-single": {"label": "Pi single", "color": "#63b378", "marker": "D", "ls": "-"},
    "claude-hybrid": {"label": "Claude Code hybrid", "color": "#c982a5", "marker": "^", "ls": "--"},
    "pi-hybrid": {"label": "Pi hybrid", "color": "#d99a3d", "marker": "s", "ls": "--"},
}
JOB_ORDER = ["claude-single", "pi-single", "claude-hybrid", "pi-hybrid"]


def setup_mpl():
    import matplotlib
    matplotlib.use("Agg")
    from matplotlib import pyplot as plt, font_manager
    cjk_font = "/usr/share/fonts/truetype/arphic-gbsn00lp/gbsn00lp.ttf"
    if Path(cjk_font).is_file():
        font_manager.fontManager.addfont(cjk_font)
        plt.rcParams["font.family"] = font_manager.FontProperties(fname=cjk_font).get_name()
    plt.rcParams["axes.unicode_minus"] = False
    return plt


def style_axes(ax, minutes):
    ax.set_ylim(-0.03, 1.08)
    ax.set_xlim(min(minutes) - 1.2, max(minutes) + 1.2)
    ax.set_yticks([0, 0.2, 0.4, 0.6, 0.8, 1.0])
    ax.set_yticklabels(["0%", "20%", "40%", "60%", "80%", "100%"], fontsize=11, color="#555555")
    ax.set_xticks(minutes)
    ax.set_xticklabels([f"{m}分" for m in minutes], fontsize=11, color="#555555")
    ax.yaxis.grid(True, linestyle=(0, (2, 4)), color="#d5d5d5", linewidth=1)
    ax.set_axisbelow(True)
    for spine in ax.spines.values():
        spine.set_visible(False)
    ax.tick_params(length=0, pad=6)


def load_series(results_path: Path):
    rows = json.loads(results_path.read_text(encoding="utf-8"))
    by_pair = {(r["job"], r["task"]): r for r in rows if "checkpoints" in r}
    return by_pair


def mean_curve(by_pair, job_key, tasks, minutes):
    vals = []
    for m in minutes:
        scores = []
        for t in tasks:
            r = by_pair[(job_key, t)]
            cp = next(c for c in r["checkpoints"] if c["minute"] == m)
            scores.append(cp["reward"] if cp["reward"] is not None else 0.0)
        vals.append(statistics.mean(scores))
    return vals


def main(argv=None):
    p = argparse.ArgumentParser()
    p.add_argument("--input", default="runs/score-time/results.json")
    p.add_argument("--out-dir", default="docs/figures")
    args = p.parse_args(argv)

    in_path = Path(args.input)
    if not in_path.is_absolute():
        in_path = REPO_ROOT / in_path
    out_dir = Path(args.out_dir)
    if not out_dir.is_absolute():
        out_dir = REPO_ROOT / out_dir
    out_dir.mkdir(parents=True, exist_ok=True)

    by_pair = load_series(in_path)
    minutes = [5, 10, 15, 20, 25, 30]
    plt = setup_mpl()

    # Figure 1: 4-task mean (matching reference layout)
    fig, ax = plt.subplots(figsize=(12.5, 6.8), dpi=160)
    fig.patch.set_facecolor("white")
    ax.set_facecolor("white")
    for jk in JOB_ORDER:
        st = STYLE[jk]
        ys = mean_curve(by_pair, jk, ["flask", "sqlparse", "duo", "trio"], minutes)
        ax.plot(minutes, ys, label=st["label"], color=st["color"], marker=st["marker"],
                markersize=8, linewidth=2.6, linestyle=st["ls"], zorder=3)
    style_axes(ax, minutes)
    ax.set_title("四题均分（离线重放轨迹，pristine tests 评分）", loc="left", fontsize=15, fontweight="bold", pad=14)
    ax.legend(loc="upper center", bbox_to_anchor=(0.5, -0.09), ncol=4, frameon=False, fontsize=11)
    fig.text(
        0.01, 0.01,
        "口径：在断网容器中按原顺序重放轨迹命令（pytest / pip / 下载工具置空桩，剔除 PyPI 抄包污染），保留真实 shell 目录状态；\n"
        "每 5 分钟切片恢复未修改测试离线评分，任务结束后分数保持。横轴为扣除宿主机休眠中断后的活跃运行时长。\n"
        "注：Pi single 在 sqlparse 首次尝试(0-8 分钟)的子进程日志被第 2 次重试覆盖，其 5/10 分钟切片不含该段修改，故 4 题均分在这两点略偏低。",
        fontsize=9.5, color="#666666",
    )
    fig.subplots_adjust(left=0.07, right=0.98, top=0.91, bottom=0.25)
    fig.savefig(out_dir / "commit0-score-over-time-mean4.png")
    plt.close(fig)

    # Figure 2: clean 3-task mean (flask/duo/trio, complete single-attempt logs)
    clean3 = ["flask", "duo", "trio"]
    fig, ax = plt.subplots(figsize=(12.5, 6.4), dpi=160)
    fig.patch.set_facecolor("white")
    ax.set_facecolor("white")
    for jk in JOB_ORDER:
        st = STYLE[jk]
        ys = mean_curve(by_pair, jk, clean3, minutes)
        ax.plot(minutes, ys, label=st["label"], color=st["color"], marker=st["marker"],
                markersize=8, linewidth=2.6, linestyle=st["ls"], zorder=3)
    style_axes(ax, minutes)
    ax.set_title("三题均分（flask / duo / trio，活跃时长，离线重放）", loc="left", fontsize=15, fontweight="bold", pad=14)
    ax.legend(loc="upper center", bbox_to_anchor=(0.5, -0.1), ncol=2, frameon=False, fontsize=11)
    fig.text(
        0.01, 0.02,
        "断网容器离线重放（不含网络下载与 PyPI 抄包），切片恢复 pristine tests 独立评分；横轴为扣除宿主机休眠中断后的活跃时长。",
        fontsize=9.5, color="#666666",
    )
    fig.subplots_adjust(left=0.07, right=0.98, top=0.91, bottom=0.23)
    fig.savefig(out_dir / "commit0-score-over-time-mean3.png")
    plt.close(fig)

    # Figure 3: 2x2 per-task curves
    fig, axes = plt.subplots(2, 2, figsize=(13.5, 9.5), dpi=160, sharex=True, sharey=True)
    fig.patch.set_facecolor("white")
    titles = {
        "flask": "flask（477 测试分母）",
        "sqlparse": "sqlparse（460 测试分母）*",
        "duo": "duo（675 测试分母）",
        "trio": "trio（1152 测试分母）",
    }
    for ax, t in zip(axes.flat, ["flask", "sqlparse", "duo", "trio"]):
        ax.set_facecolor("white")
        for jk in JOB_ORDER:
            st = STYLE[jk]
            r = by_pair[(jk, t)]
            ys = [c["reward"] if c["reward"] is not None else 0.0 for c in r["checkpoints"]]
            ax.plot(minutes, ys, label=st["label"], color=st["color"], marker=st["marker"],
                    markersize=6.5, linewidth=2.3, linestyle=st["ls"])
        style_axes(ax, minutes)
        ax.set_title(titles[t], loc="left", fontsize=13, fontweight="bold", pad=8)
    handles, labels = axes.flat[0].get_legend_handles_labels()
    fig.suptitle("Commit0 各任务得分随时间增长（离线重放）", x=0.06, ha="left", fontsize=16, fontweight="bold")
    fig.legend(handles, labels, loc="upper center", bbox_to_anchor=(0.5, 0.955), ncol=4, frameon=False, fontsize=10.5)
    fig.text(
        0.02, 0.012,
        "* sqlparse 的 Pi single 第 1 次尝试(0-8 分钟)日志被第 2 次重试覆盖，5/10 分钟切片仅含第 2 次尝试修改（偏低）。横轴均为扣除宿主机休眠后的活跃时长。\n"
        "所有曲线均在断网容器重放（不执行网络下载，无 PyPI 抄包污染），恢复 pristine tests 后离线评分；跑完任务后继续维持其最终得分。",
        fontsize=9.5, color="#666666",
    )
    fig.subplots_adjust(left=0.06, right=0.98, top=0.88, bottom=0.08, hspace=0.28, wspace=0.12)
    fig.savefig(out_dir / "commit0-score-over-time-by-task.png")
    plt.close(fig)

    summary = {
        "mean4": {jk: mean_curve(by_pair, jk, ["flask", "sqlparse", "duo", "trio"], minutes) for jk in JOB_ORDER},
        "mean3": {jk: mean_curve(by_pair, jk, clean3, minutes) for jk in JOB_ORDER},
        "per_task": {
            f"{jk}/{t}": [c["reward"] for c in by_pair[(jk, t)]["checkpoints"]]
            for jk in JOB_ORDER for t in ["flask", "sqlparse", "duo", "trio"]
        },
        "official_final_reward": {f"{jk}/{t}": by_pair[(jk, t)]["official_reward"] for jk in JOB_ORDER for t in ["flask", "sqlparse", "duo", "trio"]},
        "replay_final_reward": {f"{jk}/{t}": by_pair[(jk, t)]["replay_final"]["reward"] for jk in JOB_ORDER for t in ["flask", "sqlparse", "duo", "trio"]},
        "fidelity_equal_ratio": {f"{jk}/{t}": (by_pair[(jk, t)].get("fidelity_vs_final_workspace") or {}).get("equal_ratio") for jk in JOB_ORDER for t in ["flask", "sqlparse", "duo", "trio"]},
    }
    (out_dir / "commit0-score-over-time-data.json").write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
    print("Saved figures to", out_dir)
    print(json.dumps(summary["mean4"], indent=2))
    print(json.dumps(summary["mean3"], indent=2))


if __name__ == "__main__":
    main()
