# Merchant feed and cart API

Use this opt-in server-to-server connector for a single merchant per deployment.
A merchant integration can search its own feed, pass the last criteria into a
follow-up and submit exact cart lines to its own checkout service. The private
demo, its simulated orders, and its historical search index stay separate.
The connector uses keyword matching and variant filters. It does not send the
merchant feed to the demo models. Prices are USD.

## Publish a snapshot

Supply UTF-8 JSON Lines, one sellable variant per line. Each SKU must be unique.
For example, a two-size product could have these records.

~~~json
{"product_id":"p123","sku":"navy-S","title":"Oxford shirt","category":"Shirts","price":"24.00","currency":"USD","quantity":5,"color":"navy","size":"S","material":"cotton"}
{"product_id":"p123","sku":"navy-M","title":"Oxford shirt","category":"Shirts","price":"24.00","currency":"USD","quantity":1,"color":"navy","size":"M","material":"cotton"}
~~~

The first seven fields above are required. Optional fields are size, color,
material, brand and fragrance_free (boolean). Product IDs and SKUs accept
letters, digits, dots, dashes, underscores and colons, beginning with a letter or
digit. Preserve leading zeroes by using strings. Each price must have two
decimal places. Each quantity is a nonnegative integer. Files can contain up to
250,000 rows of 8 KiB each.

Run the importer as the service account in the same filesystem as the API.

~~~sh
python -m scripts.import_merchant_catalog data/incoming.jsonl --merchant shop --output data/shop.sqlite3
~~~

This builds a new SQLite FTS5 file, validates the entire snapshot and atomically
replaces the old catalog. Invalid, duplicate and empty feeds leave the previous
file in place. Republish whenever stock, options or pricing change. A feed is
a snapshot, so the merchant must validate stock again when receiving the cart.

## Enable the API

Keep the following in the deployment's private environment. The URL is the
merchant's backend, never supplied by a shopper. Provide the credential as a
separate readable secret file. The checkout URL returned by the merchant must
use the same HTTPS origin as this endpoint.

~~~dotenv
API_AUTH_REQUIRED=1
MERCHANT_ID=shop
MERCHANT_CATALOG_PATH=data/shop.sqlite3
MERCHANT_CART_URL=https://shop.example/api/carts
MERCHANT_CART_TOKEN_FILE=data/credentials/merchant-outbound.token
~~~

Recreate the API with the private settings. Issue a dedicated inbound token.

~~~sh
python scripts/manage_api_users.py issue --name shop-bridge --scopes merchant --token-file data/credentials/shop-bridge.token
~~~

The merchant's server authenticates requests using that Bearer token. Keep both
credentials out of browsers and source control. Shopping, portal and wildcard
tokens cannot call these routes. Without MERCHANT_ID the routes are absent.

## Search and follow up

Send a JSON body to POST /merchant/search.

~~~json
{"criteria":{"query":"show me navy shirts under $30","size":"M"},"limit":3}
~~~

The response includes revision, normalized criteria and products. The variant
must match all filters and have stock. At most one SKU is returned per product.
Filter fields are size, color, material, brand, fragrance_free and max_price
(inclusive). Pass exact variant values as fields. A query can contain simple
color, US/UK/EU shoe size and dollar limits. More complex requirements should
be expressed by the caller as structured filters. To request a cheaper
alternative, reuse the criteria and set cheaper_than_sku at the top level.
The original product is excluded and the upper bound is strict. The default
limit is three and the maximum is twenty.

## Hand off a reviewed cart

After the shopper chooses the exact options, send POST /merchant/cart with a
unique Idempotency-Key (8–128 characters, e.g. a UUID) and a cart like this.
Replace the example revision with the one returned by search.

~~~json
{"revision":"0000000000000000000000000000000000000000000000000000000000000000","currency":"USD","lines":[{"sku":"navy-M","quantity":1,"unit_price":"24.00"}]}
~~~

Use one line per SKU, 1–50 units per line and 1–50 lines per cart. The API
checks the revision, prices and quantities against the current snapshot.
It sends the same JSON to the configured merchant URL with a server-side Bearer
token and an idempotency key scoped to the client and merchant. No shopper
identity, chat or payment data is sent.

The receiving service must deduplicate by that key, reject changed payloads,
revalidate price and stock, and return HTTP 200 or 201 with cart_id, checkout_url
and accepted. The accepted object must equal the submitted cart in the same
line order. Return 409 or 422 for a stale cart. A new cart requires a fresh key.
On a timeout or unconfirmed result, retry the identical request and key.
Completed requests replay locally. A timeout after remote processing depends
on the merchant implementing idempotency. Keep checkout URLs short-lived and
scoped to the intended shopper. No order is placed and no payment is taken.
