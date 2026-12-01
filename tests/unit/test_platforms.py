from mirswitch.env.platforms import PLATFORMS


def test_beta16_breakout_modes():
    p = PLATFORMS["x86_64-mirlab_beta16-r0"]
    assert p.hwsku == "MirLab-Beta16"
    assert len(p.ports) == 16
    for port in p.ports:
        assert port.breakout_modes == ("1x200G", "2x100G")
        assert "4x50G" not in port.breakout_modes
        assert port.speed_g == 200
    assert (p.n_fans, p.n_psus, p.n_thermals) == (6, 2, 3)


def test_alpha32_and_lanes():
    p = PLATFORMS["x86_64-mirlab_alpha32-r0"]
    assert p.hwsku == "MirLab-Alpha32"
    assert p.manufacturer == "MirLab"
    assert len(p.ports) == 32
    assert p.ports[3].lanes == (12, 13, 14, 15)
    assert p.ports[0].breakout_modes == ("1x100G",)
    assert (p.n_fans, p.n_psus, p.n_thermals) == (4, 2, 3)
    b = PLATFORMS["x86_64-mirlab_beta16-r0"]
    assert b.ports[2].lanes == tuple(range(16, 24))
