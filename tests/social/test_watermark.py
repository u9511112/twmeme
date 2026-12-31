import asyncio
import io
import unittest

from PIL import Image, ImageDraw

from social.watermark import apply_watermark, watermark_enabled


def make_jpeg(width=800, height=600):
    img = Image.new("RGB", (width, height), (240, 240, 240))
    draw = ImageDraw.Draw(img)
    draw.rectangle([50, 50, width - 50, height - 50], fill=(60, 120, 200))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=90)
    return buf.getvalue()


def avg_diff(a: Image.Image, b: Image.Image, box) -> float:
    x0, y0, x1, y1 = box
    total = count = 0
    for y in range(y0, y1, 2):
        for x in range(x0, x1, 2):
            p0, p1 = a.getpixel((x, y)), b.getpixel((x, y))
            total += sum(abs(v - w) for v, w in zip(p0, p1))
            count += 1
    return total / max(1, count)


class WatermarkTests(unittest.TestCase):
    def test_watermark_visible_bottom_right_and_size_preserved(self):
        src = make_jpeg(800, 600)
        out = apply_watermark(src, "image/jpeg")
        a = Image.open(io.BytesIO(src)).convert("RGB")
        b = Image.open(io.BytesIO(out)).convert("RGB")
        self.assertEqual(a.size, b.size)
        self.assertNotEqual(src, out)
        bottom_right = avg_diff(a, b, (520, 500, 790, 590))
        top_left = avg_diff(a, b, (60, 60, 300, 200))
        self.assertGreater(bottom_right, top_left)

    def test_watermark_enabled_flag(self):
        self.assertTrue(watermark_enabled({}))
        self.assertFalse(watermark_enabled({"SOCIAL_WATERMARK": "off"}))
        self.assertFalse(watermark_enabled({"SOCIAL_WATERMARK": "0"}))


if __name__ == "__main__":
    unittest.main()
