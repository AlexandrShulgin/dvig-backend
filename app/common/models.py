from secrets import randbelow

from django.db import models
from django.utils import timezone

from PIL import Image
from slugify import slugify

from utils import hashing
from common.fields import SmartImageField


RANDOM_ID_MIN = 100_000_000
RANDOM_ID_MAX = 999_999_999


def generate_random_id() -> int:
    """Случайный девятизначный идентификатор"""

    return RANDOM_ID_MIN + randbelow(RANDOM_ID_MAX - RANDOM_ID_MIN + 1)


class RandomIdModel(models.Model):
    """Случайный девятизначный первичный ключ вместо sequential pk"""

    id = models.PositiveBigIntegerField(verbose_name='ID', primary_key=True, default=generate_random_id, editable=False)

    class Meta:
        abstract = True

    def save(self, *args, **kwargs):
        if self._state.adding and type(self).objects.filter(pk=self.pk).exists():
            self.pk = self.generate_unique_id()
        super().save(*args, **kwargs)

    @classmethod
    def generate_unique_id(cls) -> int:
        for _ in range(10):
            candidate = generate_random_id()
            if not cls.objects.filter(pk=candidate).exists():
                return candidate

        raise RuntimeError('Не удалось сгенерировать уникальный ID')


def create_or_update_by_id(*, objects_map: dict, model_cls: type, object_id: int, data: dict, map_key=None):
    """Создаёт объект по id или обновляет существующий через update_if_changed"""

    key = object_id if map_key is None else map_key
    obj = objects_map.get(key)

    if not obj:
        obj = model_cls.objects.create(id=object_id, **data)
        objects_map[key] = obj
        return obj

    obj.update_if_changed(data=data)

    return obj


class MapQuerySet(models.QuerySet):
    """QuerySet с построением map по полям"""

    def get_map(
        self, field_name: str | None = None, field_names: list[str] | None = None, *, strict: bool = True
    ) -> dict:
        """
        Возвращает словарь {ключ -> объект} по одному или нескольким полям

        Примеры:
            С фильтрами:
            User.objects.filter(is_active=True).get_map()           -> {id: user, ...}
            User.objects.filter(is_active=True).get_map('username') -> {username: user, ...}
            User.objects.get_map('city', strict=False)              -> {city: last_user, ...}

            Без фильтров:
            User.objects.get_map(field_names=['email'])             -> {email: user, ...}
            User.objects.get_map(field_names=['city', 'status'])    -> {('Москва', 'active'): user, ...}
        """

        if field_name and field_names:
            raise ValueError('Нельзя передавать field_name и field_names одновременно')

        result: dict = {}

        if field_name:
            for obj in self.iterator(chunk_size=2500):
                key = getattr(obj, field_name)
                if strict and key in result:
                    raise ValueError(f'Дублирующийся ключ {key}')
                result[key] = obj
            return result

        if not field_names:
            for obj in self.iterator(chunk_size=2500):
                if strict and obj.pk in result:
                    raise ValueError(f'Дублирующийся ключ {obj.pk}')
                result[obj.pk] = obj
            return result

        for obj in self.iterator(chunk_size=2500):
            key = tuple(getattr(obj, f) for f in field_names)
            if strict and key in result:
                raise ValueError(f'Дублирующийся ключ {key}')
            result[key] = obj

        return result


class MapManager(models.Manager.from_queryset(MapQuerySet)):
    """Менеджер с методом get_map и поддержкой filter(...).get_map(...)"""


class ActiveModel(models.Model):
    """Флаг активности"""

    is_active = models.BooleanField(verbose_name='Активен?', default=True)

    class Meta:
        abstract = True


class SortOrderMixin(models.Model):
    """Единое поле сортировки для сущностей с ручным порядком"""

    sort_order: int = models.PositiveSmallIntegerField(verbose_name='Порядок сортировки', default=0, db_index=True)

    class Meta:
        abstract = True


class TimeStampedModel(models.Model):
    """Базовые timestamp поля"""

    created_at = models.DateTimeField(verbose_name='Создан', auto_now_add=True)
    updated_at = models.DateTimeField(verbose_name='Обновлён', auto_now=True)
    # edited_at = models.DateTimeField(verbose_name='Изменён', blank=True, null=True)

    class Meta:
        abstract = True


