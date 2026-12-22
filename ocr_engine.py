"""Prototype for ONE officially accessible SIR PDF or a locally downloaded PDF.

Exports aggregate summary JSON by default. Optional --check prompts for your own
EPIC and performs an in-memory exact-match search of the selected PDF.
Add --details to save the selected matching card details privately to JSON.
If the matched card carries a deletion marker, only the name and reason are shown.
EPIC-only optimized search with bounded parallel page OCR.
Choose one Hyderabad assembly constituency and polling part to construct its official PDF link.
Use --skip-summary to avoid OCR of the statistical cells when speed matters.
No bulk URLs, CAPTCHA workarounds, all-voter export, or stored full EPIC.
Layout calibrated on Telangana SIR Final Roll 2026, English, AC 59 / Part 194.
"""
import argparse
import bisect
import csv
import time
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
import getpass
import io
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlparse

import pymupdf as fitz
from urllib.request import Request, build_opener, HTTPRedirectHandler
from urllib.error import HTTPError, URLError
from PIL import Image, ImageOps

BASE_W, BASE_H = 1555, 2200
LIMIT = 50 * 1024 * 1024
EPIC = re.compile(r"^[A-Z]{3}[0-9]{7}$")
CODES = {"E": "Expired", "S": "Shifted/Change of Residence",
         "R": "Duplicate", "M": "Missing", "Q": "Disqualified"}


# Constituency codes shown in the supplied official Hyderabad dropdown.
# Part numbers must be selected from the official roll listing; the existence
# of a generated URL is not guaranteed until the selected file is verified.
CONSTITUENCIES = {
    57: "Musheerabad", 58: "Malakpet", 59: "Amberpet",
    60: "Khairatabad", 61: "Jubilee Hills", 62: "Sanathnagar",
    63: "Nampally", 64: "Karwan", 65: "Goshamahal",
    66: "Charminar", 67: "Chandrayangutta", 68: "Yakutpura",
    69: "Bahadurpura", 70: "Secunderabad", 71: "Secunderabad Cantonment",
}


def build_roll_url(ac, part):
    if ac not in CONSTITUENCIES:
        raise ValueError("Select a Hyderabad constituency (57 to 71).")
    if not isinstance(part, int) or part <= 0:
        raise ValueError("Enter a positive polling part number from the official list.")
    return (f"https://voters.eci.gov.in/eroll/2026/s29/sir-finalroll/{ac}/"
            f"2026-EROLLGEN-S29-{ac}-SIR-FinalRoll-Revision1-ENG-{part}-WI.pdf")


def prompt_selection():
    print("\n=== Hyderabad SIR Final Roll 2026 ===")
    for ac, name in CONSTITUENCIES.items():
        print(f"{ac} - {name}")
    ac = int(input("Select your Assembly Constituency number: ").strip())
    part = int(input("Enter your polling part number from ECI: ").strip())
    return ac, part


