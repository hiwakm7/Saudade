"""Diagram som agent 03 skapar och agent 00 bäddar in i rapporterna."""
from __future__ import annotations

from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.dates as mdates  # noqa: E402
import matplotlib.pyplot as plt  # noqa: E402
import pandas as pd  # noqa: E402

from .indicators import sma  # noqa: E402

BLUE, ORANGE, GREEN, GREY, RED = "#2a6fdb", "#e8833a", "#2e9e6a", "#8a8f98", "#d64545"
plt.rcParams.update({"figure.dpi": 110, "axes.spines.top": False, "axes.spines.right": False,
                     "axes.grid": True, "grid.alpha": 0.25, "font.size": 9})


def _save(fig, path: Path) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    fig.tight_layout()
    fig.savefig(path)
    plt.close(fig)
    return str(path)


def price_chart(ticker: str, px: pd.DataFrame, path: Path, years: int = 3) -> str:
    c = px["adj_close"].fillna(px["close"])
    start = c.index[-1] - pd.DateOffset(years=years)
    fig, ax = plt.subplots(figsize=(8, 3.6))
    ax.plot(c[c.index >= start], color=BLUE, lw=1.4, label="Kurs")
    ax.plot(sma(c, 50)[c.index >= start], color=ORANGE, lw=1, label="SMA 50")
    ax.plot(sma(c, 200)[c.index >= start], color=GREY, lw=1, label="SMA 200")
    ax.set_title(f"{ticker} – kurs och glidande medelvärden")
    ax.legend(loc="upper left", frameon=False)
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%Y-%m"))
    return _save(fig, path)


def multi_line(series: dict[str, pd.Series], title: str, path: Path, ylabel: str = "",
               years: int = 15) -> str:
    fig, ax = plt.subplots(figsize=(8, 3.6))
    colors = [BLUE, ORANGE, GREEN, GREY, RED]
    for (label, s), col in zip(series.items(), colors):
        s = s.dropna()
        if s.empty:
            continue
        s = s[s.index >= s.index[-1] - pd.DateOffset(years=years)]
        ax.plot(s, label=label, color=col, lw=1.3, drawstyle="steps-post" if "styr" in label.lower() else None)
    ax.set_title(title)
    ax.set_ylabel(ylabel)
    ax.legend(loc="upper left", frameon=False)
    ax.axhline(0, color="black", lw=0.6)
    return _save(fig, path)


def forecast_chart(hist: pd.Series, fc: pd.DataFrame, title: str, path: Path, years: int = 8) -> str:
    hist = hist[hist.index >= hist.index[-1] - pd.DateOffset(years=years)]
    fig, ax = plt.subplots(figsize=(8, 3.4))
    ax.plot(hist, color=BLUE, lw=1.4, label="Utfall")
    ax.plot(fc["prognos"], color=ORANGE, lw=1.4, ls="--", label="Prognos")
    ax.fill_between(fc.index, fc["lag_80"], fc["hog_80"], color=ORANGE, alpha=0.2, label="80 % intervall")
    ax.set_title(title)
    ax.legend(loc="upper left", frameon=False)
    return _save(fig, path)


def yield_curve_chart(curves: dict[str, dict[str, float]], title: str, path: Path) -> str:
    fig, ax = plt.subplots(figsize=(6, 3.4))
    for (label, pts), col in zip(curves.items(), [BLUE, GREY, ORANGE]):
        if pts:
            ax.plot(list(pts.keys()), list(pts.values()), marker="o", color=col, label=label)
    ax.set_title(title)
    ax.set_ylabel("%")
    ax.legend(frameon=False)
    return _save(fig, path)


def equity_chart(equity: pd.Series, bench: pd.Series, title: str, path: Path,
                 split: pd.Timestamp | None = None) -> str:
    fig, ax = plt.subplots(figsize=(8, 3.4))
    ax.plot(equity, color=BLUE, lw=1.4, label="Strategi")
    ax.plot(bench, color=GREY, lw=1.1, label="Köp & behåll")
    if split is not None:
        ax.axvline(split, color=RED, lw=1, ls=":", label="Start out-of-sample")
    ax.set_title(title)
    ax.legend(loc="upper left", frameon=False)
    return _save(fig, path)


# ====================================================================== rapportdiagram (omfattande analys)
PALETTE = [BLUE, ORANGE, GREEN, RED, GREY, "#7b5cd6", "#c2a400", "#1aa3a3"]


def price_levels_chart(ticker: str, d: pd.DataFrame, levels: list[tuple[str, float]], path: Path,
                       days: int = 250) -> str:
    """Kurs med SMA 50/200, likviditetsnivåer (horisontella linjer) och volym."""
    d = d.iloc[-(days + 200):]
    c = d["close"].astype(float)
    s50, s200 = sma(c, 50), sma(c, 200)
    d, c, s50, s200 = d.iloc[-days:], c.iloc[-days:], s50.iloc[-days:], s200.iloc[-days:]
    has_vol = "volume" in d and d["volume"].fillna(0).sum() > 0
    fig, axes = plt.subplots(2 if has_vol else 1, 1, figsize=(8, 4.2 if has_vol else 3.4), sharex=True,
                             gridspec_kw={"height_ratios": [3, 1]} if has_vol else None)
    ax = axes[0] if has_vol else axes
    ax.plot(c, color=BLUE, lw=1.3, label="Stängning")
    ax.plot(s50, color=ORANGE, lw=1, label="SMA 50")
    ax.plot(s200, color=GREY, lw=1, label="SMA 200")
    lo, hi = float(c.min()), float(c.max())
    for name, p in levels[:8]:
        if lo * 0.9 <= p <= hi * 1.1:
            ax.axhline(p, color=GREEN if p < float(c.iloc[-1]) else RED, lw=0.8, ls="--", alpha=0.8)
            ax.annotate(name, (c.index[0], p), fontsize=7, color=GREY, va="bottom")
    ax.set_title(f"{ticker} – kurs, SMA och nivåer")
    ax.legend(loc="upper left", frameon=False, fontsize=7)
    if has_vol:
        axes[1].bar(d.index, d["volume"].fillna(0), color=GREY, width=1.0)
        axes[1].set_ylabel("Volym")
    return _save(fig, path)


