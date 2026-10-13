"""Figures for the paper (reads cached results only; no model is run)."""
import sys
from pathlib import Path
import numpy as np
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
import analyze  # noqa: E402
from bench import data  # noqa: E402

OUT = HERE / "figures"
CONDS = ("text", "asr_clean", "asr_phone")
LABEL = {"text": "Typed", "asr_clean": "Spoken (wideband)", "asr_phone": "Spoken (telephone)"}
COLORS = {"text": "#2b6cb0", "asr_clean": "#dd8a1f", "asr_phone": "#c0392b"}
plt.rcParams.update({"font.size": 9, "axes.spines.top": False, "axes.spines.right": False})

# Figure 1: robustness of each pipeline
systems = [("BM25", "BM25"), ("Dense (bge-small)", "Dense"), ("Hybrid RRF", "Hybrid"), ("BM25 > ce-l6 @25", "BM25→CE")]
fig, axes = plt.subplots(1, 3, figsize=(10, 2.9))
for ax, name in zip(axes, data.DATASETS):
    for i, cond in enumerate(CONDS):
        res = analyze.load_results(name, cond)
        rows = res["rows"]; qids = sorted(rows["BM25"])
        vals = [analyze.per_query(rows, key, "ndcg@10", qids).mean() for key, _ in systems]
        ax.bar(np.arange(len(systems)) + (i - 1) * 0.27, vals, 0.27, color=COLORS[cond], label=LABEL[cond])
    ax.set_xticks(range(len(systems))); ax.set_xticklabels([s for _, s in systems], rotation=20, ha="right")
    ax.set_title({"scifact": "SciFact (science)", "nfcorpus": "NFCorpus (medical)", "fiqa": "FiQA (finance)"}[name])
    ax.set_ylabel("nDCG@10")
handles, labels = axes[0].get_legend_handles_labels()
fig.legend(handles, labels, frameon=False, ncol=3, loc="upper center", fontsize=8)
fig.tight_layout(rect=(0, 0, 1, 0.9)); fig.savefig(OUT / "fig1_robustness.png", dpi=220); plt.close(fig)

# Figure 2: fine-tuning variants, macro-average over datasets, mean ± sd across seeds (protocol B)
pattern = analyze.PROTOCOLS["B. fixed budget (3 epochs)"]
variants = [("zero", "Zero-shot"), ("clean", "FT clean"), ("noisy", "FT noisy"), ("mixed", "FT mixed")]
fig, ax = plt.subplots(figsize=(6.2, 2.9))
for j, (v, lab) in enumerate(variants):
    means, sds = [], []
    for cond in CONDS:
        per_seed = []
        for seed in analyze.SEEDS if v != "zero" else (None,):
            vals = []
            for name in data.DATASETS:
                rows = analyze.load_results(name, cond)["rows"]; qids = sorted(rows["BM25"])
                key = "BM25 > ce-l6 @25" if v == "zero" else f"BM25 > {pattern.format(v=v, s=seed)} @25"
                vals.append(analyze.per_query(rows, key, "ndcg@10", qids).mean())
            per_seed.append(np.mean(vals))
        means.append(np.mean(per_seed)); sds.append(np.std(per_seed, ddof=1) if len(per_seed) > 1 else 0)
    ax.bar(np.arange(3) + (j - 1.5) * 0.2, means, 0.2, yerr=sds, capsize=2,
           label=lab, color=["#7f8c8d", "#2b6cb0", "#c0392b", "#27ae60"][j])
ax.set_xticks(range(3)); ax.set_xticklabels([LABEL[c] for c in CONDS]); ax.set_ylabel("nDCG@10 (macro avg.)")
ax.set_ylim(0.2, 0.46); ax.legend(frameon=False, ncol=4, fontsize=8, loc="upper right")
fig.tight_layout(); fig.savefig(OUT / "fig2_finetuning.png", dpi=220); plt.close(fig)
print("figures written")
