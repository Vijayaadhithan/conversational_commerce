"""Offline apparel tag proposals. Requires Pillow, onnxruntime, numpy and tokenizers.

Use quantized ONNX weights and tokenizer from Xenova/clip-vit-base-patch32
revision 6b7c523703ae26e39be4b03774966f8571c7f523. The output is a review queue,
never verified listing metadata. Input is the read-only active catalogue.
"""

import argparse
import hashlib
import io
import json
import os
import re
import resource
import time
from pathlib import Path

HASHES = {
    "tokenizer.json": "f7f3b7af117d467b58374797691a6438d3e6b9e9cef800dfd5dced7f697a90cd",
    "vision_model_quantized.onnx": "583fd1110a514667812fee7d684952aaf82a99b959760c8d7dca7e0ab9839299",
    "text_model_quantized.onnx": "73baab855d406190da9faa498cfedf65f15cf309f4cc7385b7b032e6d08e5c3a",
}
GROUPS = {
    "garment": ["socks", "shoes", "dress", "shirt", "pants", "jacket", "skirt", "other item"],
    "pattern": ["floral print", "stripes", "polka dots", "checks", "plain fabric", "other print"],
    "trim": ["frills or ruffles", "plain edges"],
    "sleeve": ["short sleeves", "long sleeves", "no sleeves"],
    "neckline": ["V neck", "round collar", "pointed collar"],
    "colour": ["black", "white", "blue", "pink", "red", "yellow", "green", "multiple colours"],
}


def fetch_photo(client, url):
    if not re.fullmatch(
        r"https://(?:m\.media-amazon\.com|images-na\.ssl-images-amazon\.com)/images/I/[-+_a-zA-Z0-9.%]+",
        url,
    ):
        raise ValueError("Unapproved photo origin")
    data = bytearray()
    with client.stream("GET", url, follow_redirects=False) as response:
        response.raise_for_status()
        if not response.headers.get("content-type", "").startswith("image/"):
            raise ValueError("Not a photo")
        for chunk in response.iter_bytes(65536):
            if len(data) + len(chunk) > 5_000_000:
                raise ValueError("Photo too large")
            data.extend(chunk)
    return data


def classifier(directory):
    import numpy as np
    import onnxruntime as ort
    from PIL import Image, ImageOps
    from tokenizers import Tokenizer

    for name, digest in HASHES.items():
        with (directory / name).open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
                raise ValueError("Unexpected model file: " + name)
    opts = ort.SessionOptions()
    opts.intra_op_num_threads = 1

    def session(kind):
        return ort.InferenceSession(
            str(directory / (kind + "_model_quantized.onnx")),
            opts,
            providers=["CPUExecutionProvider"],
        )

    def unit(a):
        return a / np.maximum(np.linalg.norm(a, axis=1, keepdims=True), 1e-9)

    tok = Tokenizer.from_file(str(directory / "tokenizer.json"))
    tok.enable_padding(pad_id=49407, pad_token="<|endoftext|>")
    tokens = tok.encode_batch(
        ["a product photo of clothing with " + v for values in GROUPS.values() for v in values]
    )
    embeddings = unit(
        session("text").run(None, {"input_ids": np.array([t.ids for t in tokens], dtype=np.int64)})[
            0
        ]
    )
    vision = session("vision")

    def score(data):
        with Image.open(io.BytesIO(data)) as img:
            if img.width * img.height > 16_000_000:
                raise ValueError("Too many pixels")
            pixels = (
                np.asarray(
                    ImageOps.fit(img.convert("RGB"), (224, 224), method=Image.Resampling.BICUBIC)
                )
                / 255.0
            )
        pixels = (pixels - [0.48145466, 0.4578275, 0.40821073]) / [
            0.26862954,
            0.26130258,
            0.27577711,
        ]
        vec = unit(
            vision.run(None, {"pixel_values": pixels.transpose(2, 0, 1)[None].astype("float32")})[0]
        )
        sims = (vec @ embeddings.T)[0]
        index = 0
        result = {}
        for group, labels in GROUPS.items():
            block = sims[index : index + len(labels)]
            a, b = block.argsort()[-2:]
            result[group] = {
                "proposal": labels[b],
                "cosine_gap": round(float(block[b] - block[a]), 5),
            }
            index += len(labels)
        if result["garment"]["proposal"] not in {"shirt", "dress", "jacket"}:
            result.pop("neckline")
            result.pop("sleeve")
        return result

    return score


def main():
    import httpx
    import psycopg
    from PIL import Image

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--models", type=Path, required=True)
    parser.add_argument("--limit", type=int, default=16)
    parser.add_argument("--title", default="socks")
    args = parser.parse_args()
    if not 1 <= args.limit <= 6000 or not 1 <= len(args.title) <= 100:
        parser.error("Invalid sample")
    start = time.perf_counter()
    score = classifier(args.models)
    with psycopg.connect(os.environ["CATALOG_DATABASE_URL"]) as db:
        db.read_only = True
        rows = db.execute(
            """SELECT p.import_id,p.product_id,p.title,p.document#>>'{image_urls,0}'
        FROM commerce.catalog_products p JOIN commerce.catalog_active a USING(import_id)
        WHERE p.family='apparel' AND p.title ~* %s ORDER BY p.product_id LIMIT %s""",
            (args.title, args.limit),
        ).fetchall()
    count = 0
    with httpx.Client(timeout=5.0, trust_env=False) as client:
        for snapshot, key, title, url in rows:
            try:
                data = fetch_photo(client, url or "")
                tags = score(data)
            except (ValueError, httpx.HTTPError, OSError, Image.DecompressionBombError) as exc:
                print(json.dumps({"id": key, "error": type(exc).__name__}))
                continue
            count += 1
            print(
                json.dumps(
                    {
                        "import_id": str(snapshot),
                        "id": key,
                        "title": title,
                        "url": url,
                        "photo_sha256": hashlib.sha256(data).hexdigest(),
                        "reviewed": False,
                        "tags": tags,
                    }
                )
            )
    print(
        json.dumps(
            {
                "photos": len(rows),
                "scored": count,
                "seconds": round(time.perf_counter() - start, 2),
                "rss_kib_linux": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
            }
        )
    )


if __name__ == "__main__":
    main()
