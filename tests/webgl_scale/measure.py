from PIL import Image
from pathlib import Path
import numpy as np
import sys


def sample(name, dpr):
    im = np.asarray(Image.open(Path(sys.argv[1]) / (name + ".png")).convert("RGB"))
    inside = im[: 350 * dpr, : 480 * dpr].min(axis=2) < 160
    mid = 190 * dpr
    widths = inside[mid - 110 * dpr : mid + 110 * dpr, :].sum(axis=0)
    lobes = np.where(widths > widths.max() * 0.65)[0]
    left, right = lobes[lobes < 240 * dpr], lobes[lobes > 240 * dpr]
    separation = right.mean() - left.mean()
    return np.array([widths.max(), widths[240 * dpr], separation], dtype=float) / dpr


base = sample("normal", 1)
double = sample("zoom", 1)
retina = sample("retina", 2)
print("Diameter / bond / distance", base, double, retina)
assert max(abs(2 * base - double)) <= 2
assert max(abs(base - retina)) <= 1.5
