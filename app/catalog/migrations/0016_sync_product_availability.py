from django.db import migrations


# Почему синхронизация реализована в PostgreSQL, а не сигналами Django:
# поставщики записывают остатки через bulk_create(..., update_conflicts=True),
# bulk_update и QuerySet.update. Эти операции обходят save() и Django signals.
# Триггер видит любой способ записи, включая admin, ETL и raw SQL, и сохраняет
# один инвариант независимо от вызывающего кода.
#
# Инвариант Product:
#   min_price = минимальная цена активного ProductStock с qty > 0 на активном складе
#   in_stock  = min_price IS NOT NULL
#
# Небольшая работа переносится на изменение остатка, чтобы пользовательский
# запрос не агрегировал всю таблицу остатков. При росте до 500 тыс. товаров
# стоимость чтения зависит от page_size, а не от размера всего каталога.
CREATE_SQL = """
-- Пересчитывает ровно один Product. IS DISTINCT FROM не создаёт новую версию
-- строки, если публичная цена и доступность фактически не изменились.
CREATE FUNCTION catalog_refresh_product_availability(target_product_id bigint)
RETURNS void
LANGUAGE sql
AS $$
    UPDATE catalog_product AS product
    SET
        min_price = availability.min_price,
        in_stock = availability.min_price IS NOT NULL
    FROM (
        SELECT min(stock.price) FILTER (
            WHERE stock.is_active AND stock.qty > 0 AND warehouse.is_active
        ) AS min_price
        FROM catalog_productstock AS stock
        INNER JOIN seller_warehouse AS warehouse ON warehouse.id = stock.warehouse_id
        WHERE stock.product_id = target_product_id
    ) AS availability
    WHERE product.id = target_product_id
      AND (
          product.min_price IS DISTINCT FROM availability.min_price
          OR product.in_stock IS DISTINCT FROM (availability.min_price IS NOT NULL)
      );
$$;

CREATE FUNCTION catalog_productstock_refresh_product_availability()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    -- DELETE может повлиять только на прежний product_id.
    IF TG_OP = 'DELETE' THEN
        PERFORM catalog_refresh_product_availability(OLD.product_id);
    ELSE
        -- INSERT и обычный UPDATE пересчитывают текущее назначение остатка.
        PERFORM catalog_refresh_product_availability(NEW.product_id);
        -- При переносе остатка обновляется и старый товар, иначе у него
        -- останется устаревшая цена/доступность.
        IF TG_OP = 'UPDATE' AND OLD.product_id IS DISTINCT FROM NEW.product_id THEN
            PERFORM catalog_refresh_product_availability(OLD.product_id);
        END IF;
    END IF;
    RETURN NULL;
END;
$$;

CREATE TRIGGER catalog_productstock_availability_trigger
-- reserved_qty намеренно отсутствует: публичная доступность исторически
-- определяется qty > 0. При смене правила на qty > reserved_qty поле нужно
-- добавить и в список UPDATE OF, и в функцию расчёта выше.
AFTER INSERT OR DELETE OR UPDATE OF product_id, warehouse_id, qty, price, is_active
ON catalog_productstock
FOR EACH ROW
EXECUTE FUNCTION catalog_productstock_refresh_product_availability();

CREATE FUNCTION catalog_warehouse_refresh_product_availability()
RETURNS trigger
LANGUAGE plpgsql
AS $$
DECLARE
    affected_product_id bigint;
BEGIN
    -- Активность склада влияет на все связанные товары. Операция редкая,
    -- поэтому простой цикл над затронутыми product_id надёжнее ещё одной
    -- materialized summary-таблицы.
    FOR affected_product_id IN
        SELECT DISTINCT product_id
        FROM catalog_productstock
        WHERE warehouse_id = NEW.id
    LOOP
        PERFORM catalog_refresh_product_availability(affected_product_id);
    END LOOP;
    RETURN NULL;
END;
$$;

CREATE TRIGGER catalog_warehouse_availability_trigger
AFTER UPDATE OF is_active
ON seller_warehouse
FOR EACH ROW
WHEN (OLD.is_active IS DISTINCT FROM NEW.is_active)
EXECUTE FUNCTION catalog_warehouse_refresh_product_availability();

-- Первоначальный backfill. Новые поля уже имеют NULL/False у недоступных
-- товаров; UPDATE заполняет только товары с доступным остатком. После него
-- Product сразу готов к индексной сортировке по цене.
UPDATE catalog_product AS product
SET min_price = availability.min_price, in_stock = TRUE
FROM (
    SELECT stock.product_id, min(stock.price) AS min_price
    FROM catalog_productstock AS stock
    INNER JOIN seller_warehouse AS warehouse ON warehouse.id = stock.warehouse_id
    WHERE stock.is_active AND stock.qty > 0 AND warehouse.is_active
    GROUP BY stock.product_id
) AS availability
WHERE product.id = availability.product_id;
"""


DROP_SQL = """
-- Reverse сначала снимает триггеры, затем удаляет вызываемые ими функции.
-- Поля и индекс удалит reverse миграции 0015.
DROP TRIGGER IF EXISTS catalog_warehouse_availability_trigger ON seller_warehouse;
DROP FUNCTION IF EXISTS catalog_warehouse_refresh_product_availability();
DROP TRIGGER IF EXISTS catalog_productstock_availability_trigger ON catalog_productstock;
DROP FUNCTION IF EXISTS catalog_productstock_refresh_product_availability();
DROP FUNCTION IF EXISTS catalog_refresh_product_availability(bigint);
"""


class Migration(migrations.Migration):
    dependencies = [('catalog', '0015_product_in_stock_product_min_price_and_more')]

    operations = [migrations.RunSQL(CREATE_SQL, reverse_sql=DROP_SQL)]
