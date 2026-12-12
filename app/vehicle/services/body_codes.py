from typing import Any


# Код модели часто выглядит как "XXX-YYYY": до дефиса стоит регуляторный,
# рыночный или производственный префикс, после дефиса - код кузова/модели.
# Для подбора запчастей нам нужен именно код кузова/модели.
DROM_BODY_CODE_PREFIXES = {
    'B',  # Старый однобуквенный идентификатор; встречается в Drom вроде B-SJ.
    'E',  # Старый однобуквенный идентификатор легковых авто, нормы Showa 53 / 1978.
    'H',  # Старый однобуквенный идентификатор; встречается в Drom вроде H-VB.
    'J',  # Старый однобуквенный идентификатор норм конца 1970-х.
    'L',  # Старый однобуквенный идентификатор норм начала 1980-х.
    'M',  # Старый однобуквенный идентификатор; встречается в Drom вроде M-CA71V.
    'N',  # Старый однобуквенный идентификатор дизельных/спец. категорий.
    'P',  # Старый однобуквенный идентификатор дизельных/PM категорий.
    'Q',  # Старый однобуквенный идентификатор дизельных пассажирских авто.
    'S',  # Старый однобуквенный идентификатор норм конца 1980-х.
    'T',  # Старый однобуквенный идентификатор норм Heisei 1 / 1989.
    'U',  # Старый однобуквенный идентификатор низкоэмиссионных категорий.
    'V',  # Старый однобуквенный идентификатор; встречается в Drom вроде V-CL22V.
    'DA',  # До 2005: Heisei 9 / 1997 + low-emission H12, 1 звезда.
    'WA',  # До 2005: Heisei 9 / 1997 + low-emission H12, 1 звезда, парный класс.
    'DD',  # До 2005: Heisei 9 / 1997 + low-emission H12, 1 звезда.
    'WD',  # До 2005: Heisei 9 / 1997 + low-emission H12, 1 звезда, парный класс.
    'DG',  # До 2005: Heisei 9 / 1997 + low-emission H12, 1 звезда.
    'WG',  # До 2005: Heisei 9 / 1997 + low-emission H12, 1 звезда, парный класс.
    'DB',  # До 2005: Heisei 9 / 1997 + low-emission H12, 2 звезды.
    'WB',  # До 2005: Heisei 9 / 1997 + low-emission H12, 2 звезды, парный класс.
    'DE',  # До 2005: Heisei 9 / 1997 + low-emission H12, 2 звезды.
    'WE',  # До 2005: Heisei 9 / 1997 + low-emission H12, 2 звезды, парный класс.
    'DH',  # До 2005: Heisei 9 / 1997 + low-emission H12, 2 звезды.
    'WH',  # До 2005: Heisei 9 / 1997 + low-emission H12, 2 звезды, парный класс.
    'DC',  # До 2005: Heisei 9 / 1997 + low-emission H12, 3 звезды.
    'WC',  # До 2005: Heisei 9 / 1997 + low-emission H12, 3 звезды, парный класс.
    'DF',  # До 2005: Heisei 9 / 1997 + low-emission H12, 3 звезды.
    'WF',  # До 2005: Heisei 9 / 1997 + low-emission H12, 3 звезды, парный класс.
    'DJ',  # До 2005: Heisei 9 / 1997 + low-emission H12, 3 звезды.
    'WJ',  # До 2005: Heisei 9 / 1997 + low-emission H12, 3 звезды, парный класс.
    'DK',  # До 2005: Heisei 10 / 1998 + low-emission H12, 1 звезда.
    'WK',  # До 2005: Heisei 10 / 1998 + low-emission H12, 1 звезда, парный класс.
    'DN',  # До 2005: Heisei 10 / 1998 + low-emission H12, 1 звезда.
    'WN',  # До 2005: Heisei 10 / 1998 + low-emission H12, 1 звезда, парный класс.
    'DR',  # До 2005: Heisei 10 / 1998 + low-emission H12, 1 звезда.
    'WR',  # До 2005: Heisei 10 / 1998 + low-emission H12, 1 звезда, парный класс.
    'DL',  # До 2005: Heisei 10 / 1998 + low-emission H12, 2 звезды.
    'WL',  # До 2005: Heisei 10 / 1998 + low-emission H12, 2 звезды, парный класс.
    'DP',  # До 2005: Heisei 10 / 1998 + low-emission H12, 2 звезды.
    'WP',  # До 2005: Heisei 10 / 1998 + low-emission H12, 2 звезды, парный класс.
    'DS',  # До 2005: Heisei 10 / 1998 + low-emission H12, 2 звезды.
    'WS',  # До 2005: Heisei 10 / 1998 + low-emission H12, 2 звезды, парный класс.
    'DM',  # До 2005: Heisei 10 / 1998 + low-emission H12, 3 звезды.
    'WM',  # До 2005: Heisei 10 / 1998 + low-emission H12, 3 звезды, парный класс.
    'DQ',  # До 2005: Heisei 10 / 1998 + low-emission H12, 3 звезды.
    'WQ',  # До 2005: Heisei 10 / 1998 + low-emission H12, 3 звезды, парный класс.
    'DT',  # До 2005: Heisei 10 / 1998 + low-emission H12, 3 звезды.
    'WT',  # До 2005: Heisei 10 / 1998 + low-emission H12, 3 звезды, парный класс.
    'GF',  # До 2005: Heisei 10 / 1998, бензин/LPG, старый частый префикс.
    'GH',  # До 2005: Heisei 12 / 2000, бензин/LPG, старый частый префикс.
    'GD',  # До 2005: лёгкий коммерческий/kei, встречается в Drom вроде GD-HA12V.
    'GE',  # До 2005: старый двухбуквенный идентификатор бензин/LPG.
    'GK',  # До 2005: старый двухбуквенный идентификатор бензин/LPG.
    'TA',  # До 2005: Heisei 12 / 2000 + low-emission H12, 1 звезда.
    'TB',  # До 2005: Heisei 12 / 2000 + low-emission H12, 1 звезда.
    'XA',  # До 2005: Heisei 12 / 2000 + low-emission H12, 1 звезда, парный класс.
    'XB',  # До 2005: Heisei 12 / 2000 + low-emission H12, 1 звезда, парный класс.
    'LA',  # До 2005: Heisei 12 / 2000 + low-emission H12, 2 звезды.
    'LB',  # До 2005: Heisei 12 / 2000 + low-emission H12, 2 звезды.
    'YA',  # До 2005: Heisei 12 / 2000 + low-emission H12, 2 звезды, парный класс.
    'YB',  # До 2005: Heisei 12 / 2000 + low-emission H12, 2 звезды, парный класс.
    'UA',  # До 2005: Heisei 12 / 2000 + low-emission H12, 3 звезды.
    'UB',  # До 2005: Heisei 12 / 2000 + low-emission H12, 3 звезды.
    'ZA',  # До 2005: Heisei 12 / 2000 + low-emission H12, 3 звезды, парный класс.
    'ZB',  # До 2005: Heisei 12 / 2000 + low-emission H12, 3 звезды, парный класс.
    'TC',  # До 2005: Heisei 13 / 2001 + low-emission H12, 1 звезда.
    'XC',  # До 2005: Heisei 13 / 2001 + low-emission H12, 1 звезда, парный класс.
    'TD',  # До 2005: Heisei 13 / 2001 + low-emission H12, 1 звезда.
    'XD',  # До 2005: Heisei 13 / 2001 + low-emission H12, 1 звезда, парный класс.
    'LC',  # До 2005: Heisei 13 / 2001 + low-emission H12, 2 звезды.
    'YC',  # До 2005: Heisei 13 / 2001 + low-emission H12, 2 звезды, парный класс.
    'LD',  # До 2005: Heisei 13 / 2001 + low-emission H12, 2 звезды.
    'YD',  # До 2005: Heisei 13 / 2001 + low-emission H12, 2 звезды, парный класс.
    'UC',  # До 2005: Heisei 13 / 2001 + low-emission H12, 3 звезды.
    'ZC',  # До 2005: Heisei 13 / 2001 + low-emission H12, 3 звезды, парный класс.
    'UD',  # До 2005: Heisei 13 / 2001 + low-emission H12, 3 звезды.
    'ZD',  # До 2005: Heisei 13 / 2001 + low-emission H12, 3 звезды, парный класс.
    'TE',  # До 2005: Heisei 14 / 2002 + low-emission H12, 1 звезда.
    'XE',  # До 2005: Heisei 14 / 2002 + low-emission H12, 1 звезда, парный класс.
    'TF',  # До 2005: Heisei 14 / 2002 + low-emission H12, 1 звезда.
    'XF',  # До 2005: Heisei 14 / 2002 + low-emission H12, 1 звезда, парный класс.
    'TG',  # До 2005: Heisei 14 / 2002 + low-emission H12, 1 звезда.
    'XG',  # До 2005: Heisei 14 / 2002 + low-emission H12, 1 звезда, парный класс.
    'TH',  # До 2005: Heisei 14 / 2002 + low-emission H12, 1 звезда.
    'XH',  # До 2005: Heisei 14 / 2002 + low-emission H12, 1 звезда, парный класс.
    'LE',  # До 2005: Heisei 14 / 2002 + low-emission H12, 2 звезды.
    'YE',  # До 2005: Heisei 14 / 2002 + low-emission H12, 2 звезды, парный класс.
    'LF',  # До 2005: Heisei 14 / 2002 + low-emission H12, 2 звезды.
    'YF',  # До 2005: Heisei 14 / 2002 + low-emission H12, 2 звезды, парный класс.
    'LG',  # До 2005: Heisei 14 / 2002 + low-emission H12, 2 звезды.
    'YG',  # До 2005: Heisei 14 / 2002 + low-emission H12, 2 звезды, парный класс.
    'LH',  # До 2005: Heisei 14 / 2002 + low-emission H12, 2 звезды.
    'YH',  # До 2005: Heisei 14 / 2002 + low-emission H12, 2 звезды, парный класс.
    'UE',  # До 2005: Heisei 14 / 2002 + low-emission H12, 3 звезды.
    'ZE',  # До 2005: Heisei 14 / 2002 + low-emission H12, 3 звезды, парный класс.
    'UF',  # До 2005: Heisei 14 / 2002 + low-emission H12, 3 звезды.
    'ZF',  # До 2005: Heisei 14 / 2002 + low-emission H12, 3 звезды, парный класс.
    'UG',  # До 2005: Heisei 14 / 2002 + low-emission H12, 3 звезды.
    'ZG',  # До 2005: Heisei 14 / 2002 + low-emission H12, 3 звезды, парный класс.
    'UH',  # До 2005: Heisei 14 / 2002 + low-emission H12, 3 звезды.
    'ZH',  # До 2005: Heisei 14 / 2002 + low-emission H12, 3 звезды, парный класс.
    'TN',  # До 2005: low-emission H12, 1 звезда.
    'TP',  # До 2005: low-emission H12, 1 звезда.
    'TQ',  # До 2005: low-emission H12, 1 звезда.
    'TR',  # До 2005: low-emission H12, 1 звезда.
    'TS',  # До 2005: low-emission H12, 1 звезда.
    'LN',  # До 2005: low-emission H12, 2 звезды.
    'LP',  # До 2005: low-emission H12, 2 звезды.
    'LQ',  # До 2005: low-emission H12, 2 звезды.
    'LR',  # До 2005: low-emission H12, 2 звезды.
    'LS',  # До 2005: low-emission H12, 2 звезды.
    'UN',  # До 2005: low-emission H12, 3 звезды.
    'UP',  # До 2005: low-emission H12, 3 звезды.
    'UQ',  # До 2005: low-emission H12, 3 звезды.
    'UR',  # До 2005: low-emission H12, 3 звезды.
    'US',  # До 2005: low-emission H12, 3 звезды.
    'DU',  # До 2005: Heisei 11 / 1999 + low-emission H12, 1 звезда.
    'WU',  # До 2005: Heisei 11 / 1999 + low-emission H12, 1 звезда, парный класс.
    'DV',  # До 2005: Heisei 11 / 1999 + low-emission H12, 2 звезды.
    'WV',  # До 2005: Heisei 11 / 1999 + low-emission H12, 2 звезды, парный класс.
    'DW',  # До 2005: Heisei 11 / 1999 + low-emission H12, 3 звезды.
    'WW',  # До 2005: Heisei 11 / 1999 + low-emission H12, 3 звезды, парный класс.
    'TJ',  # До 2005: Heisei 15 / 2003 + low-emission H12, 1 звезда.
    'XJ',  # До 2005: Heisei 15 / 2003 + low-emission H12, 1 звезда, парный класс.
    'TK',  # До 2005: Heisei 15 / 2003 + low-emission H12, 1 звезда.
    'XK',  # До 2005: Heisei 15 / 2003 + low-emission H12, 1 звезда, парный класс.
    'TL',  # До 2005: Heisei 15 / 2003 + low-emission H12, 1 звезда.
    'XL',  # До 2005: Heisei 15 / 2003 + low-emission H12, 1 звезда, парный класс.
    'LJ',  # До 2005: Heisei 15 / 2003 + low-emission H12, 2 звезды.
    'YJ',  # До 2005: Heisei 15 / 2003 + low-emission H12, 2 звезды, парный класс.
    'LK',  # До 2005: Heisei 15 / 2003 + low-emission H12, 2 звезды.
    'YK',  # До 2005: Heisei 15 / 2003 + low-emission H12, 2 звезды, парный класс.
    'LL',  # До 2005: Heisei 15 / 2003 + low-emission H12, 2 звезды.
    'YL',  # До 2005: Heisei 15 / 2003 + low-emission H12, 2 звезды, парный класс.
    'UJ',  # До 2005: Heisei 15 / 2003 + low-emission H12, 3 звезды.
    'ZJ',  # До 2005: Heisei 15 / 2003 + low-emission H12, 3 звезды, парный класс.
    'UK',  # До 2005: Heisei 15 / 2003 + low-emission H12, 3 звезды.
    'ZK',  # До 2005: Heisei 15 / 2003 + low-emission H12, 3 звезды, парный класс.
    'UL',  # До 2005: Heisei 15 / 2003 + low-emission H12, 3 звезды.
    'ZL',  # До 2005: Heisei 15 / 2003 + low-emission H12, 3 звезды, парный класс.
    'PA',  # До 2005: Heisei 15 / 2003 + PM 75% reduction.
    'VA',  # До 2005: Heisei 15 / 2003 + PM 75% reduction, парный класс.
    'PB',  # До 2005: Heisei 15 / 2003 + PM 85% reduction.
    'VB',  # До 2005: Heisei 15 / 2003 + PM 85% reduction, парный класс.
    'PC',  # До 2005: Heisei 15 / 2003 + low-emission + PM 75% reduction.
    'VC',  # До 2005: Heisei 15 / 2003 + low-emission + PM 75% reduction, парный класс.
    'PD',  # До 2005: Heisei 15 / 2003 + low-emission + PM 85% reduction.
    'VD',  # До 2005: Heisei 15 / 2003 + low-emission + PM 85% reduction, парный класс.
    'PE',  # До 2005: Heisei 15 / 2003 + 2 звезды + PM 75% reduction.
    'VE',  # До 2005: Heisei 15 / 2003 + 2 звезды + PM 75% reduction, парный класс.
    'PF',  # До 2005: Heisei 15 / 2003 + 2 звезды + PM 85% reduction.
    'VF',  # До 2005: Heisei 15 / 2003 + 2 звезды + PM 85% reduction, парный класс.
    'PG',  # До 2005: Heisei 15 / 2003 + 3 звезды + PM 75% reduction.
    'VG',  # До 2005: Heisei 15 / 2003 + 3 звезды + PM 75% reduction, парный класс.
    'PH',  # До 2005: Heisei 15 / 2003 + 3 звезды + PM 85% reduction.
    'VH',  # До 2005: Heisei 15 / 2003 + 3 звезды + PM 85% reduction, парный класс.
    'TM',  # До 2005: Heisei 16 / 2004 + low-emission H12, 1 звезда.
    'XM',  # До 2005: Heisei 16 / 2004 + low-emission H12, 1 звезда, парный класс.
    'LM',  # До 2005: Heisei 16 / 2004 + low-emission H12, 2 звезды.
    'YM',  # До 2005: Heisei 16 / 2004 + low-emission H12, 2 звезды, парный класс.
    'UM',  # До 2005: Heisei 16 / 2004 + low-emission H12, 3 звезды.
    'ZM',  # До 2005: Heisei 16 / 2004 + low-emission H12, 3 звезды, парный класс.
    'PJ',  # До 2005: Heisei 16 / 2004 + PM 75% reduction.
    'VJ',  # До 2005: Heisei 16 / 2004 + PM 75% reduction, парный класс.
    'PK',  # До 2005: Heisei 16 / 2004 + PM 85% reduction.
    'VK',  # До 2005: Heisei 16 / 2004 + PM 85% reduction, парный класс.
    'PL',  # До 2005: Heisei 16 / 2004 + low-emission + PM 75% reduction.
    'VL',  # До 2005: Heisei 16 / 2004 + low-emission + PM 75% reduction, парный класс.
    'PM',  # До 2005: Heisei 16 / 2004 + low-emission + PM 85% reduction.
    'VM',  # До 2005: Heisei 16 / 2004 + low-emission + PM 85% reduction, парный класс.
    'PN',  # До 2005: Heisei 16 / 2004 + 2 звезды + PM 75% reduction.
    'VN',  # До 2005: Heisei 16 / 2004 + 2 звезды + PM 75% reduction, парный класс.
    'PP',  # До 2005: Heisei 16 / 2004 + 2 звезды + PM 85% reduction.
    'VP',  # До 2005: Heisei 16 / 2004 + 2 звезды + PM 85% reduction, парный класс.
    'PQ',  # До 2005: Heisei 16 / 2004 + 3 звезды + PM 75% reduction.
    'VQ',  # До 2005: Heisei 16 / 2004 + 3 звезды + PM 75% reduction, парный класс.
    'PR',  # До 2005: Heisei 16 / 2004 + 3 звезды + PM 85% reduction.
    'VR',  # До 2005: Heisei 16 / 2004 + 3 звезды + PM 85% reduction, парный класс.
    'AAA',  # После 2005: бензин/LPG hybrid, passenger, base emission level.
    'ABA',  # После 2005: бензин/LPG non-hybrid, passenger, base emission level.
    'ACA',  # После 2005: diesel hybrid, passenger, base emission level.
    'ADA',  # После 2005: diesel non-hybrid, passenger, base emission level.
    'CAA',  # После 2005: бензин/LPG hybrid, passenger, 50% reduction.
    'CBA',  # После 2005: бензин/LPG non-hybrid, passenger, 50% reduction.
    'CCA',  # После 2005: diesel hybrid, passenger, 50% reduction.
    'CDA',  # После 2005: diesel non-hybrid, passenger, 50% reduction.
    'DAA',  # После 2005: бензин/LPG hybrid, passenger, 75% reduction.
    'DBA',  # После 2005: бензин/LPG non-hybrid, passenger, 75% reduction.
    'DCA',  # После 2005: diesel hybrid, passenger, 75% reduction.
    'DDA',  # После 2005: diesel non-hybrid, passenger, 75% reduction.
    'DLA',  # После 2005: plug-in hybrid / PHEV, common Drom/JDM prefix.
    'EBD',  # После 2005: лёгкий коммерческий/kei cargo, base emission level.
    'GBD',  # После 2005: лёгкий коммерческий/kei cargo, 50% reduction.
    'HBD',  # После 2005: лёгкий коммерческий/kei cargo, 75% reduction.
    'KDA',  # После 2005: дизельный passenger/SUV, newer/alternate diesel identifier.
    'LDA',  # После 2005: дизельный passenger/SUV, common diesel identifier.
    'QDF',  # После 2005: коммерческий дизель, часто vans/minibuses.
    'ADF',  # После 2005: коммерческий дизель, base emission level.
    'ABF',  # После 2005: commercial бензин/LPG non-hybrid, base emission level.
    'CBF',  # После 2005: commercial бензин/LPG non-hybrid, 50% reduction.
    'DBF',  # После 2005: commercial бензин/LPG non-hybrid, 75% reduction.
    'ZAA',  # После 2005: battery electric vehicle / EV.
    '2AA',  # После 2016: бензин/LPG hybrid passenger, newer MLIT 3-char generation.
    '2BA',  # После 2016: бензин/LPG non-hybrid passenger, newer MLIT 3-char generation.
    '2CA',  # После 2016: diesel hybrid passenger, newer MLIT 3-char generation.
    '2DA',  # После 2016: diesel non-hybrid passenger, newer MLIT 3-char generation.
    '3AA',  # После 2018: бензин/LPG hybrid passenger, H30 / 2018 emission regulation.
    '3BA',  # После 2018: бензин/LPG non-hybrid passenger, H30 / 2018 emission regulation.
    '3CA',  # После 2018: diesel hybrid passenger, H30 / 2018 emission regulation.
    '3DA',  # После 2018: diesel non-hybrid passenger, H30 / 2018 emission regulation.
    '3DF',  # После 2018: commercial diesel, H30 / 2018 emission regulation.
    '3LA',  # После 2018: plug-in hybrid / PHEV, H30 / 2018 generation.
    '4AA',  # После 2018: бензин/LPG hybrid passenger, low-emission 25% level.
    '4BA',  # После 2018: бензин/LPG non-hybrid passenger, low-emission 25% level.
    '4CA',  # После 2018: diesel hybrid passenger, low-emission 25% level.
    '4DA',  # После 2018: diesel non-hybrid passenger, low-emission 25% level.
    '4LA',  # После 2018: plug-in hybrid / PHEV, low-emission 25% level.
    '5AA',  # После 2018: бензин/LPG hybrid passenger, low-emission 50% level.
    '5BA',  # После 2018: бензин/LPG non-hybrid passenger, low-emission 50% level.
    '5CA',  # После 2018: diesel hybrid passenger, low-emission 50% level.
    '5DA',  # После 2018: diesel non-hybrid passenger, low-emission 50% level.
    '5DF',  # После 2018: commercial diesel, low-emission 50% level.
    '5LA',  # После 2018: plug-in hybrid / PHEV, low-emission 50% level.
    '6AA',  # После 2018: бензин/LPG hybrid passenger, low-emission 75% level.
    '6BA',  # После 2018: бензин/LPG non-hybrid passenger, low-emission 75% level.
    '6CA',  # После 2018: diesel hybrid passenger, low-emission 75% level.
    '6DA',  # После 2018: diesel non-hybrid passenger, low-emission 75% level.
    '6LA',  # После 2018: plug-in hybrid / PHEV, low-emission 75% level.
    '7AA',  # После 2020: бензин/LPG hybrid passenger, upper-limit regulation level.
    '7BA',  # После 2020: бензин/LPG non-hybrid passenger, upper-limit regulation level.
    '7CA',  # После 2020: diesel hybrid passenger, upper-limit regulation level.
    '7DA',  # После 2020: diesel non-hybrid passenger, upper-limit regulation level.
    '8AA',  # После 2020: бензин/LPG hybrid passenger, H32 / 2020 regulation.
    '8BA',  # После 2020: бензин/LPG non-hybrid passenger, H32 / 2020 regulation.
    '8CA',  # После 2020: diesel hybrid passenger, H32 / 2020 regulation.
    '8DA',  # После 2020: diesel non-hybrid passenger, H32 / 2020 regulation.
    '9AA',  # После 2024: бензин/LPG hybrid passenger, Reiwa 6 / 2024 regulation.
    '9BA',  # После 2024: бензин/LPG non-hybrid passenger, Reiwa 6 / 2024 regulation.
    '9CA',  # После 2024: diesel hybrid passenger, Reiwa 6 / 2024 regulation.
    '9DA',  # После 2024: diesel non-hybrid passenger, Reiwa 6 / 2024 regulation.
    'SKG',  # После 2005: commercial diesel truck/bus class, common JDM prefix.
    'TKG',  # После 2005: commercial diesel truck/bus class, common JDM prefix.
    'QKG',  # После 2005: commercial diesel truck/bus class, common JDM prefix.
    '2DG',  # После 2016: commercial diesel truck/bus class, newer MLIT generation.
    '2KG',  # После 2016: commercial diesel truck/bus class, newer MLIT generation.
    '2PG',  # После 2016: commercial diesel truck/bus class, newer MLIT generation.
    '2RG',  # После 2016: commercial diesel truck/bus class, newer MLIT generation.
    '2SG',  # После 2016: commercial diesel truck/bus class, newer MLIT generation.
}

