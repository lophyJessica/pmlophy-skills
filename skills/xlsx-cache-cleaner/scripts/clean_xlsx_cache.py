#!/usr/bin/env python3
"""Diagnose, clean, deduplicate, and verify bloated .xlsx files.

Primary target: WPS/Excel mixed workbooks where deleted sheets leave behind
orphaned DISPIMG cell images in xl/cellimages.xml and duplicated images in
the veryHidden WpsReserved_CellImgList drawing, plus general unreferenced or
duplicate xl/media/* parts.
"""

import argparse
import hashlib
import os
import posixpath
import re
import sys
import tempfile
import zipfile
from collections import defaultdict
from pathlib import Path
from lxml import etree


WPS_RESERVED_SHEET = "WpsReserved_CellImgList"
ID_PATTERN = re.compile(r"ID_[A-Za-z0-9]+")


def localname(tag) -> str:
    return etree.QName(tag).localname if isinstance(tag, str) else ""


def norm_target(rels_path: str, target: str) -> str:
    """Resolve an OOXML Relationship Target relative to its .rels file."""
    target = target.replace("\\", "/")
    if target.startswith("/"):
        return posixpath.normpath(target.lstrip("/"))
    # _rels/.rels -> base '', xl/_rels/workbook.xml.rels -> base 'xl'
    base = rels_path.split("/_rels/")[0] if "/_rels/" in rels_path else ""
    joined = posixpath.join(base, target) if base else target
    return posixpath.normpath(joined).lstrip("/")


def make_relative_target(rels_path: str, zip_path: str, original_target: str) -> str:
    """Format a zip_path back using the same leading style as original_target."""
    if original_target.startswith("/"):
        return "/" + zip_path.lstrip("/")
    base = rels_path.split("/_rels/")[0] if "/_rels/" in rels_path else ""
    if not base:
        return zip_path
    return posixpath.relpath(zip_path, base).replace("\\", "/")


def dump_xml(root) -> bytes:
    return (
        b'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\r\n'
        + etree.tostring(root, encoding="UTF-8", xml_declaration=False)
    )


def find_name_and_embed(elem):
    name = None
    embed = None
    for el in elem.iter():
        ln = localname(el.tag)
        if ln == "cNvPr" and "name" in el.attrib:
            name = el.attrib["name"]
        if ln == "blip":
            for k, v in el.attrib.items():
                if localname(k) == "embed":
                    embed = v
    return name, embed


def get_rels_for_part(part_path: str) -> str:
    if "/" in part_path:
        d, f = part_path.rsplit("/", 1)
        return f"{d}/_rels/{f}.rels"
    return f"_rels/{part_path}.rels"


def parse_workbook_sheets(zf: zipfile.ZipFile):
    """Return list of dicts: name, state, path, rels_path."""
    wb_root = etree.fromstring(zf.read("xl/workbook.xml"))
    wb_rels_root = etree.fromstring(zf.read("xl/_rels/workbook.xml.rels"))
    rid_to_target = {}
    for rel in wb_rels_root:
        if rel.attrib.get("TargetMode", "").lower() == "external":
            continue
        rid_to_target[rel.attrib["Id"]] = norm_target(
            "xl/_rels/workbook.xml.rels", rel.attrib["Target"]
        )

    sheets = []
    for s in wb_root.iter():
        if localname(s.tag) != "sheet":
            continue
        rid = None
        for k, v in s.attrib.items():
            if localname(k) == "id":
                rid = v
                break
        path = rid_to_target.get(rid, "")
        sheets.append(
            {
                "name": s.attrib.get("name", ""),
                "sheetId": s.attrib.get("sheetId", ""),
                "state": s.attrib.get("state", "visible"),
                "rId": rid or "",
                "path": path,
                "rels_path": get_rels_for_part(path) if path else "",
            }
        )
    return sheets