class SlugModelMixin:
    """Автоматическая генерация slug"""

    def save(self, *args, **kwargs):
        name: str | None = getattr(self, 'name', None)
        slug: str | None = getattr(self, 'slug', None)

        if name and not slug:
            self.slug = slugify(name)
            if kwargs.get('update_fields'):
                kwargs['update_fields'] = {*kwargs['update_fields'], 'slug'}

        super().save(*args, **kwargs)


class UpdateFieldsMixin:
    """Обновление только изменённых полей"""

    def _update_fields(self, data: dict, force_update_fields: list | None = None) -> list[str]:
        """Обновление значений у полей, возвращает список обновленных полей"""

        updated_fields: list[str] = []  # Список для хранения изменённых полей

        if force_update_fields is None:
            force_update_fields = []  # По умолчанию пустой список

        for field, new_value in data.items():
            if hasattr(self, field):
                current_value = getattr(self, field)
                if current_value != new_value or field in force_update_fields:
                    setattr(self, field, new_value)
                    updated_fields.append(field)  # Добавляем поле в список изменённых

        return updated_fields

    def update_if_changed(self, data: dict, force_update_fields: list | None = None, save: bool = True) -> bool:
        """
        Обновляет поля модели, только если они изменились и сохраняет только изменённые поля через update_fields.
        Также обновляет поля, указанные в force_update_fields, даже если их значения не изменились.

        :param data: Словарь с данными.
        :param force_update_fields: Список полей, которые нужно обновить принудительно, по умолчанию пустой.
        :param save: Сохранить объект сразу или только обновить поля, по умолчанию True.
        :return: True, если были внесены изменения (не обязательны сохранены), иначе False.
        """

        updated_fields: list[str] = self._update_fields(data=data, force_update_fields=force_update_fields)

        if updated_fields:
            # Обновляем поле edited_at у записи, если оно есть
            if hasattr(self, 'edited_at'):
                self.edited_at = timezone.now()
                if 'edited_at' not in updated_fields:
                    updated_fields.append('edited_at')

            if save:
                self.save(update_fields=updated_fields)

            return True

        return False


class OnlyTimeStampedModel(UpdateFieldsMixin, TimeStampedModel):
    """Базовая модель с created_at и updated_at"""

    objects = MapManager()

    class Meta:
        abstract = True

    @classmethod
    def get_editable_fields(cls) -> list[str]:
        return [f.name for f in cls._meta.get_fields() if f.editable and not f.auto_created]


class BaseTimeStampedModel(OnlyTimeStampedModel, ActiveModel):
    """Базовая модель с created_at, updated_at и is_active"""

    class Meta:
        abstract = True


class BaseModel(BaseTimeStampedModel):
    """Общая базовая модель"""

    class Meta:
        abstract = True

    """ Подумать над этим, возможно вариант имеет право на жизнь
    def save(self, *args, **kwargs):
        update_fields = kwargs.get('update_fields')
        is_create = self._state.adding

        if not is_create:
            if update_fields is None:
                # Обычный save() без update_fields - считаем, что объект редактировали
                self.edited_at = timezone.now()
            else:
                update_fields = set(update_fields)

                # Если сохраняются какие-то поля кроме служебных - обновляем edited_at автоматически
                service_fields = {'updated_at', 'edited_at', 'created_at'}
                changed_business_fields = update_fields - service_fields

                if changed_business_fields:
                    self.edited_at = timezone.now()
                    update_fields.add('edited_at')
                    kwargs['update_fields'] = list(update_fields)

        super().save(*args, **kwargs)
    """


class BaseImageModel(BaseTimeStampedModel):
    """Базовая модель для хранения картинок"""

    image = SmartImageField(verbose_name='Изображение')

    alt: str = models.CharField(verbose_name='Alt', max_length=128, blank=True)

    width: int = models.PositiveSmallIntegerField(verbose_name='Ширина')
    height: int = models.PositiveSmallIntegerField(verbose_name='Высота')

    class Meta:
        abstract = True

    def save(self, *args, **kwargs):
        if self.image and (not self.width or not self.height):
            self.width, self.height = Image.open(self.image).size
        super().save(*args, **kwargs)


class JSONMixin(models.Model):
    """Базовая модель для хранения сырых json данных"""

    data: dict = models.JSONField(default=dict)
    hash: str = models.CharField(max_length=64, unique=True)  # unique?

    class Meta:
        abstract = True

    def save(self, *args, **kwargs):
        self.hash = hashing.get_hash(data=self.data, algorithm='sha256')
        super().save(*args, **kwargs)
