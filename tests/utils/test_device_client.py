import pytest

from app.utils.device_client import parse_client_app


@pytest.mark.parametrize(
    ('user_agent', 'expected'),
    [
        ('Happ/4.12.0/ios/2601010101010', 'Happ 4.12.0'),
        ('Happ/4.11.2/Android', 'Happ 4.11.2'),
        ('INCY/2.6.5/ios CFNetwork/3826.500.131 Darwin/24.5.0', 'INCY 2.6.5'),
        ('INCY/3.9.1/mac os x Dalvik/21.0.7+6-LTS', 'INCY 3.9.1'),
        ('ClashMeta/1.19.34; mihomo/1.19.34', 'ClashMeta 1.19.34'),
        ('FlClash X/v0.3.2 Platform/windows', 'FlClash X 0.3.2'),
        ('FlClashX/v0.3.2 core/v1.19.0 Platform/linux', 'FlClashX 0.3.2'),
        ('v2rayNG/1.10.2', 'v2rayNG 1.10.2'),
        ('Shadowrocket/3564 CFNetwork/3826.500.131 Darwin/24.5.0 iPhone17,1', 'Shadowrocket 3564'),
        ('Shax&Mat/1.2.0', 'Shax&Mat 1.2.0'),
        # Второй сегмент — платформа, а не версия.
        ('v2raytun/ios', 'v2RayTun'),
        ('Xray-Checker', 'Xray-Checker'),
        ('  Happ/4.12.0  ', 'Happ 4.12.0'),
    ],
)
def test_client_app_is_read_from_user_agent(user_agent, expected):
    assert parse_client_app(user_agent) == expected


@pytest.mark.parametrize('user_agent', [None, '', '   ', '/4.12.0', 42, {}])
def test_unusable_user_agent_gives_no_app(user_agent):
    assert parse_client_app(user_agent) is None


def test_long_user_agent_is_capped():
    assert len(parse_client_app('A' * 500)) == 64