def find_wps_reserved_drawings(zf: zipfile.ZipFile, sheets: list) -> set:
    """Locate drawing XML paths attached to WpsReserved_CellImgList."""
    names = set(zf.namelist())
    drawings = set()
    for s in sheets:
        if s["name"] != WPS_RESERVED_SHEET:
            continue
        if s["rels_path"] in names:
            rels_root = etree.fromstring(zf.read(s["rels_path"]))
            for rel in rels_root:
                if rel.attrib.get("TargetMode", "").lower() == "external":
                    continue
                if rel.attrib.get("Type", "").endswith("/drawing"):
                    tp = norm_target(s["rels_path"], rel.attrib["Target"])
                    if tp in names:
                        drawings.add(tp)
    return drawings


def collect_used_dispimg_ids(zf: zipfile.ZipFile, sheets: list) -> set:
    """Collect ID_* tokens referenced by active sheets, sharedStrings, comments, tables."""
    names = set(zf.namelist())
    reserved_paths = {s["path"] for s in sheets if s["name"] == WPS_RESERVED_SHEET}
    scan_targets = set()
    for s in sheets:
        if s["path"] and s["path"] not in reserved_paths and s["path"] in names:
            scan_targets.add(s["path"])
    for n in names:
        if n == "xl/sharedStrings.xml":
            scan_targets.add(n)
        elif re.match(r"xl/comments\d*\.xml$", n):
            scan_targets.add(n)
        elif re.match(r"xl/tables/table\d*\.xml$", n):
            scan_targets.add(n)

    used_ids = set()
    for target in scan_targets:
        text = zf.read(target).decode("utf-8", "ignore")
        used_ids.update(ID_PATTERN.findall(text))
    return used_ids


def analyze_zip(zf: zipfile.ZipFile, file_size_bytes: int):
    names = set(zf.namelist())
    by_prefix = defaultdict(lambda: [0, 0, 0])
    for info in zf.infolist():
        parts = info.filename.split("/")
        key = "/".join(parts[:2]) if len(parts) > 1 else parts[0]
        by_prefix[key][0] += 1
        by_prefix[key][1] += info.compress_size
        by_prefix[key][2] += info.file_size

    sheets = parse_workbook_sheets(zf)
    wps_drawings = find_wps_reserved_drawings(zf, sheets)
    has_cellimages = "xl/cellimages.xml" in names

    # Check all internal media references across every .rels file
    media_files = sorted(n for n in names if n.startswith("xl/media/"))
    media_sizes = {m: zf.getinfo(m).file_size for m in media_files}
    media_hashes = {}
    hash_groups = defaultdict(list)
    for m in media_files:
        h = hashlib.sha256(zf.read(m)).hexdigest()
        media_hashes[m] = h
        ext = posixpath.splitext(m)[1].lower()
        hash_groups[(h, ext)].append(m)

    referenced_media = set()
    for n in names:
        if not n.endswith(".rels"):
            continue
        root = etree.fromstring(zf.read(n))
        for rel in root:
            if rel.attrib.get("TargetMode", "").lower() == "external":
                continue
            target = norm_target(n, rel.attrib.get("Target", ""))
            if target.startswith("xl/media/"):
                referenced_media.add(target)

    orphaned_media = sorted(set(media_files) - referenced_media)
    dup_extra_bytes = sum(
        media_sizes[g[0]] * (len(g) - 1) for g in hash_groups.values() if len(g) > 1
    )

    print(f"=== DIAGNOSIS: {file_size_bytes / 1024 / 1024:.2f} MB ({len(names)} entries) ===")
    print("Sheets:")
    for s in sheets:
        print(f"  - {s['name']} (state={s['state']}, path={s['path']})")

    print("Top size buckets (compressed / raw):")
    for k, (cnt, cs, fs) in sorted(by_prefix.items(), key=lambda x: x[1][1], reverse=True)[:8]:
        print(f"  {cnt:4d} files | {cs / 1024 / 1024:6.2f} MB / {fs / 1024 / 1024:6.2f} MB | {k}")

    print(
        f"Media: {len(media_files)} files, {sum(media_sizes.values()) / 1024 / 1024:.2f} MB raw | "
        f"unique={len(hash_groups)} | duplicate_waste={dup_extra_bytes / 1024 / 1024:.2f} MB | "
        f"orphaned={len(orphaned_media)}"
    )
    print(f"WPS cellimages.xml: {has_cellimages} | WpsReserved drawings: {sorted(wps_drawings)}")

    # Warn about non-media bloat
    warnings = []
    for info in zf.infolist():
        if re.match(r"xl/worksheets/sheet\d+\.xml$", info.filename) and info.file_size > 5 * 1024 * 1024:
            warnings.append(
                f"Worksheet XML is large ({info.file_size / 1024 / 1024:.1f} MB raw): {info.filename} "
                f"(possible inflated empty formatted rows/columns)"
            )
        if info.filename == "xl/styles.xml" and info.file_size > 2 * 1024 * 1024:
            warnings.append(f"styles.xml is large ({info.file_size / 1024 / 1024:.1f} MB raw)")
    for prefix in ("xl/pivotCache", "xl/embeddings", "customXml"):
        if prefix in by_prefix and by_prefix[prefix][2] > 2 * 1024 * 1024:
            warnings.append(
                f"{prefix} is large ({by_prefix[prefix][2] / 1024 / 1024:.1f} MB raw)"
            )
    if warnings:
        print("Other bloat warnings:")
        for w in warnings:
            print(f"  [!] {w}")

    return {
        "sheets": sheets,
        "wps_drawings": wps_drawings,
        "has_cellimages": has_cellimages,
        "media_files": media_files,
        "media_hashes": media_hashes,
        "media_sizes": media_sizes,
    }


