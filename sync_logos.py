"""Copy resort logos from a Ski Area Atlas checkout into docs/logos/ and rewrite docs/logos.js.

    python sync_logos.py /path/to/Ski-Area-Atlas

Matches each tracked resort to its Atlas record through the Atlas's own ad-tracker slug (data/all.json),
then copies that resort's logo (logos/manifest.json) as docs/logos/<slug>.<ext>. Resorts with no Atlas
logo (and the passes) just show no logo on the site.
"""
import json
import os
import shutil
import sys

HERE = os.path.dirname(os.path.abspath(__file__))


def main(atlas):
    rows = json.load(open(os.path.join(atlas, "data", "all.json"), encoding="utf-8"))
    man = json.load(open(os.path.join(atlas, "logos", "manifest.json"), encoding="utf-8"))
    slug2id = {}
    for r in rows:
        s = (r.get("ads") or {}).get("slug")
        if s and s not in slug2id:
            slug2id[s] = r["id"]
    out_dir = os.path.join(HERE, "docs", "logos")
    os.makedirs(out_dir, exist_ok=True)
    out = {}
    for slug, rid in sorted(slug2id.items()):
        f = (man.get(rid) or {}).get("f")
        if not f:
            continue
        ext = f.rsplit(".", 1)[1]
        shutil.copy(os.path.join(atlas, "logos", f), os.path.join(out_dir, f"{slug}.{ext}"))
        out[slug] = f"logos/{slug}.{ext}"
    with open(os.path.join(HERE, "docs", "logos.js"), "w", encoding="utf-8") as fh:
        fh.write("// Resort logos (slug -> file), copied from the Ski Area Atlas logo set. Re-run sync_logos.py to refresh.\n")
        fh.write("window.LOGOS=" + json.dumps(out, separators=(",", ":")) + ";\n")
    print(f"{len(out)} logos")


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else os.path.join(HERE, "..", "Ski-Area-Atlas"))
