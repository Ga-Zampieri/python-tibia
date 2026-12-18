from src.region_picker import drag_rect, geometry


def test_monitor_to_the_left_or_above_keeps_its_place():
    # "3840x1080-1920+0" seria 1920 px a partir da borda direita, e cobriria só um monitor.
    assert geometry(3840, 1080, -1920, 0) == "3840x1080+-1920+0"
    assert geometry(1920, 2160, 0, -1080) == "1920x2160+0+-1080"


def test_drag_works_in_any_direction():
    assert drag_rect((10, 20), (5, 50)) == drag_rect((5, 50), (10, 20)) == (5, 20, 5, 30)