def check_zip_header(path: str):
    """Detect non-ZIP / DLP-encrypted xlsx headers before opening."""
    with open(path, "rb") as f:
        head = f.read(16)
    if head.startswith(b"%TSD-Header"):
        print(
            f"ERROR: file appears to be DLP-encrypted (%TSD-Header): {path}\n"
            "Decrypt the file first before running this cleaner.",
            file=sys.stderr,
        )
        sys.exit(3)
    if not head.startswith(b"PK"):
        print(
            f"ERROR: file is not a valid ZIP/.xlsx archive (magic bytes: {head[:8]!r}): {path}",
            file=sys.stderr,
        )
        sys.exit(3)


def clean_xlsx(src: str, dst: str, dedup: bool = True, inspect_only: bool = False):
    src_size = os.path.getsize(src)
    with zipfile.ZipFile(src, "r") as zin:
        names = set(zin.namelist())
        info = analyze_zip(zin, src_size)
        if inspect_only:
            return info

        sheets = info["sheets"]
        wps_drawings = info["wps_drawings"]
        has_cellimages = info["has_cellimages"]
        media_hashes = info["media_hashes"]
        media_sizes = info["media_sizes"]

        used_ids = collect_used_dispimg_ids(zin, sheets)
        overrides = {}  # zip_path -> bytes
        pruned_stats = []

        # 1. Prune xl/cellimages.xml and WPS reserved drawings (only entries matching used IDs)
        def prune_image_pool(xml_path: str, rels_path: str, label: str):
            if xml_path not in names or rels_path not in names:
                return 0, 0
            root = etree.fromstring(zin.read(xml_path))
            rels_root = etree.fromstring(zin.read(rels_path))
            rid_to_rel = {r.attrib["Id"]: r for r in rels_root}

            kept_rids = set()
            kept_cnt = 0
            removed_cnt = 0
            for child in list(root):
                name, embed = find_name_and_embed(child)
                if name and ID_PATTERN.fullmatch(name):
                    if name in used_ids and embed in rid_to_rel:
                        kept_rids.add(embed)
                        kept_cnt += 1
                    else:
                        root.remove(child)
                        removed_cnt += 1
                else:
                    # Unknown/non-ID entry: preserve safely
                    if embed:
                        kept_rids.add(embed)
                    kept_cnt += 1

            for rel in list(rels_root):
                if rel.attrib.get("Id") not in kept_rids:
                    rels_root.remove(rel)

            overrides[xml_path] = dump_xml(root)
            overrides[rels_path] = dump_xml(rels_root)
            pruned_stats.append(f"{label}: kept {kept_cnt}, removed {removed_cnt}")
            return kept_cnt, removed_cnt

        if has_cellimages:
            prune_image_pool("xl/cellimages.xml", "xl/_rels/cellimages.xml.rels", "cellimages.xml")
        for dw in sorted(wps_drawings):
            prune_image_pool(dw, get_rels_for_part(dw), posixpath.basename(dw))

        # 2. Scan all .rels (using overridden versions where pruned) to find live media & optionally dedup
        canonical_by_key = {}  # (sha256, ext) -> canonical xl/media/... path
        if dedup:
            # Prefer paths referenced by cellimages.xml first so filenames stay stable
            rels_order = sorted(
                (n for n in names if n.endswith(".rels")),
                key=lambda x: (0 if x == "xl/_rels/cellimages.xml.rels" else 1, x),
            )
            for rels_path in rels_order:
                raw = overrides.get(rels_path)
                if raw is None:
                    raw = zin.read(rels_path)
                rels_root = etree.fromstring(raw)
                changed = False
                for rel in rels_root:
                    if rel.attrib.get("TargetMode", "").lower() == "external":
                        continue
                    orig_target = rel.attrib.get("Target", "")
                    resolved = norm_target(rels_path, orig_target)
                    if not resolved.startswith("xl/media/") or resolved not in media_hashes:
                        continue
                    ext = posixpath.splitext(resolved)[1].lower()
                    key = (media_hashes[resolved], ext)
                    if key not in canonical_by_key:
                        canonical_by_key[key] = resolved
                    else:
                        canon = canonical_by_key[key]
                        if canon != resolved:
                            rel.attrib["Target"] = make_relative_target(
                                rels_path, canon, orig_target
                            )
                            changed = True
                if changed:
                    overrides[rels_path] = dump_xml(rels_root)

        # Recompute final kept media from all post-clean .rels
        kept_media = set()
        for n in names:
            if not n.endswith(".rels"):
                continue
            raw = overrides.get(n)
            if raw is None:
                raw = zin.read(n)
            rels_root = etree.fromstring(raw)
            for rel in rels_root:
                if rel.attrib.get("TargetMode", "").lower() == "external":
                    continue
                resolved = norm_target(n, rel.attrib.get("Target", ""))
                if resolved.startswith("xl/media/") and resolved in names:
                    kept_media.add(resolved)

        # Warn if any kept single image is very large (> 5 MB raw)
        huge_kept = [
            (m, media_sizes[m]) for m in sorted(kept_media) if media_sizes.get(m, 0) > 5 * 1024 * 1024
        ]

        # 3. Write cleaned archive atomically (supports --in-place cleanly)
        dst_dir = os.path.dirname(os.path.abspath(dst)) or "."
        fd, tmp_path = tempfile.mkstemp(prefix=".xlsx_clean_", suffix=".xlsx", dir=dst_dir)
        os.close(fd)
        skipped_media = 0
        try:
            with zipfile.ZipFile(
                tmp_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6
            ) as zout:
                for zi_in in zin.infolist():
                    name = zi_in.filename
                    if name.startswith("xl/media/") and name not in kept_media:
                        skipped_media += 1
                        continue
                    zi_out = zipfile.ZipInfo(name, date_time=zi_in.date_time)
                    if name in overrides:
                        zi_out.compress_type = zipfile.ZIP_DEFLATED
                        zout.writestr(zi_out, overrides[name])
                    else:
                        zi_out.compress_type = zi_in.compress_type
                        zi_out.external_attr = zi_in.external_attr
                        zout.writestr(zi_out, zin.read(name))
        except Exception:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
            raise

    os.replace(tmp_path, dst)

    dst_size = os.path.getsize(dst)
    print("\n=== CLEAN SUMMARY ===")
    for line in pruned_stats:
        print(f"  {line}")
    print(f"  Media kept: {len(kept_media)} | removed (orphaned/duplicate): {skipped_media}")
    if huge_kept:
        print("  [!] Large STILL-USED images (>5 MB raw, not compressed):")
        for m, sz in huge_kept:
            print(f"      - {m}: {sz / 1024 / 1024:.2f} MB")
    print(f"  Original: {src_size / 1024 / 1024:.2f} MB")
    print(f"  Cleaned:  {dst_size / 1024 / 1024:.2f} MB")
    saved = src_size - dst_size
    pct = (saved / src_size * 100) if src_size else 0.0
    print(f"  Saved:    {saved / 1024 / 1024:.2f} MB ({pct:.1f}% reduction)")
    print(f"  Output:   {dst}")
    return info


