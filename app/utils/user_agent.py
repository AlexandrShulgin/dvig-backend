from secrets import choice


DEVICE_PROFILES: tuple[tuple[str, str, str], ...] = (
    # Xiaomi / Redmi / Poco
    ('13', '2201117PG', 'TP1A.220624.014'),  # Xiaomi 11T Pro
    ('13', '2109119DG', 'TKQ1.220829.002'),  # Redmi Note 11
    ('14', '23113RKC6G', 'UKQ1.231003.002'),  # Xiaomi 14
    ('13', '22081212UG', 'TQ2A.230405.003'),  # Redmi Note 12 Pro
    ('14', '23049PCD8G', 'UKQ1.240105.001'),  # POCO F5
    ('13', '2107113SG', 'SP1A.210812.016'),  # Redmi Note 10 Pro
    ('13', '2207139PG', 'TP1A.220624.014'),  # Xiaomi 12 Lite
    ('12', '21061119CG', 'SKQ1.220303.001'),  # POCO X3 Pro
    ('13', '22101320G', 'TP1A.220624.014'),  # Xiaomi 12T Pro
    ('14', '24030PN60G', 'UKQ1.240227.001'),  # POCO F6 Pro
    # Samsung Galaxy
    ('13', 'SM-S918B', 'TP1A.220624.014'),  # Galaxy S23 Ultra
    ('14', 'SM-S921B', 'UP1A.231005.007'),  # Galaxy S24
    ('13', 'SM-A536B', 'TP1A.220624.014'),  # Galaxy A53 5G
    ('12', 'SM-F721B', 'SP1A.210812.016'),  # Galaxy Z Flip4
    ('13', 'SM-N986B', 'TP1A.220624.014'),  # Galaxy Note20 Ultra
    ('14', 'SM-A156B', 'UP1A.231005.007'),  # Galaxy A15
    ('13', 'SM-T970', 'TP1A.220624.014'),  # Galaxy Tab S7+
    ('11', 'SM-G991B', 'RP1A.200720.012'),  # Galaxy S21
    ('12', 'SM-A528B', 'SP1A.210812.016'),  # Galaxy A52s
    ('14', 'SM-X716B', 'UP1A.231005.007'),  # Galaxy Tab S9 Ultra
    # Google Pixel
    ('14', 'Pixel 8 Pro', 'UQ1A.240105.002'),  # Pixel 8 Pro
    ('13', 'Pixel 7', 'TQ3A.230805.001'),  # Pixel 7
    ('13', 'Pixel 6', 'TQ3A.230805.001'),  # Pixel 6
    ('14', 'Pixel 8', 'UQ1A.240105.002'),  # Pixel 8
    ('12', 'Pixel 5', 'SP1A.210812.016'),  # Pixel 5
    ('13', 'Pixel Fold', 'TQ3A.230805.001'),  # Pixel Fold
    # OnePlus
    ('13', 'OnePlus NE2211', 'TP1A.220624.014'),  # OnePlus 10 Pro
    ('14', 'OnePlus PHB110', 'UP1A.231005.007'),  # OnePlus 12
    ('13', 'OnePlus Nord CE 3', 'TP1A.220624.014'),  # Nord CE 3
    ('12', 'OnePlus 9 Pro', 'SP1A.210812.016'),  # OnePlus 9 Pro
    ('13', 'OnePlus 11R', 'TP1A.220624.014'),  # OnePlus 11R
    # Realme
    ('13', 'RMX3363', 'TP1A.220624.014'),  # Realme GT 2 Pro
    ('14', 'RMX3840', 'UKQ1.240105.002'),  # Realme 12 Pro+
    ('13', 'RMX3461', 'TP1A.220624.014'),  # Realme 9 Pro
    ('12', 'RMX3372', 'SP1A.210812.016'),  # Realme GT Neo 3T
    ('14', 'RMX3951', 'UP1A.231005.007'),  # Realme Narzo 70 Pro
    # Honor
    ('13', 'Honor Magic5 Pro', 'TP1A.220624.014'),  # Magic5 Pro
    ('14', 'Honor 90', 'UP1A.231005.007'),  # Honor 90
    ('13', 'Honor 70', 'TP1A.220624.014'),  # Honor 70
    ('12', 'Honor X9a', 'SP1A.210812.016'),  # Honor X9a
    # Oppo / Vivo
    ('13', 'OPPO CPH2477', 'TP1A.220624.014'),  # Oppo Reno10
    ('14', 'OPPO PHN110', 'UKQ1.240105.002'),  # Oppo Find N3
    ('13', 'Vivo V2250', 'TP1A.220624.014'),  # Vivo X90
    ('14', 'Vivo V2321', 'UP1A.231005.007'),  # Vivo V30
    # Motorola
    ('13', 'moto g54 5G', 'TP1A.220624.014'),  # Moto G54
    ('13', 'moto edge 40', 'TP1A.220624.014'),  # Edge 40
    ('12', 'moto g71 5G', 'SP1A.210812.016'),  # Moto G71
    ('14', 'moto razr 50', 'UP1A.231005.007'),  # Razr 50
    # Nokia / HMD
    ('13', 'Nokia X30 5G', 'TP1A.220624.014'),  # Nokia X30
    ('12', 'Nokia G60', 'SP1A.210812.016'),  # Nokia G60
    ('14', 'Nokia XR21', 'UP1A.231005.007'),  # Nokia XR21
    # Nothing Phone
    ('13', 'Nothing Phone (1)', 'TP1A.220624.014'),  # Nothing Phone 1
    ('14', 'Nothing Phone (2)', 'UP1A.231005.007'),  # Nothing Phone 2
    # ASUS
    ('13', 'ASUS_AI2201', 'TP1A.220624.014'),  # Zenfone 9
    ('14', 'ASUS_AI2301', 'UP1A.231005.007'),  # Zenfone 10
)


def get_fake_dalvik_user_agent() -> str:
    """Генерирует случайный User-Agent в формате Dalvik/2.1.0 на основе реальных профилей"""
    version, model, build = choice(DEVICE_PROFILES)
    return f'Dalvik/2.1.0 (Linux; U; Android {version}; {model} Build/{build})'
