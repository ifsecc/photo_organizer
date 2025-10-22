#!/usr/bin/env python3
# photo_organizer.py
import argparse, json, os, shutil, sys, io
from pathlib import Path
from datetime import datetime
from typing import List, Dict, Tuple, Optional

from PIL import Image, ExifTags, ImageFile
import imagehash, piexif

ImageFile.LOAD_TRUNCATED_IMAGES = True

SUPPORTED = {".jpg",".jpeg",".png",".webp",".tif",".tiff",".heic",".heif"}
UNDO_LOG = "photo_undo.json"

def is_image(p: Path) -> bool:
    return p.suffix.lower() in SUPPORTED

def open_image_safely(p: Path) -> Image.Image:
    # HEIC/HEIF support depends na pluginu; když chybí, zkusíme fallback přes Pillow (někdy funguje)
    return Image.open(p)

def exif_datetime(p: Path) -> Optional[datetime]:
    try:
        img = open_image_safely(p)
        exif = img.info.get("exif")
        if exif:
            data = piexif.load(exif)
            dt = data["0th"].get(piexif.ImageIFD.DateTime) or data["Exif"].get(piexif.ExifIFD.DateTimeOriginal)
            if dt:
                s = dt.decode() if isinstance(dt, bytes) else dt
                # formát "YYYY:MM:DD HH:MM:SS"
                return datetime.strptime(s, "%Y:%m:%d %H:%M:%S")
    except Exception:
        pass
    # fallback na mtime
    try:
        return datetime.fromtimestamp(p.stat().st_mtime)
    except Exception:
        return None

def image_dims(p: Path) -> Tuple[int,int]:
    try:
        with open_image_safely(p) as im:
            im.load()
            return im.width, im.height
    except Exception:
        return (0,0)

def perceptual_hash(p: Path) -> imagehash.ImageHash:
    with open_image_safely(p) as im:
        im = im.convert("RGB")
        return imagehash.phash(im)

def hamming(a: imagehash.ImageHash, b: imagehash.ImageHash) -> int:
    return (a - b)

def ensure_dir(d: Path):
    d.mkdir(parents=True, exist_ok=True)

def unique_path(dest: Path) -> Path:
    if not dest.exists():
        return dest
    i = 2
    stem, suf = dest.stem, dest.suffix
    while True:
        cand = dest.with_name(f"{stem} ({i}){suf}")
        if not cand.exists():
            return cand
        i += 1

def scan_images(root: Path) -> List[Path]:
    return [p for p in root.rglob("*") if p.is_file() and is_image(p)]

def group_similar(files: List[Path], threshold: int) -> Tuple[Dict[str, Dict], List[Path]]:
    """Vrátí mapu group_id -> info a seznam všech souborů (pro pořadník).
       group_id = hash hex prvního člena + index; jednoduché a stabilní."""
    hashes: Dict[Path, imagehash.ImageHash] = {}
    order = sorted(files, key=lambda p: p.stat().st_size if p.exists() else 0, reverse=True)

    groups: List[List[Path]] = []
    for p in order:
        try:
            h = perceptual_hash(p)
            hashes[p] = h
        except Exception as e:
            print(f"[WARN] Hash fail {p}: {e}", file=sys.stderr)
            continue
        placed = False
        for g in groups:
            # pokud je podobné k libovolnému členovi skupiny, přiřaď
            if any(hamming(h, hashes[q]) <= threshold for q in g if q in hashes):
                g.append(p)
                placed = True
                break
        if not placed:
            groups.append([p])

    out: Dict[str, Dict] = {}
    linear: List[Path] = []
    for idx, g in enumerate(groups):
        # vyber „originál“: největší rozlišení, pak novější čas
        scored = []
        for p in g:
            w,h = image_dims(p)
            t = exif_datetime(p) or datetime.fromtimestamp(0)
            scored.append((w*h, t, p))
        scored.sort(key=lambda x: (x[0], x[1]))  # roste -> poslední je nejlepší
        original = scored[-1][2]
        dupes = [p for p in g if p != original]
        gid = f"{hashes.get(g[0], imagehash.hex_to_hash('0'*16)).__str__()}-{idx}"
        out[gid] = {
            "original": str(original),
            "duplicates": [str(p) for p in dupes],
            "count": len(g),
        }
        linear.extend(g)
    return out, linear

def plan_moves(root: Path, groups: Dict[str, Dict], base_out: Path) -> Tuple[List[Tuple[Path,Path]], List[Tuple[Path,Path]]]:
    """returns (moves_for_originals, moves_for_duplicates)"""
    originals_plan, dupes_plan = [], []
    photos_dir = base_out / "Photos"
    dups_dir   = base_out / "Duplicates"
    for info in groups.values():
        orig = Path(info["original"])
        dt = exif_datetime(orig) or datetime.now()
        y, m = f"{dt.year:04d}", f"{dt.month:02d}"
        dest_dir = photos_dir / y / m
        ensure_dir(dest_dir)
        dest = unique_path(dest_dir / orig.name)
        if orig.resolve() != dest.resolve():
            originals_plan.append((orig, dest))
        for d in info["duplicates"]:
            dp = Path(d)
            dd = unique_path(dups_dir / dp.name)
            if dp.resolve() != dd.resolve():
                dupes_plan.append((dp, dd))
    return originals_plan, dupes_plan

