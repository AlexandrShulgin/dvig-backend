from importlib import import_module

from django.db import migrations


FORWARD_SQL = """
DROP TRIGGER catalog_productstock_availability_trigger ON catalog_productstock;
DROP FUNCTION catalog_productstock_refresh_product_availability();

CREATE FUNCTION catalog_refresh_products_availability(target_ids bigint[])
RETURNS void LANGUAGE plpgsql AS $$
BEGIN
    IF target_ids IS NULL OR cardinality(target_ids) = 0 THEN
        RETURN;
    END IF;
    -- Отдельная команда после блокировки получает свежий snapshot при READ COMMITTED:
    -- конкурентный импорт другого склада не перезаписывает агрегат устаревшей ценой.
    -- Стабильный порядок блокировок товаров одинаков для всех пакетных пересчётов.
    PERFORM id FROM catalog_product
    WHERE id = ANY(target_ids) ORDER BY id FOR UPDATE;

    UPDATE catalog_product AS product
    SET min_price = availability.min_price,
        in_stock = availability.min_price IS NOT NULL
    FROM (
        SELECT targets.id, min(stock.price) FILTER (
            WHERE stock.is_active AND stock.qty > stock.reserved_qty AND warehouse.is_active
        ) AS min_price
        FROM (SELECT DISTINCT unnest(target_ids) AS id) AS targets
        LEFT JOIN catalog_productstock AS stock ON stock.product_id = targets.id
        LEFT JOIN seller_warehouse AS warehouse ON warehouse.id = stock.warehouse_id
        GROUP BY targets.id
    ) AS availability
    WHERE product.id = availability.id AND (
        product.min_price IS DISTINCT FROM availability.min_price
        OR product.in_stock IS DISTINCT FROM (availability.min_price IS NOT NULL)
    );
END;
$$;

-- Сохраняем функцию для одиночного пересчёта и внешних SQL-вызовов.
CREATE OR REPLACE FUNCTION catalog_refresh_product_availability(target_product_id bigint)
RETURNS void LANGUAGE sql AS $$
    SELECT catalog_refresh_products_availability(ARRAY[target_product_id]);
$$;

CREATE FUNCTION catalog_productstock_batch_refresh_availability()
RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE target_ids bigint[];
BEGIN
    IF TG_OP = 'INSERT' THEN
        SELECT array_agg(DISTINCT product_id) INTO target_ids FROM new_stocks;
    ELSIF TG_OP = 'DELETE' THEN
        SELECT array_agg(DISTINCT product_id) INTO target_ids FROM old_stocks;
    ELSE
        -- UPDATE updated_at/закупочной цены не меняет публичную доступность.
        -- При переносе строки пересчитываем оба товара.
        SELECT array_agg(DISTINCT affected.product_id) INTO target_ids
        FROM old_stocks AS before_row JOIN new_stocks AS after_row USING (id)
        CROSS JOIN LATERAL (VALUES (before_row.product_id), (after_row.product_id)) AS affected(product_id)
        WHERE ROW(before_row.product_id, before_row.warehouse_id, before_row.qty,
                  before_row.reserved_qty, before_row.price, before_row.is_active)
              IS DISTINCT FROM
              ROW(after_row.product_id, after_row.warehouse_id, after_row.qty,
                  after_row.reserved_qty, after_row.price, after_row.is_active);
    END IF;
    PERFORM catalog_refresh_products_availability(target_ids);
    RETURN NULL;
END;
$$;

-- Transition tables содержат только строки текущей SQL-команды.
-- Один товар пересчитывается один раз, даже если команда меняет несколько его складов.
CREATE TRIGGER catalog_productstock_insert_availability_trigger
AFTER INSERT ON catalog_productstock
REFERENCING NEW TABLE AS new_stocks
FOR EACH STATEMENT EXECUTE FUNCTION catalog_productstock_batch_refresh_availability();

CREATE TRIGGER catalog_productstock_update_availability_trigger
AFTER UPDATE ON catalog_productstock
REFERENCING OLD TABLE AS old_stocks NEW TABLE AS new_stocks
FOR EACH STATEMENT EXECUTE FUNCTION catalog_productstock_batch_refresh_availability();

CREATE TRIGGER catalog_productstock_delete_availability_trigger
AFTER DELETE ON catalog_productstock
REFERENCING OLD TABLE AS old_stocks
FOR EACH STATEMENT EXECUTE FUNCTION catalog_productstock_batch_refresh_availability();

CREATE OR REPLACE FUNCTION catalog_warehouse_refresh_product_availability()
RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE target_ids bigint[];
BEGIN
    SELECT array_agg(DISTINCT product_id) INTO target_ids
    FROM catalog_productstock WHERE warehouse_id = NEW.id;
    PERFORM catalog_refresh_products_availability(target_ids);
    RETURN NULL;
END;
$$;

-- Уже существующие товары должны сразу учитывать ранее созданные резервы.
SELECT catalog_refresh_products_availability(array_agg(id)) FROM catalog_product;
"""

REVERSE_SQL = """
DROP TRIGGER catalog_productstock_insert_availability_trigger ON catalog_productstock;
DROP TRIGGER catalog_productstock_update_availability_trigger ON catalog_productstock;
DROP TRIGGER catalog_productstock_delete_availability_trigger ON catalog_productstock;
DROP FUNCTION catalog_productstock_batch_refresh_availability();
DROP TRIGGER catalog_warehouse_availability_trigger ON seller_warehouse;
DROP FUNCTION catalog_warehouse_refresh_product_availability();
DROP FUNCTION catalog_refresh_product_availability(bigint);
DROP FUNCTION catalog_refresh_products_availability(bigint[]);
UPDATE catalog_product SET min_price = NULL, in_stock = FALSE;
""" + import_module('catalog.migrations.0016_sync_product_availability').CREATE_SQL


class Migration(migrations.Migration):
    dependencies = [('catalog', '0021_catalogparttypeprediction_attempt_count_and_more')]

    operations = [migrations.RunSQL(FORWARD_SQL, reverse_sql=REVERSE_SQL)]
