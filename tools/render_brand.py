"""Render original geometric smoke/forecast artwork; maintainer-only Pillow tool.

Artwork is Apache-2.0 like the project. No external logo or font is used.
"""
from pathlib import Path
from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parents[1]
for size, suffix in ((256, ''), (512, '@2x')):
    scale = 4
    image = Image.new('RGBA', (size * scale, size * scale))
    draw = ImageDraw.Draw(image)
    factor = size * scale / 256
    def box(values):
        return tuple(round(v * factor) for v in values)
    # Three broad atmospheric bands with a rising forecast arrow.
    for bounds in ((0, 0, 176, 40), (40, 72, 232, 112), (0, 144, 136, 184)):
        draw.rounded_rectangle(box(bounds), radius=20*factor, fill='#638B99')
    points = [(24, 244), (104, 244), (184, 164), (244, 164)]
    draw.line([box(p) for p in points], fill='#D69A45', width=round(24*factor), joint='curve')
    draw.polygon([box(p) for p in ((220, 132), (256, 164), (220, 196))], fill='#D69A45')
    for x, y in (points[0], points[1]):
        draw.ellipse(box((x-12, y-12, x+12, y+12)), fill='#D69A45')
    image.resize((size, size), Image.Resampling.LANCZOS).save(
        ROOT / 'custom_components/canadian_smoke_forecast/brand' / f'icon{suffix}.png', optimize=True)