def do_moves(plan: List[Tuple[Path,Path]], dry: bool) -> List[Tuple[str,str]]:
    ops = []
    for src, dst in plan:
        if dry:
            print(f"[DRY] {src} -> {dst}")
        else:
            ensure_dir(dst.parent)
            dst_final = unique_path(dst)
            shutil.move(str(src), str(dst_final))
            # pro UNDO uložíme opačně (odkud vrátit -> kam vrátit zpět)
            ops.append((str(dst_final), str(src)))
            print(f"[MOVE] {src} -> {dst_final}")
    return ops

def save_undo(ops: List[Tuple[str,str]], meta: Dict):
    data = {"ops": [{"src": s, "dst": d} for s,d in ops], "meta": meta}
    with open(UNDO_LOG, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)

def load_undo() -> Dict:
    with open(UNDO_LOG, "r", encoding="utf-8") as f:
        return json.load(f)

def undo():
    if not Path(UNDO_LOG).exists():
        print("Nenalezen žádný undo log.", file=sys.stderr); return
    data = load_undo()
    for op in reversed(data["ops"]):
        s, d = Path(op["src"]), Path(op["dst"])
        try:
            ensure_dir(d.parent)
            d2 = unique_path(d) if d.exists() else d
            shutil.move(str(s), str(d2))
            print(f"[UNDO] {s} -> {d2}")
        except Exception as e:
            print(f"[WARN] Undo selhal {s} -> {d}: {e}", file=sys.stderr)
    print("[INFO] Undo hotovo.")

def write_preview_html(groups: Dict[str, Dict], out_path: Path):
    # jednoduchý HTML náhled duplicit
    def img_tag(p: str) -> str:
        rel = Path(p)
        return f'<figure><img src="{rel.as_posix()}" loading="lazy"><figcaption>{rel.name}</figcaption></figure>'
    cards = []
    for gid, info in groups.items():
        block = f"""
        <div class="group">
          <h3>Skupina {gid} ({1+len(info['duplicates'])} ks)</h3>
          <div class="row">
            <div><strong>Originál</strong>{img_tag(info['original'])}</div>
            <div><strong>Duplicity</strong>{''.join(img_tag(p) for p in info['duplicates']) or '<em>Žádné</em>'}</div>
          </div>
        </div>
        """
        cards.append(block)
    html = f"""<!doctype html>
<html lang="cs"><meta charset="utf-8">
<title>Duplicates Preview</title>
<style>
body{{font-family:system-ui,Arial,sans-serif;margin:16px}}
.group{{border:1px solid #ddd;border-radius:12px;padding:12px;margin:12px 0;box-shadow:0 2px 8px rgba(0,0,0,.05)}}
.row{{display:flex;gap:24px;flex-wrap:wrap}}
figure{{margin:8px}} img{{max-width:320px;height:auto;border-radius:8px;display:block}}
figcaption{{font-size:12px;opacity:.7;max-width:320px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}}
h3{{margin:6px 0 12px}}
</style>
<h1>Skoro-duplicity (náhled)</h1>
<p>Tento náhled ukazuje skupiny podle perceptuální podobnosti (pHash). Zkontroluj, co chceš ponechat.</p>
{''.join(cards)}
</html>"""
    out_path.write_text(html, encoding="utf-8")

def main():
    ap = argparse.ArgumentParser(description="Organizér fotek s vyhledáním skoro-duplicit (pHash), tříděním do YYYY/MM, náhledem a undo.")
    ap.add_argument("root", help="Kořenová složka s fotkami")
    ap.add_argument("--out", default=None, help="Výstupní základ (default: <root>/_organized)")
    ap.add_argument("--threshold", type=int, default=6, help="Max Hamming distance pro duplicitní skupinu (nižší = přísnější)")
    ap.add_argument("--dry-run", action="store_true", help="Jen simulace")
    ap.add_argument("--undo", action="store_true", help="Vrátit poslední přesuny")
    args = ap.parse_args()

    if args.undo:
        undo(); return

    root = Path(args.root).resolve()
    if not root.exists() or not root.is_dir():
        print("Chyba: složka neexistuje.", file=sys.stderr); sys.exit(2)

    out_base = Path(args.out).resolve() if args.out else (root / "_organized")
    ensure_dir(out_base)

    imgs = scan_images(root)
    print(f"[INFO] Nalezeno obrázků: {len(imgs)}")
    groups, linear = group_similar(imgs, args.threshold)

    # info
    total_groups = sum(1 for g in groups.values() if g["duplicates"])
    total_dups = sum(len(g["duplicates"]) for g in groups.values())
    print(f"[INFO] Skupiny se skoro-duplicity: {total_groups}, duplicitních kusů: {total_dups}")

    # plán přesunů
    originals_plan, dupes_plan = plan_moves(root, groups, out_base)

    # HTML náhled duplicit ještě před přesunem
    preview_path = Path("duplicates_preview.html")
    write_preview_html(groups, preview_path)
    print(f"[INFO] Vygenerováno: {preview_path}")

    # přesuny
    ops = []
    ops += do_moves(originals_plan, args.dry_run)
    ops += do_moves(dupes_plan, args.dry_run)

    # ulož undo
    if not args.dry_run:
        save_undo(ops, {
            "root": str(root),
            "out_base": str(out_base),
            "threshold": args.threshold,
            "images": len(imgs),
            "groups": total_groups,
            "dups": total_dups,
        })
        print(f"[INFO] Uloženo {UNDO_LOG}")
    print("[INFO] Hotovo.")

if __name__ == "__main__":
    main()
