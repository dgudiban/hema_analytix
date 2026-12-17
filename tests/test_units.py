"""Unit conversion for cell counts across lab conventions."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from app.utils.units import convert_value


def test_platelets_lakhs_to_k_per_ul():
    # 3.5 lakhs/cumm == 350 K/uL
    assert convert_value(3.5, "lakhs/cumm", "K/uL") == 350.0
    assert convert_value(367, "K/uL", "lakhs/cumm") == 3.67


def test_wbc_raw_cumm_to_k_per_ul():
    assert convert_value(5100, "cumm", "K/uL") == 5.1


def test_rbc_million_equivalences():
    assert convert_value(5, "million/cumm", "M/uL") == 5.0


def test_unknown_units_return_none():
    assert convert_value(12, "ng/mL", "K/uL") is None
    assert convert_value(None, "K/uL", "lakhs/cumm") is None