GLOBAL_BODY_CODE_PREFIXES = {
    'AZLK',  # СССР/Россия: АЗЛК / Москвич, например AZLK-2141.
    'AURUS',  # Россия: Aurus, производственный/марочный префикс до цифрового кода.
    'BAZ',  # СССР/Россия: Брянский автозавод, марочный префикс до модели.
    'BELAZ',  # СНГ: БелАЗ, марочный префикс до модели.
    'CHAZ',  # Россия: ЧАЗ, марочный префикс до модели.
    'GAZ',  # СССР/Россия: ГАЗ, например GAZ-24.
    'IZH',  # СССР/Россия: ИЖ, например IZH-2126.
    'KAMAZ',  # Россия: КАМАЗ, марочный префикс до модели.
    'KAVZ',  # СССР/Россия: КАвЗ, марочный префикс до модели.
    'LAZ',  # СССР/Украина: ЛАЗ, марочный префикс до модели.
    'LIAZ',  # СССР/Россия: ЛиАЗ, марочный префикс до модели.
    'MAZ',  # СНГ: МАЗ, марочный префикс до модели.
    'MOSKVICH',  # СССР/Россия: Москвич, марочный префикс до модели.
    'PAZ',  # СССР/Россия: ПАЗ, марочный префикс до модели.
    'RAF',  # СССР/Латвия: РАФ, марочный префикс до модели.
    'SOLLERS',  # Россия: Sollers, марочный префикс до модели.
    'UAZ',  # СССР/Россия: УАЗ, например UAZ-469.
    'URAL',  # СССР/Россия: Урал, марочный префикс до модели.
    'VAZ',  # СССР/Россия: ВАЗ, например VAZ-2108.
    'ZAZ',  # СССР/Украина: ЗАЗ, например ZAZ-968.
    'ZIL',  # СССР/Россия: ЗИЛ, марочный префикс до модели.
    'АЗЛК',  # СССР/Россия: АЗЛК / Москвич, например АЗЛК-2141.
    'АУРУС',  # Россия: Aurus, марочный префикс до модели.
    'БЕЛАЗ',  # СНГ: БелАЗ, марочный префикс до модели.
    'ВАЗ',  # СССР/Россия: ВАЗ, например ВАЗ-2108.
    'ГАЗ',  # СССР/Россия: ГАЗ, например ГАЗ-24.
    'ЗАЗ',  # СССР/Украина: ЗАЗ, например ЗАЗ-968.
    'ЗИЛ',  # СССР/Россия: ЗИЛ, марочный префикс до модели.
    'ИЖ',  # СССР/Россия: ИЖ, например ИЖ-2126.
    'КАВЗ',  # СССР/Россия: КАвЗ, марочный префикс до модели.
    'КАМАЗ',  # Россия: КАМАЗ, марочный префикс до модели.
    'ЛАЗ',  # СССР/Украина: ЛАЗ, марочный префикс до модели.
    'ЛИАЗ',  # СССР/Россия: ЛиАЗ, марочный префикс до модели.
    'МАЗ',  # СНГ: МАЗ, марочный префикс до модели.
    'МОСКВИЧ',  # СССР/Россия: Москвич, марочный префикс до модели.
    'ПАЗ',  # СССР/Россия: ПАЗ, марочный префикс до модели.
    'РАФ',  # СССР/Латвия: РАФ, марочный префикс до модели.
    'СОЛЛЕРС',  # Россия: Sollers, марочный префикс до модели.
    'УАЗ',  # СССР/Россия: УАЗ, например УАЗ-469.
    'УРАЛ',  # СССР/Россия: Урал, марочный префикс до модели.
}

