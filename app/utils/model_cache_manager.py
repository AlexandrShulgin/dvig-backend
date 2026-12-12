from typing import Any

from django.db import models
from django.db.models import Q


class ModelCacheManager:
    """
    Универсальный менеджер для кэширования и пакетного создания объектов Django ORM

    Пример использования:
        body_mgr = ModelCacheManager(Body, key_fields=['code'])
        engine_mgr = ModelCacheManager(Engine, key_fields=['code'])
        body_type_mgr = ModelCacheManager(BodyType, key_fields=['name', 'doors', 'is_commercial'])

        # В цикле обработки
        body = body_mgr.get_or_prepare('ABC123')   # если нет в кэше, запомнит для создания
        if body is None:
            # можно ничего не делать, объект создастся позже пачкой
            pass

        # После обработки всех данных
        body_mgr.bulk_create()
        engine_mgr.bulk_create()
        body_type_mgr.bulk_create()
    """

    def __init__(self, model: models.Model, key_fields: list[str], defaults: dict[str, Any] | None = None):
        """
        :param model: класс модели Django
        :param key_fields: список полей, образующих уникальный ключ (например, ['code'] или ['name', 'doors'])
        :param defaults: словарь с полями и значениями по умолчанию, которые будут добавлены при создании объекта
        """

        self.model = model
        self.key_fields = key_fields
        self.defaults = defaults or {}
        self.cache: dict[tuple, models.Model] = {}  # ключ -> объект
        self.to_create: set[tuple] = set()  # множество ключей, которые нужно создать

    def _key_from_values(self, values: tuple) -> tuple:
        """Создаёт кортеж-ключ из переданных значений (просто возвращает как есть)"""

        return values

    def _values_to_dict(self, values: tuple) -> dict:
        """Превращает кортеж значений в словарь для создания объекта модели"""

        return dict(zip(self.key_fields, values, strict=True))

    def load_existing(self, keys: set[tuple]):
        """
        Загружает из БД существующие объекты по заданным ключам и заполняет кэш.
        Поддерживает как одиночные, так и составные ключи.
        """

        if not keys:
            return

        # Для одного поля – простой фильтр по значениям
        if len(self.key_fields) == 1:
            field = self.key_fields[0]
            values_list = [key[0] for key in keys]
            qs = self.model.objects.filter(**{f'{field}__in': values_list})
            for obj in qs:
                self.cache[(getattr(obj, field),)] = obj
            return

        # Для составного ключа строим OR из Q-объектов
        query = Q()
        for key in keys:
            kwargs = dict(zip(self.key_fields, key, strict=True))
            query |= Q(**kwargs)
        qs = self.model.objects.filter(query)
        for obj in qs:
            key = tuple(getattr(obj, f) for f in self.key_fields)
            self.cache[key] = obj

    def get_or_prepare(self, *values) -> models.Model | None:
        """
        Возвращает объект из кэша, если он там есть.
        Если нет – запоминает ключ для последующего создания и возвращает None.
        """

        if len(values) != len(self.key_fields):
            raise ValueError(f'Ожидается {len(self.key_fields)} значений, получено {len(values)}')
        key = self._key_from_values(values)
        obj = self.cache.get(key)
        if obj is not None:
            return obj
        self.to_create.add(key)
        return None

    def bulk_create(self, batch_size: int = 1_000):
        """Создаёт все накопленные объекты одним или несколькими bulk_create. После создания обновляет кэш."""

        if not self.to_create:
            return

        # Формируем список объектов для создания
        objs_to_create = []
        for key in self.to_create:
            kwargs = self._values_to_dict(key)
            kwargs.update(self.defaults)
            objs_to_create.append(self.model(**kwargs))

        # Выполняем пакетную вставку
        self.model.objects.bulk_create(objs_to_create, batch_size=batch_size, ignore_conflicts=True)

        # ignore_conflicts не сообщает, какие объекты сохранены, и не заполняет auto-PK
        # В кеш должны попасть реальные строки, в том числе созданные другим процессом
        self.load_existing(self.to_create)

        # Очищаем множество ожидающих создания
        self.to_create.clear()
