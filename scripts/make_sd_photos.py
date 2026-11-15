"""Generate demo lecture slides (AI / neural networks, as if photographed from a seat) for the
boards' TF cards and the M5StickC firmware.

    python scripts/make_sd_photos.py --card a --out F:/photos      # TF card for one board
    python scripts/make_sd_photos.py --card b --out G:/photos      # TF card for another
    python scripts/make_sd_photos.py --card m --out data/m5        # built into the M5StickC

Each set has different slides, so nothing repeats across devices. Add your own photos (people,
events) next to them to try face search. Needs a CJK font: --font, or Microsoft YaHei on Windows.
"""
import argparse
import math
import random
from pathlib import Path

from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageFont

FONT = "C:/Windows/Fonts/msyh.ttc"     # overridden by --font
BOLD = "C:/Windows/Fonts/msyhbd.ttc"

# (title, bullets, diagram)
SLIDES = {
    "a": [
        ("感知机与多层感知机", ["输入 × 权重 + 偏置", "激活函数引入非线性", "多层堆叠 = 万能近似"], "mlp"),
        ("反向传播算法", ["链式法则逐层求梯度", "前向保存激活值", "梯度下降更新参数"], "chain"),
        ("激活函数 ReLU / GELU", ["ReLU: max(0, x)", "GELU: x·Φ(x)", "缓解梯度消失"], "curve"),
        ("卷积神经网络 CNN", ["卷积核共享参数", "池化降低分辨率", "感受野逐层扩大"], "grid"),
        ("注意力机制 Attention", ["Query 与 Key 计算相似度", "Softmax 得到权重", "加权求和 Value"], "qkv"),
        ("多头注意力 Multi-Head", ["8 个头并行计算", "每个头关注不同子空间", "拼接后线性变换"], "heads"),
        ("位置编码 Positional Encoding", ["注意力本身无顺序", "正弦 / 余弦编码位置", "与词向量相加"], "wave"),
    ],
    "b": [
        ("Transformer 编码器", ["自注意力 + 前馈网络", "残差连接 + LayerNorm", "N = 6 层堆叠"], "stack"),
        ("自注意力的复杂度", ["序列长度 n 的平方 O(n²)", "长文本显存瓶颈", "稀疏注意力 / FlashAttention"], "matrix"),
        ("残差连接与层归一化", ["y = x + F(x)", "让深层网络可训练", "Pre-Norm 更稳定"], "chain"),
        ("BERT 预训练", ["掩码语言模型 MLM", "下一句预测 NSP", "双向上下文表示"], "mask"),
        ("GPT 自回归生成", ["逐个预测下一个词", "因果掩码 Causal Mask", "温度控制随机性"], "tokens"),
        ("词向量 Embedding", ["离散词 → 连续向量", "语义相近 → 距离相近", "国王 - 男人 + 女人 ≈ 女王"], "scatter"),
        ("Dropout 与过拟合", ["训练时随机丢弃神经元", "相当于模型集成", "推理时关闭"], "mlp"),
    ],
    # built into the M5StickC firmware (firmware/m5stick_status/make_photo.py)
    "m": [
        ("扩散模型 Diffusion", ["前向过程逐步加噪", "反向过程学习去噪", "文生图: Stable Diffusion"], "wave"),
        ("人类反馈强化学习 RLHF", ["监督微调 SFT", "训练奖励模型 RM", "PPO 优化策略"], "chain"),
        ("检索增强生成 RAG", ["问题向量化检索", "召回相关文档片段", "拼入提示词再生成"], "tokens"),
    ],
}

PALETTES = [((32, 64, 140), (248, 249, 252)), ((20, 110, 100), (246, 250, 248)),
            ((120, 50, 120), (250, 247, 251)), ((170, 70, 40), (252, 249, 245))]


