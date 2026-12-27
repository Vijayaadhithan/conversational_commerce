"""Repair only unmodified, simulated stock in the active demo. Defaults to dry run."""

import argparse
import json
import os

from psycopg.types.json import Jsonb

from app.catalog import connect_database
from app.config import Settings
from app.demo_inventory import fixed_size, seeded_inventory
from app.search_maintenance import maintenance_lock


def repair(db, apply=False):
    count = skipped = 0
    with maintenance_lock(db), db.transaction():
        db.execute("SET LOCAL lock_timeout = '5s'")
        rows = db.execute("""SELECT p.import_id,p.product_id,p.title,p.domain,p.family,p.attributes,
          d.quantity,d.variants FROM commerce.active_products p JOIN commerce.demo_inventory d
          USING(import_id, product_id) WHERE p.family IN ('apparel','footwear')""")
        for import_id, pid, title, domain, family, attributes, quantity, variants in rows:
            record = {
                "product_id": pid,
                "title": title,
                "category": {"domain": domain, "family": family},
                "attributes": attributes,
            }
            if not fixed_size(record):
                continue
            updated = seeded_inventory(record)
            if updated == (quantity, variants):
                continue
            if seeded_inventory(record, legacy=True) != (quantity, variants):
                skipped += 1
                continue
            count += 1
            if apply:
                written = db.execute(
                    """UPDATE commerce.demo_inventory SET variants=%s
                    WHERE import_id=%s AND product_id=%s AND quantity=%s AND variants=%s""",
                    (Jsonb(updated[1]), import_id, pid, quantity, Jsonb(variants)),
                ).rowcount
                if written != 1 or updated[0] != quantity:
                    raise RuntimeError("Inventory changed during correction")
    return {"applied": apply, "changed": count, "custom_rows_skipped": skipped}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    if not Settings().commerce_only and args.apply:
        parser.error("Run against a commerce-only demo")
    with connect_database(
        os.getenv("CATALOG_DATABASE_URL", "postgresql:///conversational_commerce"), autocommit=True
    ) as db:
        print(json.dumps(repair(db, args.apply)))