def get_pool_hashes(zf: zipfile.ZipFile, xml_path: str):
    rels_path = get_rels_for_part(xml_path)
    names = set(zf.namelist())
    if xml_path not in names or rels_path not in names:
        return {}
    root = etree.fromstring(zf.read(xml_path))
    rels_root = etree.fromstring(zf.read(rels_path))
    rid_to_target = {r.attrib["Id"]: r.attrib["Target"] for r in rels_root}
    result = {}
    for child in root:
        name, embed = find_name_and_embed(child)
        if name and embed and embed in rid_to_target:
            mp = norm_target(rels_path, rid_to_target[embed])
            if mp in names:
                result[name] = hashlib.sha256(zf.read(mp)).hexdigest()
    return result


def verify_xlsx(src: str, dst: str, info: dict, skip_openpyxl: bool = False):
    print("\n=== VERIFICATION ===")
    with zipfile.ZipFile(dst, "r") as zd:
        bad = zd.testzip()
        assert bad is None, f"ZIP CRC error at {bad}"
        print("  ZIP CRC test: PASS")

        names = set(zd.namelist())
        xml_cnt = 0
        for n in names:
            if n.endswith(".xml") or n.endswith(".rels"):
                etree.fromstring(zd.read(n))
                xml_cnt += 1
        print(f"  XML/rels well-formedness: PASS ({xml_cnt} files)")

        # Check all internal .rels targets exist
        referenced_media = set()
        for n in names:
            if not n.endswith(".rels"):
                continue
            rels_root = etree.fromstring(zd.read(n))
            for rel in rels_root:
                if rel.attrib.get("TargetMode", "").lower() == "external":
                    continue
                tp = norm_target(n, rel.attrib.get("Target", ""))
                assert tp in names, f"Broken rel in {n}: {rel.attrib.get('Target')} -> {tp}"
                if tp.startswith("xl/media/"):
                    referenced_media.add(tp)
        print("  Internal .rels integrity: PASS (0 broken links)")

        all_media = {n for n in names if n.startswith("xl/media/")}
        assert all_media == referenced_media, f"Orphaned media left: {all_media - referenced_media}"
        print(f"  Media references: PASS ({len(all_media)} files, 0 orphans)")

        # Verify DISPIMG coverage & hash parity if applicable
        sheets = info["sheets"]
        used_ids = collect_used_dispimg_ids(zd, sheets)
        pools = []
        if "xl/cellimages.xml" in names:
            pools.append("xl/cellimages.xml")
        pools.extend(sorted(info["wps_drawings"]))

        if pools and used_ids:
            with zipfile.ZipFile(src, "r") as zs:
                for pool in pools:
                    src_hashes = get_pool_hashes(zs, pool)
                    dst_hashes = get_pool_hashes(zd, pool)
                    expected = used_ids & set(src_hashes.keys())
                    missing = expected - set(dst_hashes.keys())
                    assert not missing, f"Missing DISPIMG IDs in {pool}: {missing}"
                    for sid in expected:
                        assert dst_hashes[sid] == src_hashes[sid], f"Hash mismatch for {sid} in {pool}"
                    print(
                        f"  DISPIMG parity ({pool}): PASS ({len(expected)}/{len(expected)} hashes matched)"
                    )

    if not skip_openpyxl:
        import warnings
        warnings.filterwarnings("ignore", category=UserWarning)
        try:
            import openpyxl
            from PIL import Image
            Image.MAX_IMAGE_PIXELS = None
        except Exception:
            import openpyxl

        wb_s = openpyxl.load_workbook(src, data_only=False)
        wb_d = openpyxl.load_workbook(dst, data_only=False)
        assert wb_s.sheetnames == wb_d.sheetnames, (
            f"Sheet list differs: {wb_s.sheetnames} vs {wb_d.sheetnames}"
        )
        checked = 0
        for sname in wb_s.sheetnames:
            if sname == WPS_RESERVED_SHEET:
                continue
            ws_s, ws_d = wb_s[sname], wb_d[sname]
            assert ws_s.max_row == ws_d.max_row and ws_s.max_column == ws_d.max_column, (
                f"Dimension mismatch in {sname}"
            )
            diffs = 0
            for r in range(1, ws_s.max_row + 1):
                for c in range(1, ws_s.max_column + 1):
                    if ws_s.cell(r, c).value != ws_d.cell(r, c).value:
                        diffs += 1
            assert diffs == 0, f"Found {diffs} cell differences in {sname}"
            checked += 1
            print(f"  openpyxl cell parity [{sname}] ({ws_s.max_row}x{ws_s.max_column}): PASS (0 diffs)")
        wb_s.close()
        wb_d.close()
        if checked == 0:
            print("  openpyxl cell parity: skipped (no non-reserved sheets)")
    else:
        print("  openpyxl cell parity: SKIPPED (--skip-openpyxl)")


