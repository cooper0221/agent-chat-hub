"""生成应用图标 icon.ico（和预览用的 icon.png）。"""
from PIL import Image, ImageDraw

S = 1024  # 先画大图再缩小，边缘更平滑
COLORS = [(217, 119, 87), (16, 163, 127), (59, 108, 246)]  # Claude / Codex / WorkBuddy


def bubble(d, cx, cy, r, color, tail_left):
    d.ellipse([cx - r, cy - r, cx + r, cy + r], fill=color)
    t = r * 0.55
    if tail_left:
        d.polygon([(cx - r * 0.75, cy + r * 0.35), (cx - r * 1.05, cy + r * 1.0), (cx - r * 0.2, cy + r * 0.8)], fill=color)
    else:
        d.polygon([(cx + r * 0.75, cy + r * 0.35), (cx + r * 1.05, cy + r * 1.0), (cx + r * 0.2, cy + r * 0.8)], fill=color)
    return t


img = Image.new("RGBA", (S, S), (0, 0, 0, 0))
d = ImageDraw.Draw(img)
d.rounded_rectangle([40, 40, S - 40, S - 40], radius=220, fill=(27, 28, 31))
r = 190
bubble(d, 360, 400, r, COLORS[0], True)
bubble(d, 664, 400, r, COLORS[1], False)
bubble(d, 512, 650, r, COLORS[2], True)
# 每个气泡里画三个小白点，像「正在说话」
for cx, cy in ((360, 400), (664, 400), (512, 650)):
    for dx in (-70, 0, 70):
        d.ellipse([cx + dx - 26, cy - 26, cx + dx + 26, cy + 26], fill=(255, 255, 255, 235))

img.resize((256, 256), Image.LANCZOS).save("icon.png")
img.save("icon.ico", sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])
print("ok")