BODY_CODE_PREFIXES = DROM_BODY_CODE_PREFIXES | GLOBAL_BODY_CODE_PREFIXES


def normalize_body_code(value: Any) -> str:
    """
    Возвращает канонический номер кузова для поиска совместимых запчастей.

    Drom часто добавляет до номера кузова экологический/регистрационный префикс,
    а после номера - код комплектации. Сырой код сохраняется отдельно в алиасах.
    """

    code = ' '.join(str(value or '').split())
    if '-' not in code:
        return code

    parts = [part.strip() for part in code.split('-') if part.strip()]
    if not parts:
        return ''
    if len(parts) == 1:
        return parts[0]

    if len(parts) >= 3:
        return parts[1]

    left, right = parts[0], parts[1]
    if left.upper() in BODY_CODE_PREFIXES or _looks_like_global_prefix(left=left, right=right):
        return right

    if right.isdigit() and left.isdigit():
        return right

    if _looks_like_grade_suffix(right):
        return left

    return right


def _looks_like_grade_suffix(value: str) -> bool:
    value = value.strip()
    return bool(value) and any(char.isalpha() for char in value) and not any(char.isdigit() for char in value)


def _looks_like_global_prefix(*, left: str, right: str) -> bool:
    left = left.strip()
    right = right.strip()
    if not left or not right or not any(char.isdigit() for char in right):
        return False

    if left[:1].lower() == 'e' and left[1:].isdigit():
        return True

    return len(left) <= 12 and not any(char.isdigit() for char in left)