def main():
    parser = argparse.ArgumentParser(description="Clean orphaned/duplicate cache in .xlsx files.")
    parser.add_argument("input", help="Path to source .xlsx file")
    parser.add_argument("-o", "--output", help="Output .xlsx path (default: <stem>-已清理.xlsx)")
    parser.add_argument("--in-place", action="store_true", help="Overwrite input file in place")
    parser.add_argument("--inspect", action="store_true", help="Diagnose only; do not write output")
    parser.add_argument("--no-dedup", action="store_true", help="Do not deduplicate identical media")
    parser.add_argument("--skip-openpyxl", action="store_true", help="Skip openpyxl cell parity check")
    args = parser.parse_args()

    src = os.path.abspath(args.input)
    if not os.path.isfile(src):
        print(f"ERROR: file not found: {src}", file=sys.stderr)
        sys.exit(2)
    if not src.lower().endswith(".xlsx"):
        print(f"ERROR: only .xlsx files are supported (got: {src})", file=sys.stderr)
        sys.exit(2)

    check_zip_header(src)

    if args.inspect:
        clean_xlsx(src, "", dedup=not args.no_dedup, inspect_only=True)
        return

    if args.in_place:
        dst = src
    elif args.output:
        dst = os.path.abspath(args.output)
    else:
        p = Path(src)
        dst = str(p.with_name(f"{p.stem}-已清理{p.suffix}"))

    info = clean_xlsx(src, dst, dedup=not args.no_dedup, inspect_only=False)
    verify_xlsx(src, dst, info, skip_openpyxl=args.skip_openpyxl)


if __name__ == "__main__":
    main()