def diagram(d, kind, box, color, rnd):
    x0, y0, x1, y1 = box
    w, h = x1 - x0, y1 - y0
    c = color
    if kind in ("mlp", "chain"):
        layers = [3, 5, 5, 2] if kind == "mlp" else [1, 1, 1, 1]
        pts = []
        for i, n in enumerate(layers):
            x = x0 + 30 + i * (w - 60) / (len(layers) - 1)
            col = [(x, y0 + (j + 1) * h / (n + 1)) for j in range(n)]
            pts.append(col)
        for a, b in zip(pts, pts[1:]):
            for p in a:
                for q in b:
                    d.line([p, q], fill=(180, 186, 200), width=2)
        for col in pts:
            for (x, y) in col:
                d.ellipse((x - 18, y - 18, x + 18, y + 18), fill=c)
    elif kind == "curve":
        d.line((x0, y1 - 40, x1, y1 - 40), fill=(150, 150, 150), width=2)
        d.line(((x0 + x1) / 2, y0, (x0 + x1) / 2, y1), fill=(150, 150, 150), width=2)
        pts = []
        for i in range(101):
            t = -3 + 6 * i / 100
            v = t * 0.5 * (1 + math.erf(t / math.sqrt(2)))
            pts.append((x0 + i * w / 100, y1 - 40 - v * (h - 60) / 3))
        d.line(pts, fill=c, width=6)
    elif kind in ("grid", "matrix", "mask"):
        n = 6
        cell = min(w, h) / n
        for i in range(n):
            for j in range(n):
                v = rnd.random() if kind != "mask" else (0.15 if rnd.random() < 0.2 else 0.85)
                shade = tuple(int(255 - (255 - ch) * v) for ch in c)
                d.rectangle((x0 + j * cell, y0 + i * cell, x0 + (j + 1) * cell - 4, y0 + (i + 1) * cell - 4), fill=shade)
    elif kind in ("qkv", "heads", "stack"):
        labels = {"qkv": ["Q", "K", "V"], "heads": ["H1", "H2", "H3", "H4"], "stack": ["Attn", "FFN", "Norm"]}[kind]
        f = ImageFont.truetype(BOLD, 40)
        bh = h / (len(labels) + 0.5)
        for i, t in enumerate(labels):
            y = y0 + i * bh * 1.1
            d.rounded_rectangle((x0 + 20, y, x1 - 20, y + bh * 0.8), radius=18, fill=c)
            d.text((x0 + 50, y + bh * 0.15), t, fill="white", font=f)
    elif kind == "wave":
        for k, amp in enumerate((1.0, 0.6, 0.3)):
            pts = [(x0 + i * w / 200, (y0 + y1) / 2 + amp * (h / 2 - 20) * math.sin(i / 200 * 2 * math.pi * (k + 1)))
                   for i in range(201)]
            d.line(pts, fill=tuple(min(255, ch + 50 * k) for ch in c), width=5)
    elif kind == "tokens":
        f = ImageFont.truetype(FONT, 30)
        for i, t in enumerate(["我", "爱", "学", "习", "?"]):
            x = x0 + 10 + i * (w - 20) / 5
            d.rounded_rectangle((x, y0 + h / 3, x + w / 5 - 20, y0 + h / 3 + 70), radius=12,
                                fill=c if t != "?" else (220, 220, 220))
            d.text((x + 22, y0 + h / 3 + 14), t, fill="white" if t != "?" else (90, 90, 90), font=f)
    elif kind == "scatter":
        for _ in range(40):
            cx, cy = rnd.choice([(0.3, 0.3), (0.7, 0.4), (0.5, 0.75)])
            x = x0 + (cx + rnd.gauss(0, 0.07)) * w
            y = y0 + (cy + rnd.gauss(0, 0.07)) * h
            d.ellipse((x - 9, y - 9, x + 9, y + 9), fill=c)


def photographed(img, rnd):
    """Make a clean slide look like a phone photo taken from a seat."""
    w, h = img.size
    canvas = Image.new("RGB", (int(w * 1.18), int(h * 1.22)), tuple(rnd.randint(40, 70) for _ in range(3)))
    canvas.paste(img, (int(w * 0.09), int(h * 0.11)))
    dx, dy = rnd.uniform(-0.05, 0.05) * w, rnd.uniform(-0.04, 0.04) * h
    W, H = canvas.size
    coeffs = _perspective([(dx, dy), (W - dx * 0.5, -dy), (W + dx, H + dy), (-dx * 0.5, H - dy)],
                          [(0, 0), (W, 0), (W, H), (0, H)])
    out = canvas.transform(canvas.size, Image.PERSPECTIVE, coeffs, Image.BICUBIC)
    out = ImageEnhance.Brightness(out).enhance(rnd.uniform(0.85, 1.05))
    out = out.filter(ImageFilter.GaussianBlur(rnd.uniform(0.3, 0.9)))
    return out.resize((1600, int(1600 * out.height / out.width)))


def _perspective(src, dst):
    import numpy as np
    m = []
    for (x, y), (u, v) in zip(dst, src):
        m.append([x, y, 1, 0, 0, 0, -u * x, -u * y])
        m.append([0, 0, 0, x, y, 1, -v * x, -v * y])
    a = np.array(m, dtype=float)
    b = np.array(src, dtype=float).reshape(8)
    return np.linalg.solve(a, b).tolist()


def make_slide(title, bullets, kind, idx, rnd):
    accent, bg = PALETTES[idx % len(PALETTES)]
    img = Image.new("RGB", (1280, 720), bg)
    d = ImageDraw.Draw(img)
    d.rectangle((0, 0, 1280, 116), fill=accent)
    d.text((60, 26), title, fill="white", font=ImageFont.truetype(BOLD, 52))
    f = ImageFont.truetype(FONT, 38)
    for i, t in enumerate(bullets):
        d.text((70, 190 + i * 120), "• " + t, fill=(25, 30, 45), font=f)
    diagram(d, kind, (760, 170, 1220, 640), accent, rnd)
    d.text((60, 670), f"深度学习导论 · 第 {idx + 3} 讲", fill=(140, 140, 150), font=ImageFont.truetype(FONT, 22))
    return photographed(img, rnd)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--card", choices=["a", "b", "m"], required=True)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--font", help="regular CJK font file (bold uses the same unless --bold)")
    ap.add_argument("--bold")
    a = ap.parse_args()
    global FONT, BOLD
    if a.font:
        FONT, BOLD = a.font, a.bold or a.font
    rnd = random.Random(20261115 + "abm".index(a.card))
    a.out.mkdir(parents=True, exist_ok=True)
    n = 0
    for i, (title, bullets, kind) in enumerate(SLIDES[a.card]):
        make_slide(title, bullets, kind, i + 7 * "abm".index(a.card), rnd).save(
            a.out / f"{a.card}_slide_{i + 1:02d}.jpg", quality=88)
        n += 1
    print(f"set {a.card}: {n} slides in {a.out}")


if __name__ == "__main__":
    main()
