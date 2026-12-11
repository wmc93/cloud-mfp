"""Copy colour calibration: chart → simulated print/scan → fitted correction."""
from __future__ import annotations

import pytest
from PIL import Image

from mfp import colorcal

DPI = 150


def print_and_scan(page: Image.Image) -> Image.Image:
    """A printer that prints dark with a warm cast and some cross-talk, as seen by the scanner."""
    luts = [[round(255 * (v / 255) ** g * k) for v in range(256)] for g, k in ((1.25, 0.97), (1.35, 0.95), (1.6, 0.9))]
    out = page.convert("RGB").point(luts[0] + luts[1] + luts[2])
    return out.convert("RGB", (0.92, 0.08, 0, 0, 0.05, 0.9, 0.05, 0, 0, 0.1, 0.9, 0))


def on_glass(page: Image.Image, upside_down: bool = False) -> Image.Image:
    """Placed by hand: a little crooked and off the corner."""
    if upside_down:
        page = page.rotate(180)
    page = page.rotate(0.7, resample=Image.Resampling.BICUBIC, fillcolor="white")
    bed = Image.new("RGB", page.size, (250, 250, 250))
    bed.paste(page, (7, 5))
    return bed


def mean_delta_e(measured) -> float:
    return sum(colorcal.delta_e(t, m) for t, m in zip(colorcal.patch_colors(), measured)) / len(measured)


def test_chart_layout():
    assert len(colorcal.patch_colors()) == len(colorcal.patch_centers_mm()) == 80
    page = colorcal.chart_page(DPI)
    assert page.size == (1240, 1754)
    assert page.getpixel((round(14 / 25.4 * DPI), round(14 / 25.4 * DPI))) == (0, 0, 0)  # corner square


def test_perfect_print_needs_no_correction():
    profile = colorcal.calibrate(on_glass(colorcal.chart_page(DPI)), DPI)
    assert profile["delta_e_before"] < 2.5 and profile["delta_e_after"] < 2.5


@pytest.mark.parametrize("upside_down", [False, True])
def test_correction_reduces_colour_difference(upside_down):
    chart = colorcal.chart_page(DPI)
    profile = colorcal.calibrate(on_glass(print_and_scan(chart), upside_down), DPI)
    assert profile["delta_e_before"] > 10
    # print the corrected chart and measure it again: the real result, not the fit residual
    after = mean_delta_e(colorcal.measure(on_glass(print_and_scan(colorcal.apply(chart, profile))), DPI))
    assert after < profile["delta_e_before"] / 2


def test_wrong_page_gives_clear_message():
    with pytest.raises(colorcal.CalibrationError, match="黑色方塊"):
        colorcal.calibrate(Image.new("RGB", (1240, 1754), "white"), DPI)


def test_scaled_print_is_rejected():
    chart = colorcal.chart_page(DPI)
    small = chart.resize((round(chart.width * 0.8), round(chart.height * 0.8)))
    bed = Image.new("RGB", chart.size, "white")
    bed.paste(small, (0, 0))
    with pytest.raises(colorcal.CalibrationError):
        colorcal.calibrate(bed, DPI)
