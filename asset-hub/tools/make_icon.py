"""Build the Windows desktop icon for Asset Hub from the same motif as favicon.svg."""

from pathlib import Path

from PIL import Image, ImageDraw


def main() -> None:
    scale = 16
    size = 64 * scale
    image = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    gradient = Image.new("RGBA", (size, size))
    pixels = gradient.load()
    start = (23, 138, 116)
    end = (11, 78, 67)
    for y in range(size):
        for x in range(size):
            t = (x + y) / (2 * (size - 1))
            pixels[x, y] = tuple(round(a + (b - a) * t) for a, b in zip(start, end)) + (255,)
    mask = Image.new("L", (size, size), 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, size - 1, size - 1), radius=16 * scale, fill=255)
    image.paste(gradient, (0, 0), mask)
    draw = ImageDraw.Draw(image)
    mint = "#a9f3dc"
    width = round(3.2 * scale)
    radius = width // 2

    def line(points):
        pts = [(x * scale, y * scale) for x, y in points]
        draw.line(pts, fill=mint, width=width, joint="curve")
        for px, py in (pts[0], pts[-1]):
            draw.ellipse((px - radius, py - radius, px + radius, py + radius), fill=mint)

    line([(15, 20.5), (32, 12), (49, 20.5), (49, 43.5), (32, 52), (15, 43.5), (15, 20.5)])
    line([(15, 20.5), (32, 29.5), (49, 20.5)])
    line([(32, 29.5), (32, 52)])
    dot = 4.4 * scale
    draw.ellipse((32 * scale - dot, 29 * scale - dot, 32 * scale + dot, 29 * scale + dot), fill="#f0cf8c")

    target = Path(__file__).resolve().parent.parent / "static" / "img" / "asset-hub.ico"
    image.resize((256, 256), Image.Resampling.LANCZOS).save(
        target,
        format="ICO",
        sizes=[(256, 256), (128, 128), (64, 64), (48, 48), (32, 32), (16, 16)],
    )
    print(f"Created {target}")


if __name__ == "__main__":
    main()