def normalized_chart(series: dict[str, pd.Series], title: str, path: Path, days: int = 250) -> str:
    """Normaliserad jämförelse: alla serier = 100 vid periodens början."""
    fig, ax = plt.subplots(figsize=(8, 3.4))
    for (label, s), col in zip(series.items(), PALETTE):
        s = s.dropna().iloc[-days:]
        if len(s) > 1 and s.iloc[0]:
            ax.plot(s / s.iloc[0] * 100, label=label, color=col, lw=1.2)
    ax.axhline(100, color="black", lw=0.6)
    ax.set_title(title)
    ax.legend(loc="upper left", frameon=False, fontsize=7, ncol=4)
    return _save(fig, path)


def correlation_chart(corr: pd.DataFrame, title: str, path: Path) -> str:
    n = len(corr)
    fig, ax = plt.subplots(figsize=(1.2 + 0.55 * n, 0.9 + 0.5 * n))
    im = ax.imshow(corr.to_numpy(dtype=float), cmap="RdBu_r", vmin=-1, vmax=1)
    ax.set_xticks(range(n), corr.columns, rotation=60, ha="right", fontsize=7)
    ax.set_yticks(range(n), corr.index, fontsize=7)
    ax.grid(False)
    for i in range(n):
        for j in range(n):
            v = corr.iat[i, j]
            if v == v:
                ax.text(j, i, f"{v:.1f}".replace(".", ","), ha="center", va="center", fontsize=6)
    fig.colorbar(im, ax=ax, shrink=0.7)
    ax.set_title(title)
    return _save(fig, path)


def seasonal_chart(rows: list[dict], title: str, path: Path, rate: bool = False) -> str:
    """Median per kalendermånad; stapelns text = antal år (n)."""
    fig, ax = plt.subplots(figsize=(8, 3.0))
    k = 100 if not rate else 100            # andel → %, procentenheter → punkter (bp)
    vals = [(r["median"] or 0) * k for r in rows]
    bars = ax.bar([r["namn"] for r in rows], vals, color=[GREEN if v >= 0 else RED for v in vals])
    for b, r in zip(bars, rows):
        ax.annotate(f"n={r['n']}", (b.get_x() + b.get_width() / 2, b.get_height()), ha="center",
                    va="bottom" if b.get_height() >= 0 else "top", fontsize=6, color=GREY)
    ax.axhline(0, color="black", lw=0.6)
    ax.set_ylabel("Median, bp" if rate else "Median, %")
    ax.set_title(title)
    return _save(fig, path)


def reaction_chart(rows: list[dict], title: str, path: Path) -> str:
    """Median samma dag per händelse (CPI/NFP/FOMC) och instrument. Räntor i bp på egen axel."""
    events = list(dict.fromkeys(r["handelse"] for r in rows))
    fig, axes = plt.subplots(1, len(events), figsize=(8, 3.0), sharey=True)
    axes = [axes] if len(events) == 1 else list(axes)
    for ax, ev in zip(axes, events):
        rs = [r for r in rows if r["handelse"] == ev and not r["ranta"]]
        vals = [((r["samma_dag"] or {}).get("median") or 0) * 100 for r in rs]
        ax.bar([r["ticker"] for r in rs], vals, color=[GREEN if v >= 0 else RED for v in vals])
        ax.set_title(f"{ev} (n={max([r['n'] for r in rs] or [0])})", fontsize=8)
        ax.tick_params(axis="x", rotation=45, labelsize=7)
        ax.axhline(0, color="black", lw=0.6)
    axes[0].set_ylabel("Median samma dag, %")
    fig.suptitle(title, fontsize=9)
    return _save(fig, path)


def distribution_chart(values: pd.Series, current: float | None, title: str, path: Path, rate: bool = False) -> str:
    k = 100
    fig, ax = plt.subplots(figsize=(6, 2.8))
    ax.hist(values.dropna() * k, bins=30, color=BLUE, alpha=0.7)
    if current is not None and current == current:
        ax.axvline(current * k, color=RED, lw=1.5, label="Nu")
        ax.legend(frameon=False)
    ax.set_xlabel("bp" if rate else "%")
    ax.set_title(title)
    return _save(fig, path)


def png_data_uri(path) -> str:
    """Diagrammet som data-URI, komprimerat till en palett (diagrammen har få färger) – ofta en
    fjärdedel av storleken, utan synlig skillnad. Faller tillbaka på originalfilen om det inte går."""
    import base64
    import io
    from pathlib import Path as _P
    raw = _P(path).read_bytes()
    try:
        from PIL import Image
        im = Image.open(io.BytesIO(raw)).convert("RGB").quantize(colors=128, method=Image.Quantize.FASTOCTREE)
        buf = io.BytesIO()
        im.save(buf, format="PNG")
        if buf.tell() < len(raw):
            raw = buf.getvalue()
    except Exception:  # noqa: BLE001 – Pillow saknas eller bilden kan inte läsas: originalet duger
        pass
    return "data:image/png;base64," + base64.b64encode(raw).decode("ascii")
