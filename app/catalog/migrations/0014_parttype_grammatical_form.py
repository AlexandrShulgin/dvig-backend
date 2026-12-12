from re import compile as re_compile

from django.db import migrations, models


_WORD_RE = re_compile(r'[А-Яа-яЁё-]+')
_GENDER_TO_FORM = {
    'masc': 'masculine',
    'femn': 'feminine',
    'neut': 'neuter',
}


def _detect_grammatical_form(name, morph_analyzer):
    """Определяет форму по первому существительному в именительном падеже"""

    for word in _WORD_RE.findall(name or ''):
        nominative_nouns = [
            parsed
            for parsed in morph_analyzer.parse(word)
            if parsed.tag.POS == 'NOUN' and parsed.tag.case == 'nomn'
        ]
        if not nominative_nouns:
            continue

        parsed = max(nominative_nouns, key=lambda item: item.score)
        if parsed.tag.number == 'plur':
            return 'plural'
        return _GENDER_TO_FORM.get(parsed.tag.gender, '')

    return ''


def fill_part_type_grammatical_forms(apps, schema_editor):
    from pymorphy3 import MorphAnalyzer

    PartType = apps.get_model('catalog', 'PartType')
    morph_analyzer = MorphAnalyzer()
    part_types_to_update = []

    for part_type in PartType.objects.only('id', 'name').iterator(chunk_size=500):
        grammatical_form = _detect_grammatical_form(part_type.name, morph_analyzer)
        if not grammatical_form:
            continue
        part_type.grammatical_form = grammatical_form
        part_types_to_update.append(part_type)

    if part_types_to_update:
        PartType.objects.bulk_update(
            part_types_to_update,
            ['grammatical_form'],
            batch_size=500,
        )


def clear_part_type_grammatical_forms(apps, schema_editor):
    PartType = apps.get_model('catalog', 'PartType')
    PartType.objects.update(grammatical_form='')


class Migration(migrations.Migration):
    dependencies = [
        ('catalog', '0013_product_is_used_productstock_old_price_and_more'),
    ]

    operations = [
        migrations.AddField(
            model_name='parttype',
            name='grammatical_form',
            field=models.CharField(
                blank=True,
                choices=[
                    ('masculine', 'Мужской род'),
                    ('feminine', 'Женский род'),
                    ('neuter', 'Средний род'),
                    ('plural', 'Множественное число'),
                ],
                default='',
                help_text='Используется для согласования места установки в названии товара',
                max_length=16,
                verbose_name='Грамматическая форма',
            ),
        ),
        migrations.RunPython(
            fill_part_type_grammatical_forms,
            clear_part_type_grammatical_forms,
        ),
    ]
