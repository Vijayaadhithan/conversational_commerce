-- Simulated retail inventory belongs to a published catalog snapshot. The historical
-- document and its availability field retain their original source semantics.
CREATE TABLE commerce.demo_inventory (
    import_id text NOT NULL,
    product_id text NOT NULL,
    quantity integer NOT NULL CHECK (quantity >= 0),
    variants jsonb NOT NULL CHECK (jsonb_typeof(variants) = 'array' AND jsonb_array_length(variants) > 0),
    PRIMARY KEY (import_id, product_id),
    FOREIGN KEY (import_id, product_id)
        REFERENCES commerce.catalog_products(import_id, product_id) ON DELETE CASCADE
);
