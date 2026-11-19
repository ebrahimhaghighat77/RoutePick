from pathlib import Path

from PIL import Image, ImageDraw

ASSETS = Path(__file__).resolve().parent.parent / "assets"
SIZE = 1024
SS = 4
FILL_TOP, FILL_BOTTOM = (44, 50, 66), (16, 18, 24)
STEM, LIVE, PLAY = (236, 238, 243), (255, 90, 95), (76, 141, 255)
WIDTH = 80
RIM = 16
JUNCTION, STEM_END = (512, 560), 790
BRANCHES = [
    (LIVE, ((512, 560), (462, 470), (300, 470), (300, 359))),
    (PLAY, ((512, 560), (562, 470), (724, 470), (724, 359))),
]
NODE_R, NODE_W, JUNCTION_R = 59, 50, 60
NODES = [(300, 300), (724, 300)]


def pick(inset=0):
    tip, top, left, right = 980 - inset * 1.6, 20 + inset * 1.2, 64 + inset, 960 - inset
    return [
        ((512, tip), (420, tip), (left, 720), (left, 330)),
        ((left, 330), (left, top), (right, top), (right, 330)),
        ((right, 330), (right, 720), (604, tip), (512, tip)),
    ]


def bezier(p0, p1, p2, p3, steps=400):
    for i in range(steps + 1):
        t = i / steps
        u = 1 - t
        yield (u**3 * p0[0] + 3 * u * u * t * p1[0] + 3 * u * t * t * p2[0] + t**3 * p3[0],
               u**3 * p0[1] + 3 * u * u * t * p1[1] + 3 * u * t * t * p2[1] + t**3 * p3[1])


def gradient(a, b, horizontal):
    big = SIZE * SS
    strip = Image.new("RGBA", (big, 1) if horizontal else (1, big))
    for i in range(big):
        t = i / (big - 1)
        strip.putpixel((i, 0) if horizontal else (0, i), tuple(round(x + (y - x) * t) for x, y in zip(a, b)) + (255,))
    return strip.resize((big, big))


def shape_mask(curves):
    mask = Image.new("L", (SIZE * SS, SIZE * SS), 0)
    points = [(x * SS, y * SS) for c in curves for x, y in bezier(*c)]
    ImageDraw.Draw(mask).polygon(points, fill=255)
    return mask


def draw():
    img = Image.new("RGBA", (SIZE * SS, SIZE * SS), (0, 0, 0, 0))
    img.paste(gradient(LIVE, PLAY, True), (0, 0), shape_mask(pick()))
    img.paste(gradient(FILL_TOP, FILL_BOTTOM, False), (0, 0), shape_mask(pick(RIM)))
    d = ImageDraw.Draw(img)

    def disc(c, r, fill):
        d.ellipse(((c[0] - r) * SS, (c[1] - r) * SS, (c[0] + r) * SS, (c[1] + r) * SS), fill=fill)

    hole = Image.new("L", img.size, 0)
    for (color, curve), (x, y) in zip(BRANCHES, NODES):
        for p in bezier(*curve):
            disc(p, WIDTH / 2, color)
        disc((x, y), NODE_R + NODE_W / 2, color)
        r = NODE_R - NODE_W / 2
        ImageDraw.Draw(hole).ellipse(((x - r) * SS, (y - r) * SS, (x + r) * SS, (y + r) * SS), fill=255)
    img.paste(gradient(FILL_TOP, FILL_BOTTOM, False), (0, 0), hole)
    for y in range(JUNCTION[1], STEM_END + 1, 2):
        disc((JUNCTION[0], y), WIDTH / 2, STEM)
    disc(JUNCTION, JUNCTION_R, STEM)
    return img.resize((SIZE, SIZE), Image.LANCZOS)


def svg():
    hexc = lambda c: "#%02X%02X%02X" % c
    num = lambda v: f"{v:g}"
    path = lambda curves: "M" + " ".join(map(num, curves[0][0])) + "".join(
        "C" + " ".join(num(v) for p in c[1:] for v in p) for c in curves) + "Z"
    branches = "".join(f'<path d="{path([c])[:-1]}" stroke="{hexc(col)}"/>' for col, c in BRANCHES)
    nodes = "".join(f'<circle cx="{x}" cy="{y}" r="{NODE_R}" stroke="{hexc(col)}" stroke-width="{NODE_W}"/>' for (col, _), (x, y) in zip(BRANCHES, NODES))
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {SIZE} {SIZE}"><defs>'
        f'<linearGradient id="rp-rim"><stop offset="0" stop-color="{hexc(LIVE)}"/><stop offset="1" stop-color="{hexc(PLAY)}"/></linearGradient>'
        f'<linearGradient id="rp-fill" x2="0" y2="1"><stop offset="0" stop-color="{hexc(FILL_TOP)}"/><stop offset="1" stop-color="{hexc(FILL_BOTTOM)}"/></linearGradient></defs>'
        f'<path d="{path(pick())}" fill="url(#rp-rim)"/><path d="{path(pick(RIM))}" fill="url(#rp-fill)"/>'
        f'<g fill="none" stroke-width="{WIDTH}">{branches}{nodes}'
        f'<path d="M{JUNCTION[0]} {JUNCTION[1]}V{STEM_END}" stroke="{hexc(STEM)}" stroke-linecap="round"/></g>'
        f'<circle cx="{JUNCTION[0]}" cy="{JUNCTION[1]}" r="{JUNCTION_R}" fill="{hexc(STEM)}"/></svg>\n'
    )


if __name__ == "__main__":
    ASSETS.mkdir(parents=True, exist_ok=True)
    img = draw()
    img.save(ASSETS / "icon.ico", sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])
    img.resize((512, 512), Image.LANCZOS).save(ASSETS / "logo.png", optimize=True)
    (ASSETS / "logo.svg").write_text(svg(), encoding="utf-8")
    print(ASSETS)
