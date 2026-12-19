-- Full retail PDP profiles scoped to a published catalog snapshot.
-- Preserves the historical document contract in commerce.catalog_products while
-- attaching structured descriptions, highlights, care/usage, specifications,
-- merchandising metadata, fulfillment policies, and field provenance.
CREATE TABLE commerce.catalog_pdp_profiles (
    import_id text NOT NULL,
    product_id text NOT NULL,
    profile jsonb NOT NULL CHECK (jsonb_typeof(profile) = 'object'),
    PRIMARY KEY (import_id, product_id),
    FOREIGN KEY (import_id, product_id)
        REFERENCES commerce.catalog_products(import_id, product_id) ON DELETE CASCADE
);
