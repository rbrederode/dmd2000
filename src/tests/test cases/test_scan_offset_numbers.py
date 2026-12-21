"""Whole-number JSON scan parameters preserve their physical meaning."""
import pytest

from sdk.models.target import OffsetScan, FivePointScan
from sdk.util.xbase import XAPIValidationFailed


@pytest.mark.parametrize('offset,rate,angle,end', [(-6,.2,90,6),(6,-.2,90,-6),(-6,0,0,-6)])
def test_offset_scan_round_trip_accepts_integer_parameters(offset,rate,angle,end):
    scan = OffsetScan.from_dict({'_type':'OffsetScan','offset':offset,'rate':rate,'angle':angle})
    assert scan.offset == offset and scan.rate == rate and scan.angle == angle
    assert all(type(getattr(scan,key)) is float for key in ('offset','rate','angle'))
    assert scan.offset + scan.rate*60 == pytest.approx(end)
    restored = OffsetScan.from_dict(scan.to_dict())
    assert (restored.offset,restored.rate,restored.angle) == (scan.offset,scan.rate,scan.angle)


@pytest.mark.parametrize('offset,direction', [(2,'N'),(0,'C')])
def test_five_point_scan_accepts_integer_spacing(offset,direction):
    scan = FivePointScan.from_dict({'_type':'FivePointScan','offset':offset,'direction':direction})
    assert scan.offset == offset and type(scan.offset) is float
    assert scan.direction == direction


@pytest.mark.parametrize('field,value', [('offset',True),('offset','-6'),('rate',False),('angle','90')])
def test_offset_scan_does_not_coerce_non_numeric_values(field,value):
    with pytest.raises(XAPIValidationFailed):
        OffsetScan(**{field:value})


@pytest.mark.parametrize('value', [True, None, '5', 0, -1, float('inf'), float('nan')])
def test_offset_lead_requires_positive_finite_seconds(value):
    with pytest.raises(XAPIValidationFailed):
        OffsetScan(lead_seconds=value)


def test_offset_lead_defaults_and_round_trips():
    assert OffsetScan.from_dict({'_type': 'OffsetScan'}).lead_seconds == 5.0
    assert OffsetScan.from_dict(OffsetScan(lead_seconds=8).to_dict()).lead_seconds == 8.0
