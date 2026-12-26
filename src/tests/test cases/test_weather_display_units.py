from datetime import datetime, timezone

import pytest
from matplotlib.backend_bases import MouseEvent
from matplotlib.figure import Figure

from dsh.weather_display import WeatherDisplay
from sdk.models.ws import WeatherData, WeatherStation, WeatherStationList


def test_wind_unit_radio_buttons_convert_display_only(monkeypatch):
    monkeypatch.setattr(Figure, 'show', lambda self: None)
    station = WeatherStation(ws_id='ws001', location='test', latitude=53.0, longitude=-2.0)
    reading = WeatherData(ws_id='ws001', obs_time=datetime.now(timezone.utc), wind_speed=10.0,
                          precipitation=1.0)
    store = WeatherStationList(weather_stations=[station], weather_data=[reading],
                               threshold_wind_avg=8.0, threshold_wind_gust=12.0)
    display = WeatherDisplay(store, station.ws_id)
    try:
        canvas = display.fig.canvas
        canvas.draw()
        selector = display.wind_unit_selector
        labels = {label.get_text(): label for label in selector.labels}
        assert selector.value_selected == 'm/s'
        for left, right in [('m/s', 'km/h'), ('knots', 'mph')]:
            a, b = labels[left].get_window_extent(), labels[right].get_window_extent()
            assert a.x1 < b.x0 and a.y0 + a.height / 2 == pytest.approx(b.y0 + b.height / 2)
            assert b.x1 < selector.ax.bbox.x1

        for unit, speed in [('km/h', 36.0), ('mph', 22.36936292), ('knots', 19.43844492), ('m/s', 10.0)]:
            box = labels[unit].get_window_extent()
            event = MouseEvent('button_press_event', canvas, *box.get_points().mean(axis=0), button=1)
            canvas.callbacks.process(event.name, event)
            assert selector.value_selected == display.wind_unit == unit
            assert display.wind_line.get_ydata()[0] == pytest.approx(speed)
            assert display.wind_line.get_label() == f'Wind Speed {speed:.2f} {unit}'
            assert display.wind_ax.get_ylabel() == f'Wind Speed [{unit}]'
            for name, line, ratio in [('Wind Avg', display.wind_avg_line, 0.8),
                                      ('Wind Gust', display.wind_gust_line, 1.2)]:
                assert line.get_ydata()[0] == pytest.approx(speed * ratio)
                assert display.attr_texts[name, 'threshold'].get_text() == f'{speed * ratio:.1f} {unit}'
                assert display.attr_texts[name, 'value'].get_text() == f'{speed:.1f} {unit}'
            assert display.attr_texts['Alarm', 'value'].get_text() == 'TRIGGERED'
            assert display.precip_line.get_ydata()[0] == 1.0
            assert (reading.wind_speed, store.threshold_wind_avg, store.threshold_wind_gust) == (10, 8, 12)
    finally:
        display._close_figure()