def download_pdf(url):
    parsed = urlparse(url)
    if parsed.scheme != "https" or parsed.hostname != "voters.eci.gov.in" or not parsed.path.lower().endswith(".pdf"):
        raise ValueError("Use a direct HTTPS PDF URL on voters.eci.gov.in.")
    # One request only. Do not try to bypass access restrictions.
    class NoRedirect(HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            return None
    opener = build_opener(NoRedirect())
    try:
        with opener.open(Request(url, headers={"Accept":"application/pdf"}), timeout=90) as response:
            if response.status != 200:
                raise ValueError(f"Official server returned HTTP {response.status}. Download manually and use --pdf.")
            data = bytearray()
            while True:
                chunk = response.read(65536)
                if not chunk:
                    break
                data.extend(chunk)
                if len(data) > LIMIT:
                    raise ValueError("PDF exceeds 50 MB; use a smaller official part PDF.")
    except HTTPError as exc:
        raise ValueError(f"Official server returned HTTP {exc.code}. Download manually and use --pdf.") from exc
    if not data.startswith(b"%PDF-"):
        raise ValueError("Response was not a PDF; download from the official site manually.")
    return bytes(data)


def ocr(image, tess, psm=7, whitelist=None, tsv=False):
    buf = io.BytesIO()
    image.save(buf, format="PNG", compress_level=1)
    cmd = [tess, "stdin", "stdout", "-l", "eng", "--psm", str(psm)]
    if whitelist:
        cmd += ["-c", "tessedit_char_whitelist=" + whitelist]
    if tsv:
        cmd.append("tsv")
    result = subprocess.run(cmd, input=buf.getvalue(), capture_output=True,
                            timeout=40, env={**os.environ, "OMP_THREAD_LIMIT": "1"})
    if result.returncode:
        raise RuntimeError(result.stderr.decode(errors="replace").strip())
    return result.stdout.decode(errors="replace").strip()


def render(page, scale=1.3):
    pix = page.get_pixmap(matrix=fitz.Matrix(scale, scale), colorspace=fitz.csGRAY)
    return Image.frombytes("L", (pix.width, pix.height), pix.samples)


def crop(im, x1, y1, x2, y2):
    return im.crop((round(x1*im.width/BASE_W), round(y1*im.height/BASE_H),
                    round(x2*im.width/BASE_W), round(y2*im.height/BASE_H)))


def cleaned(im):
    return ImageOps.expand(ImageOps.autocontrast(im), border=10, fill=255)


def read_number(im, tess):
    raw = ocr(cleaned(im), tess, 7, "0123456789")
    return int(raw) if raw.isdigit() else None


def read_summary(doc, tess, skip_cells=False):
    im = render(doc[-1])
    header = ocr(crop(im, 20, 10, 1530, 165), tess, 6)
    heading = re.sub(r"\s+", " ", header).upper()
    if "SUMMARY" not in heading or "ELECTOR" not in heading:
        return {"status": "unsupported_layout", "source_page": len(doc),
                "warning": "Last page was not recognized as an elector summary."}
    ac = re.search(r"(?i)constituency.*?:\s*(\d+)\s*[-–]\s*([A-Za-z ]+?)(?=\s+Part\b|\n|$)", header)
    part = re.search(r"(?i)Part\s+No\.?\s*:\s*(\d+)", header)
    if skip_cells:
        return {"status": "statistics_skipped", "constituency_number": int(ac.group(1)) if ac else None, "constituency_name": ac.group(2).strip() if ac else None, "part_number": int(part.group(1)) if part else None, "source_page": len(doc)}
    # Summary row and column bounds calibrated on supplied file.
    cols = [(1026,1118),(1132,1242),(1253,1373),(1386,1518)]
    rows = {"mother_roll":(444,565), "additions":(585,648),
            "deletions":(660,723), "gender_difference":(738,802),
            "net_electors":(818,881)}
    data = {}
    for name, (y1,y2) in rows.items():
        numbers = [read_number(crop(im,x1,y1,x2,y2), tess) for x1,x2 in cols]
        data[name] = dict(zip(("male","female","third_gender","total"), numbers))
    modifications = read_number(crop(im, 775, 1060, 880, 1128), tess)
    warnings = []
    for name, row in data.items():
        if None in row.values():
            warnings.append(f"{name}: failed to read one or more cells")
        elif row["male"]+row["female"]+row["third_gender"] != row["total"]:
            warnings.append(f"{name}: gender totals do not reconcile")
    for key in ("male","female","third_gender","total"):
        nums = [data[name][key] for name in rows]
        if None not in nums and nums[0]+nums[1]-nums[2]+nums[3] != nums[4]:
            warnings.append(f"{key}: revision totals do not reconcile")
    if modifications is None:
        warnings.append("Could not read modifications")
    if not ac or not part:
        warnings.append("Could not reliably read constituency/part from header")
    return {
        "status": "review_required" if warnings else "totals_reconciled",
        "constituency_number": int(ac.group(1)) if ac else None,
        "constituency_name": ac.group(2).strip() if ac else None,
        "part_number": int(part.group(1)) if part else None,
        "source_page": len(doc),
        "statistics": data,
        "modifications": modifications,
        "warnings": warnings,
    }


def card_boxes():
    # Three columns, ten possible cards per page, English sample layout.
    for row in range(10):
        y = 74 + row * 207.5
        for x in (38, 535, 1031):
            yield (x, y)


def read_card_names(im, x, y, tess):
    # Transient local OCR, never written as raw voter data.
    raw = ocr(cleaned(crop(im, x+8, y+39, x+357, y+129)), tess, 6)
    fields = {"name": None, "relative_type": None, "relative_name": None}
    active = None
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        match = re.match(r"(?i)^name\s*[:;.-]\s*(.+)$", line)
        if match:
            fields["name"] = match.group(1).strip()
            active = "name"
            continue
        match = re.match(r"(?i)^(father|mother|husband|wife|guardian|other)(?:['’]?s)?\s+name\s*[:;.-]\s*(.+)$", line)
        if match:
            fields["relative_type"] = match.group(1).lower()
            fields["relative_name"] = match.group(2).strip()
            active = "relative_name"
            continue
        if re.search(r"(?i)house\s*(?:number|no)|\bage\b|\bgender\b|\bdeleted\b|\d", line):
            active = None
        elif active and re.fullmatch(r"[A-Za-z .'-]+", line):
            # Accept a wrapped name only when the continuation looks like a name.
            fields[active] += " " + line
            active = None
        else:
            active = None
    return fields


def read_selected_card_details(im, x, y, epic, tess, fields=None):
    fields = fields or read_card_names(im, x, y, tess)
    name = fields["name"]
    relation_type = fields["relative_type"]
    relative_name = fields["relative_name"]
    serial = read_number(crop(im, x+65, y+6, x+162, y+35), tess)
    if serial is None:
        serial = read_number(crop(im, x+110, y+7, x+160, y+34), tess)
    header = ocr(cleaned(crop(im, 35, 8, 1500, 71)), tess, 6)
    section = re.search(r"(?i)section\s+no\.?\s+and\s+name\s*:?\s*(\d+)\s*[-:]?\s*(.+)", header)
    return {
        "name_ocr": name,
        "epic_masked": epic[:3] + "****" + epic[-3:] if EPIC.fullmatch(epic) else None,
        "relative_type_ocr": relation_type,
        "relative_name_ocr": relative_name,
        "serial_number_ocr": serial,
        "section_number_ocr": int(section.group(1)) if section else None,
        "area_ocr": section.group(2).strip() if section else None,
        "details_require_review": True,
    }


def find_in_page(im, epic, tess, details=False):
    # OCR just the ID strips. TSV positions map matches to their card, so
    # a positive page no longer requires rescanning every individual card.
    boxes = list(card_boxes())
    strips = [cleaned(crop(im, x+355, y+3, x+479, y+34)) for x,y in boxes]
    width = max(p.width for p in strips)
    height = sum(p.height+8 for p in strips)
    sheet = Image.new("L", (width, height), 255)
    starts = []
    y = 0
    for strip in strips:
        starts.append(y)
        sheet.paste(strip, (0,y))
        y += strip.height+8
    allowed = "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
    text = ocr(sheet, tess, 6, allowed, tsv=True)
    words = [[] for _ in boxes]
    all_words = []
    for row in csv.DictReader(io.StringIO(text), delimiter="\t"):
        if row.get("level") != "5":
            continue
        token = re.sub(r"[^A-Z0-9]", "", (row.get("text") or "").upper())
        if not token:
            continue
        all_words.append(token)
        try:
            center = int(row["top"])+int(row["height"])/2
        except (ValueError, KeyError, TypeError):
            continue
        i = bisect.bisect_right(starts, center)-1
        if 0 <= i < len(boxes):
            words[i].append(token)
    if epic not in "".join(all_words):
        return []
    candidates = [i for i, w in enumerate(words) if epic in "".join(w)]
    matches = []
    inspected = set()

    def verify(i):
        inspected.add(i)
        x,y = boxes[i]
        token = re.sub(r"[^A-Z0-9]", "", ocr(strips[i], tess, 7, allowed).upper())
        if token != epic:
            return
        marker = ocr(cleaned(crop(im,x+10,y+10,x+40,y+34)), tess, 10, "ESRMQ")
        match = {"card_position":i+1,
                 "possible_deletion_marker":marker if marker in CODES else None,
                 "possible_deletion_reason":CODES.get(marker),
                 "status":"candidate_deletion_marker" if marker in CODES else "found_review_required"}
        if details:
            match["voter_details"] = read_selected_card_details(im,x,y,epic,tess)
        if details and marker in CODES:
            match["name_ocr"] = match["voter_details"].get("name_ocr")
        matches.append(match)

    for i in candidates:
        verify(i)
    # Preserve the older page-level verification as a fallback if TSV
    # could not localize the match or an individual OCR confirmation failed.
    if not candidates or len(matches) != len(candidates):
        for i in range(len(boxes)):
            if i not in inspected:
                verify(i)
    return sorted(matches, key=lambda m:m["card_position"])


def check_own_entry(doc, epic, tess, details=False, workers=4):
    if not EPIC.fullmatch(epic):
        raise ValueError("Enter a valid 3-letter / 7-digit EPIC for this prototype.")
    start = time.perf_counter()
    matches = []
    indices = iter(range(2, len(doc)-1))
    count = max(0, len(doc)-3)
    completed = 0
    # Render on the main thread; only in-memory PIL images enter OCR workers.
    # Limit the number of pending images to the worker count.
    with ThreadPoolExecutor(max_workers=workers) as pool:
        pending = {}
        def submit_next():
            i = next(indices, None)
            if i is not None:
                im = render(doc[i])
                pending[pool.submit(find_in_page,im,epic,tess,details)] = i
        for _ in range(min(workers, count)):
            submit_next()
        while pending:
            done, _ = wait(pending, return_when=FIRST_COMPLETED)
            for future in done:
                i = pending.pop(future)
                for match in future.result():
                    matches.append({"source_page":i+1, **match})
                completed += 1
                print(f"Checked {completed}/{count} voter-card pages", file=sys.stderr)
                submit_next()
    # Scan every card page including additions; do not stop at first hit.
    matches.sort(key=lambda m:(m["source_page"],m["card_position"]))
    return {"status":"matching_card_found_review_required" if matches else "no_ocr_match",
            "matches":matches,
            "pages_checked":completed,
            "workers":workers,
            "search_seconds":round(time.perf_counter()-start,2),
            "warning":"OCR can miss cards or markers. No match does not mean deleted; verify against original PDF and official ECI search."}


def print_check_result(matches):
    deleted = [m for m in matches if m["possible_deletion_marker"] in CODES]
    if deleted:
        for m in deleted:
            code = m["possible_deletion_marker"]
            name = m.get("name_ocr") or f"unreadable (check page {m['source_page']})"
            print(f"Name: {name}")
            print(f"Possible deletion marker in this PDF: {code} - {CODES[code]} (verify)")
    elif matches:
        print("Entry found. No deletion marker detected.")
    else:
        print("EPIC not matched by OCR. This does not mean it was deleted.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--url", help="One official HTTPS PDF URL")
    group.add_argument("--pdf", help="Path to a manually downloaded PDF")
    group.add_argument("--ac", type=int, choices=list(CONSTITUENCIES), help="Hyderabad assembly constituency number")
    parser.add_argument("--part", type=int, help="Polling part number (requires --ac)")
    parser.add_argument("--show-url", action="store_true", help="Print the generated official link without downloading it")
    parser.add_argument("--out", default="roll_summary.json", help="JSON output filename")
    parser.add_argument("--check", action="store_true", help="Privately check your own EPIC; no full ID saved")
    parser.add_argument("--workers", type=int, default=min(4, os.cpu_count() or 1), help="Parallel OCR workers, 1 to 8 (default: up to 4)")
    parser.add_argument("--skip-summary", action="store_true", help="Read only roll identity; skip numerical statistics for faster search")
    parser.add_argument("--details", action="store_true", help="With --check: save OCR details only for the matching card to a private local JSON file")
    parser.add_argument("--tesseract", default=shutil.which("tesseract") or r"C:\Program Files\Tesseract-OCR\tesseract.exe")
    args = parser.parse_args()
    if not (args.url or args.pdf or args.ac is not None):
        if not sys.stdin.isatty():
            parser.error("Provide --ac and --part, --url, or --pdf.")
        args.ac, args.part = prompt_selection()
        if not args.show_url:
            args.check, args.details, args.skip_summary = True, True, True
    if args.ac is not None:
        if args.part is None:
            parser.error("--ac requires --part")
        args.url = build_roll_url(args.ac, args.part)
        print("Official PDF:", args.url, file=sys.stderr)
    elif args.part is not None:
        parser.error("--part requires --ac")
    if args.show_url:
        if args.ac is None:
            parser.error("--show-url requires --ac and --part")
        print(args.url)
        return
    if not 1 <= args.workers <= 8:
        parser.error("--workers must be between 1 and 8")
    if args.details and not args.check:
        parser.error("--details requires --check")
    if args.details:
        print("Private mode: output contains matching-card personal information. Keep the JSON local.", file=sys.stderr)
    if not Path(args.tesseract).is_file() and not shutil.which(args.tesseract):
        parser.error("Tesseract executable not found. Install it, or pass --tesseract with its executable path.")
    started = time.perf_counter()
    if args.url:
        data = download_pdf(args.url)
    else:
        if Path(args.pdf).stat().st_size > LIMIT:
            parser.error("File exceeds 50 MB.")
        data = Path(args.pdf).read_bytes()
    with fitz.open(stream=data, filetype="pdf") as doc:
        if len(doc) < 3 or len(doc) > 150:
            raise ValueError("Unexpected page count for this prototype.")
        result = {"page_count": len(doc), "summary": read_summary(doc, args.tesseract,args.skip_summary)}
        if args.ac is not None:
            if (result["summary"].get("constituency_number") != args.ac or
                    result["summary"].get("part_number") != args.part):
                raise ValueError("PDF identity could not be verified against the selected constituency and part. Check the official PDF.")
            result["selection"] = {"district":"Hyderabad","constituency_number":args.ac,
                                   "constituency_name":CONSTITUENCIES[args.ac],
                                   "part_number":args.part,"source_url":args.url}
        if args.check:
            if result["summary"]["status"] == "unsupported_layout":
                parser.error("Cannot check an unsupported PDF layout.")
            epic = getpass.getpass("Enter your own EPIC (typing hidden, not stored): ").strip().upper()
            result["private_check"] = check_own_entry(doc,epic,args.tesseract,args.details,args.workers)
    result["elapsed_seconds_including_input"] = round(time.perf_counter()-started,2)
    path = Path(args.out)
    path.write_text(json.dumps(result, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"Saved {path.resolve()}")
    if args.check:
        print_check_result(result["private_check"]["matches"])
    else:
        print(json.dumps(result, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    try:
        main()
    except (ValueError, RuntimeError, OSError, URLError, subprocess.TimeoutExpired) as exc:
        sys.exit(f"Error: {exc}")