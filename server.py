#!/usr/bin/env python3
"""Tablet-friendly scan capture and Paperless-ngx handoff."""
from concurrent.futures import ThreadPoolExecutor
import csv
import fcntl
import io
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import secrets
from shutil import which
import subprocess
from tempfile import TemporaryDirectory
import threading
import time
from urllib.parse import urlsplit

APP = Path(__file__).parent
SPOOL = Path(os.environ.get("SCAN_CONSOLE_SPOOL", Path.home() / ".local/share/paperless-scan-console")).expanduser().resolve()
STATE = SPOOL / ".web"
CONSUME = Path(os.environ.get("SCAN_CONSOLE_CONSUME_DIR", SPOOL)).expanduser().resolve()
DEVICE = os.environ.get("SCAN_CONSOLE_DEVICE", "")
EPSON_NATIVE = os.environ.get("SCAN_CONSOLE_EPSON_NATIVE") == "1"
MAGICK = which("magick") or "convert"
PAGE = re.compile(r"[0-9a-f]{12}-[0-9]{4}")
PORT = int(os.environ.get("SCAN_CONSOLE_PORT", "8765"))
BIND = os.environ.get("SCAN_CONSOLE_BIND", "127.0.0.1")
ORIGIN = f"http://{BIND}:{PORT}"
GUARD = threading.RLock()
BUSY = False
MESSAGE = ""
TOKEN = ""


def save(state):
    temporary = STATE / ".state.tmp"
    temporary.write_text(json.dumps(state), encoding="utf-8")
    temporary.replace(STATE / "state.json")


def load():
    path = STATE / "state.json"
    if not path.exists():
        return {"pages": [], "fronts": []}
    return json.loads(path.read_text(encoding="utf-8"))


def run(argv, timeout=180):
    return subprocess.run(argv, capture_output=True, text=True, timeout=timeout, check=True)


def path_for(page, extension):
    return STATE / (page + extension)


def delete_pages(pages):
    for page in pages:
        for extension in (".tiff", ".jpg"):
            path_for(page, extension).unlink(missing_ok=True)


def rotate_raster(scanned, angle, thumbnail=None):
    rotated = scanned.with_name("." + scanned.stem + "-rotated.tiff")
    preview = thumbnail.with_name("." + thumbnail.stem + "-rotated.jpg") if thumbnail else None
    try:
        run([MAGICK, str(scanned), "-rotate", str(angle), "+repage",
             "-compress", "lzw", str(rotated)], timeout=45)
        if preview:
            run([MAGICK, str(rotated), "-thumbnail", "220x300", str(preview)], timeout=20)
        rotated.replace(scanned)
        if preview:
            preview.replace(thumbnail)
    finally:
        rotated.unlink(missing_ok=True)
        if preview:
            preview.unlink(missing_ok=True)


def upright_text_score(scanned, angle):
    # OCR the detection copy only. The saved scan keeps its resolution and colors.
    raster = subprocess.run(
        [MAGICK, str(scanned), "-resize", "2100x2100>", "-colorspace", "Gray",
         "-rotate", str(angle), "png:-"],
        check=True, capture_output=True, timeout=12,
    ).stdout
    result = subprocess.run(
        ["tesseract", "stdin", "stdout", "-l", "eng", "--psm", "11", "--dpi", "210", "tsv"],
        input=raster, check=True, capture_output=True, timeout=12,
        env={**os.environ, "OMP_THREAD_LIMIT": "1"},
    )
    words = []
    for row in csv.DictReader(io.StringIO(result.stdout.decode()), delimiter="\t"):
        if row["text"] and float(row["conf"]) >= 75:
            letters = sum(char.isalpha() for char in row["text"])
            if letters >= 3:
                words.append(min(letters, 10))
    return sum(words), len(words), angle


def detect_page_turn(scanned):
    try:
        result = run(["tesseract", str(scanned), "stdout", "-l", "osd", "--psm", "0"], timeout=25)
        turn = re.search(r"^Rotate:\s+(0|90|180|270)\s*$", result.stdout, re.M)
        confidence = re.search(r"^Orientation confidence:\s+([0-9.]+)\s*$", result.stdout, re.M)
        if turn and confidence and float(confidence[1]) >= 10:
            return int(turn[1])
    except subprocess.SubprocessError:
        # Sparse receipts can have too little text for script orientation.
        pass

    with ThreadPoolExecutor(max_workers=4) as pool:
        scores = sorted(pool.map(lambda angle: upright_text_score(scanned, angle), (0, 90, 180, 270)),
                        reverse=True)
    best_score, word_count, angle = scores[0]
    runner_up = scores[1][0]
    if word_count >= 6 and best_score >= max(30, runner_up + 20, runner_up * 1.6):
        return angle
    return 0


def orient_page(scanned):
    """Correct a quarter turn only when readable text supports it."""
    try:
        angle = detect_page_turn(scanned)
        if angle:
            rotate_raster(scanned, angle)
    except (ValueError, KeyError, subprocess.SubprocessError):
        # If detection or rotation fails, keep the captured page for manual review.
        return


def rotate_draft_page(page):
    rotate_raster(path_for(page, ".tiff"), 90, path_for(page, ".jpg"))
    with GUARD:
        state = load()
        revisions = state.setdefault("page_revisions", {})
        revisions[page] = revisions.get(page, 0) + 1
        save(state)
    return "Rotated the page 90° clockwise."


def enhance_text(scanned):
    enhanced = scanned.with_name("." + scanned.stem + "-contrast.tiff")
    try:
        run([MAGICK, str(scanned), "-colorspace", "Gray",
             "-level", "16%,92%", "-gamma", "0.92", "-type", "TrueColor",
             "-depth", "8", "-compress", "lzw", str(enhanced)], timeout=45)
        enhanced.replace(scanned)
    finally:
        enhanced.unlink(missing_ok=True)


def unpack_feeder_pdf(pdf, token, dpi):
    info = run(["pdfinfo", str(pdf)], timeout=15).stdout
    pages = re.search(r"^Pages:\s+(\d+)\s*$", info, re.M)
    if not pages or not 1 <= int(pages[1]) <= 9999:
        raise ValueError("The feeder did not return a readable PDF.")
    prefix = pdf.parent / "page"
    run(["pdftoppm", "-r", str(dpi), "-tiff", "-tiffcompression", "lzw",
         str(pdf), str(prefix)], timeout=120)
    images = sorted(pdf.parent.glob("page-*.tif"), key=lambda path: int(path.stem.split("-")[-1]))
    if len(images) != int(pages[1]):
        raise ValueError("The feeder PDF could not be separated into all of its pages.")
    for number, image in enumerate(images, start=1):
        image.replace(path_for(f"{token}-{number:04d}", ".tiff"))


def capture_epson_feeder(token, dpi):
    # This Epson returns the entire feeder stack as one PDF. SANE's eSCL
    # converter exposes only the first page of that response.
    origin = DEVICE.removeprefix("escl:")
    settings = f"""<scan:ScanSettings
        xmlns:pwg="http://www.pwg.org/schemas/2010/12/sm"
        xmlns:scan="http://schemas.hp.com/imaging/escl/2011/05/03">
      <pwg:Version>2.5</pwg:Version>
      <pwg:ScanRegions><pwg:ScanRegion>
        <pwg:ContentRegionUnits>escl:ThreeHundredthsOfInches</pwg:ContentRegionUnits>
        <pwg:Height>3510</pwg:Height><pwg:Width>2550</pwg:Width>
        <pwg:XOffset>0</pwg:XOffset><pwg:YOffset>0</pwg:YOffset>
      </pwg:ScanRegion></pwg:ScanRegions>
      <scan:DocumentFormatExt>application/pdf</scan:DocumentFormatExt>
      <scan:ColorMode>RGB24</scan:ColorMode>
      <scan:XResolution>{dpi}</scan:XResolution><scan:YResolution>{dpi}</scan:YResolution>
      <pwg:InputSource>Feeder</pwg:InputSource>
    </scan:ScanSettings>"""
    # Match the existing SANE HTTPS connection to the local, self-signed scanner.
    request = ["curl", "--insecure", "--fail", "--silent", "--show-error",
               "--connect-timeout", "5"]
    headers = run([*request, "--max-time", "10", "--dump-header", "-", "--output", "/dev/null",
                   "--header", "Content-Type: text/xml", "--data-binary", settings,
                   origin + "/eSCL/ScanJobs"], timeout=12).stdout
    location = re.search(r"^Location:[ \t]*(\S+)", headers, re.I | re.M)
    job = urlsplit(location[1]).path if location else ""
    if not re.fullmatch(r"/eSCL/ScanJobs/\d+/?", job):
        raise ValueError("The scanner did not return a valid feeder job.")
    job_url = origin + job.rstrip("/")
    with TemporaryDirectory(prefix=".feeder-", dir=STATE) as folder:
        pdf = Path(folder) / "feeder.pdf"
        try:
            run([*request, "--max-time", "480", "--output", str(pdf),
                 job_url + "/NextDocument"], timeout=485)
        finally:
            # The Epson holds the feeder open after delivering the PDF.
            # Release this job even when it fails, without discarding downloaded pages.
            try:
                run([*request, "--max-time", "5", "--request", "DELETE",
                     "--output", "/dev/null", job_url], timeout=7)
            except subprocess.SubprocessError:
                print("Could not release the Epson feeder job.", flush=True)
        unpack_feeder_pdf(pdf, token, dpi)


def capture(source, duplex, dpi, contrast, short_receipts=False):
    token = secrets.token_hex(6)
    with GUARD:
        state = load()
        front_pass = state["fronts"]
        if state.get("queue"):
            raise ValueError("Finish sending the current PDF before adding more pages.")
        if front_pass:
            source, dpi, duplex = state["duplex_source"], state["duplex_dpi"], True
            contrast = state.get("duplex_contrast", contrast)
            short_receipts = False
    args = ["scanimage", "-d", DEVICE, "--source", source, "--mode", "Color",
            "--resolution", str(dpi), "--format=tiff", f"--batch={STATE}/{token}-%04d.tiff"]
    if source == "Flatbed":
        args.append("--batch-count=1")
        if short_receipts:
            args.extend(["-x", "210", "-y", "110"])
    created = []
    try:
        # Keep access to the scanner exclusive during capture.
        with (STATE / "scanner.lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise ValueError("The scanner is busy with another capture. Try again when it stops.") from exc
            if source == "ADF" and EPSON_NATIVE:
                capture_epson_feeder(token, dpi)
            else:
                run(args, timeout=480)
        created = sorted(p.stem for p in STATE.glob(f"{token}-*.tiff"))
        if not created:
            raise ValueError("The scanner returned no pages. Check the paper and try again.")
        if front_pass and len(created) != len(front_pass):
            raise ValueError(f"Captured {len(created)} backs for {len(front_pass)} fronts. Reload the backs in the same order and scan again.")
        for page in created:
            orient_page(path_for(page, ".tiff"))
            if contrast:
                enhance_text(path_for(page, ".tiff"))
            run([MAGICK, str(path_for(page, ".tiff")), "-auto-orient",
                 "-thumbnail", "220x300", str(path_for(page, ".jpg"))], timeout=30)
        with GUARD:
            if front_pass:
                state["pages"].extend(item for pair in zip(front_pass, created) for item in pair)
                state["fronts"] = []
            elif duplex:
                state.update(fronts=created, duplex_source=source, duplex_dpi=dpi, duplex_contrast=contrast)
            else:
                state["pages"].extend(created)
            save(state)
        return f"Added {len(created)} {'page' if len(created) == 1 else 'pages'}."
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        failure = (getattr(exc, "stderr", "") or "").lower()
        if "out of documents" in failure or "no documents" in failure:
            raise ValueError("The feeder is empty. Load the sheets or select Glass.") from exc
        raise ValueError("Capture did not finish. Check the scanner and try again.") from exc
    finally:
        # On a failed pass, discard only files from that pass.
        with GUARD:
            live = load()
            retained = set(live["pages"] + live["fronts"])
            delete_pages([p.stem for p in STATE.glob(f"{token}-*.tiff") if p.stem not in retained])


def add_photo(data, coder, contrast):
    page = f"{secrets.token_hex(6)}-0001"
    original = path_for(page, ".upload")
    thumbnail = path_for(page, ".jpg")
    scanned = path_for(page, ".tiff")
    original.write_bytes(data)
    try:
        # Force a raster input decoder and bound image processing resources.
        run([MAGICK, "-limit", "memory", "256MiB", "-limit", "map", "512MiB",
             "-limit", "disk", "768MiB", f"{coder}:{original}", "-auto-orient",
             "-background", "white", "-alpha", "remove", "-alpha", "off",
             "-type", "TrueColor", "-depth", "8", "-units", "PixelsPerInch",
             "-density", "300", "-compress", "lzw", str(scanned)], timeout=45)
        orient_page(scanned)
        if contrast:
            enhance_text(scanned)
        run([MAGICK, str(scanned), "-thumbnail", "220x300", str(thumbnail)], timeout=20)
        with GUARD:
            state = load()
            state["pages"].append(page)
            save(state)
        return "Added a receipt photo as a separate page."
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        delete_pages([page])
        raise ValueError("This photo could not be opened. Try a JPEG or PNG.") from exc
    finally:
        original.unlink(missing_ok=True)


def capture_glass_receipt():
    with GUARD:
        state = load()
        bundle = state["glass_pending"]
    capture("Flatbed", False, bundle["dpi"], bundle["contrast"],
            short_receipts=bundle.get("short_receipts", False))
    with GUARD:
        state = load()
        state.pop("glass_pending", None)
        save(state)
    if bundle["send"]:
        return queue_pdf()
    return "Feeder pages and glass receipt are in the same draft."


def scan_or_bundle(source, duplex, dpi, contrast, bundle, auto_send, short_receipts):
    with GUARD:
        state = load()
        pending_glass = bool(state.get("glass_pending"))
        first_pass = not state["fronts"]
    if pending_glass:
        return capture_glass_receipt()
    if bundle and first_pass and source != "ADF":
        raise ValueError("Choose Feeder for a feeder and glass batch.")
    if source == "Flatbed" and short_receipts:
        duplex = False
    result = capture(source, duplex, dpi, contrast, short_receipts)
    with GUARD:
        state = load()
        had_bundle = state.get("bundle_after_backs")
        if first_pass and bundle:
            state["bundle_after_backs"] = {
                "dpi": dpi, "contrast": contrast, "send": auto_send,
                "short_receipts": short_receipts,
            }
            had_bundle = state["bundle_after_backs"]
        if state["fronts"]:
            save(state)
            return result
        if had_bundle:
            state["glass_pending"] = state.pop("bundle_after_backs")
            save(state)
    return capture_glass_receipt() if had_bundle else result


def queue_pdf():
    with GUARD:
        state = load()
        if state["fronts"]:
            raise ValueError("Scan the backs before sending this PDF.")
        if state.get("glass_pending"):
            raise ValueError("Scan the receipt on the glass before sending.")
        pages = state["pages"]
        if not pages:
            raise ValueError("Scan at least one page before sending.")
        if not state.get("queue"):
            name = f"scan_{time.strftime('%Y-%m-%d_%H%M%S')}_paperless_web_{secrets.token_hex(6)}.pdf"
            combined = STATE / ".combine.tiff"
            prepared = STATE / name
            try:
                run(["tiffcp", "-c", "lzw", *(str(path_for(p, ".tiff")) for p in pages), str(combined)])
                run(["tiff2pdf", "-j", "-q", "93", "-o", str(prepared), str(combined)])
                info = run(["pdfinfo", str(prepared)]).stdout
                if not re.search(rf"^Pages:\s+{len(pages)}\s*$", info, re.M):
                    raise ValueError("The PDF page count did not match the preview. The draft is still saved.")
            finally:
                combined.unlink(missing_ok=True)
            state["queue"] = name
            save(state)
        name = state["queue"]
        prepared = STATE / name
        if prepared.exists():
            try:
                prepared.replace(CONSUME / name)
            except OSError as exc:
                raise ValueError("Could not write to the output folder. The PDF is saved; check the folder and retry.") from exc
        save({"pages": [], "fronts": []})
        removed = state.get("removed")
        delete_pages(pages + ([removed["page"]] if removed else []))
        count = f"{len(pages)} {'page' if len(pages) == 1 else 'pages'}"
        return f"Queued one PDF with {count} for Paperless." if CONSUME != SPOOL else f"Saved PDF · {count}."


def job(action):
    global BUSY, MESSAGE
    try:
        result = action()
    except Exception as exc:
        print(f"Capture action failed: {type(exc).__name__}", flush=True)
        result = str(exc) if isinstance(exc, ValueError) else "The operation failed. Your saved pages are still here."
    with GUARD:
        MESSAGE = result
        BUSY = False


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        return  # Do not log the private entry URL.

    def send(self, code, body=b"", content_type="application/json"):
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'self'; frame-ancestors 'none'; base-uri 'none'")
        self.end_headers()
        self.wfile.write(body)

    def json(self, code, value):
        self.send(code, json.dumps(value).encode())

    def route(self):
        if self.headers.get("Host") != f"{BIND}:{PORT}":
            return None
        parts = self.path.partition("?")[0].split("/", 2)
        if len(parts) != 3 or not hmac.compare_digest(parts[1], TOKEN):
            return None
        return parts[2]

    def do_GET(self):
        route = self.route()
        files = {
            "": ("index.html", "text/html; charset=utf-8"),
            "style.css": ("style.css", "text/css; charset=utf-8"),
            "app.js": ("app.js", "text/javascript; charset=utf-8"),
        }
        if route in files:
            name, content_type = files[route]
            return self.send(200, (APP / name).read_bytes(), content_type)
        if route == "state":
            with GUARD:
                return self.json(200, {**load(), "busy": BUSY, "message": MESSAGE,
                                       "scanner_configured": bool(DEVICE), "paperless_output": CONSUME != SPOOL})
        if route and route.startswith("page/") and PAGE.fullmatch(page := route[5:]):
            with GUARD:
                state = load()
                if page in state["pages"] + state["fronts"]:
                    return self.send(200, path_for(page, ".jpg").read_bytes(), "image/jpeg")
        if route and route.startswith("detail/") and PAGE.fullmatch(page := route[7:]):
            with GUARD:
                state = load()
                if page in state["pages"] + state["fronts"]:
                    try:
                        preview = subprocess.run(
                            [MAGICK, str(path_for(page, ".tiff")),
                             "-thumbnail", "1200x1600>", "-quality", "88", "jpeg:-"],
                            capture_output=True, timeout=20, check=True,
                        ).stdout
                    except subprocess.SubprocessError:
                        return self.send(503)
                    return self.send(200, preview, "image/jpeg")
        self.send(404)

    def do_POST(self):
        global BUSY, MESSAGE
        route = self.route()
        if route not in {"scan", "send", "undo", "photo", "remove", "restore", "rotate"}:
            return self.send(404)
        if self.headers.get("Origin") != ORIGIN:
            return self.send(403)
        if route == "photo":
            return self.photo()
        if self.headers.get("Content-Type") != "application/json":
            return self.send(403)
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 2048:
                raise ValueError()
            data = json.loads(self.rfile.read(length))
            if not isinstance(data, dict):
                raise ValueError()
            source, dpi, duplex = data.get("source"), data.get("dpi"), data.get("duplex")
            contrast = data.get("contrast", False)
            if type(contrast) is not bool:
                raise ValueError()
            bundle, auto_send = data.get("bundle", False), data.get("auto_send", False)
            short_receipts = data.get("short_receipts", False)
            if any(type(flag) is not bool for flag in (bundle, auto_send, short_receipts)):
                raise ValueError()
            if route == "scan" and (source not in {"ADF", "Flatbed"} or dpi not in {300, 600} or type(duplex) is not bool):
                raise ValueError()
        except (ValueError, TypeError):
            return self.send(400)
        if route == "scan" and not DEVICE:
            return self.json(409, {"error": "Set SCAN_CONSOLE_DEVICE to enable scanning."})
        with GUARD:
            if BUSY:
                return self.json(409, {"error": "A scan or send is already running."})
            if route == "rotate":
                state = load()
                page = data.get("page")
                if state.get("queue"):
                    return self.json(409, {"error": "Finish the pending send before rotating pages."})
                if not isinstance(page, str) or not PAGE.fullmatch(page) or page not in state["pages"] + state["fronts"]:
                    return self.json(404, {"error": "That page is no longer in the draft."})
                BUSY = True
                MESSAGE = "Rotating page…"
                threading.Thread(target=job, args=(lambda: rotate_draft_page(page),), daemon=True).start()
                return self.json(202, {"ok": True})
            if route in {"remove", "restore"}:
                state = load()
                if state.get("queue") or state["fronts"]:
                    return self.json(409, {"error": "Finish the current pass before editing pages."})
                if route == "restore":
                    removed = state.pop("removed", None)
                    if removed is None:
                        return self.json(409, {"error": "There is no removed page to restore."})
                    state["pages"].insert(min(removed["index"], len(state["pages"])), removed["page"])
                    save(state)
                    MESSAGE = "Page restored."
                else:
                    page = data.get("page")
                    if not isinstance(page, str) or not PAGE.fullmatch(page) or page not in state["pages"]:
                        return self.json(404, {"error": "That page is no longer in the draft."})
                    previous = state.get("removed")
                    index = state["pages"].index(page)
                    state["pages"].remove(page)
                    state["removed"] = {"page": page, "index": index}
                    save(state)
                    if previous:
                        delete_pages([previous["page"]])
                    MESSAGE = f"Page {index + 1} removed. You can undo that."
                return self.json(200, {"ok": True})
            if route == "undo":
                state = load()
                if state.get("queue"):
                    return self.json(409, {"error": "Finish the pending send before removing pages."})
                if state.pop("glass_pending", None):
                    save(state)
                    MESSAGE = "Kept the feeder pages. Add the receipt separately."
                    return self.json(200, {"ok": True})
                removed = state["fronts"] or state["pages"][-1:]
                state["pages"] = [p for p in state["pages"] if p not in removed]
                state["fronts"] = []
                state.pop("bundle_after_backs", None)
                save(state)
                delete_pages(removed)
                MESSAGE = "Removed from this draft."
                return self.json(200, {"ok": True})
            BUSY = True
            MESSAGE = "Scanning…" if route == "scan" else "Putting the PDF in the Paperless queue…"
        if route == "scan":
            action = lambda: scan_or_bundle(
                source, duplex, dpi, contrast, bundle, auto_send, short_receipts
            )
        else:
            action = queue_pdf
        threading.Thread(target=job, args=(action,), daemon=True).start()
        self.json(202, {"ok": True})


    def photo(self):
        global BUSY, MESSAGE
        coders = {"image/jpeg": "JPEG", "image/png": "PNG", "image/webp": "WEBP",
                  "image/heic": "HEIC", "image/heif": "HEIC"}
        coder = coders.get(self.headers.get("Content-Type"))
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        if not coder or not 0 < length <= 25 * 1024 * 1024:
            return self.json(400, {"error": "Choose a JPEG, PNG, WebP or HEIC photo up to 25 MB."})
        with GUARD:
            state = load()
            if BUSY or state["fronts"] or state.get("queue"):
                return self.json(409, {"error": "Finish the current capture before adding a receipt photo."})
            BUSY = True
            MESSAGE = "Adding receipt photo…"
        self.connection.settimeout(35)
        try:
            content = self.rfile.read(length)
            if len(content) != length:
                raise ValueError("Upload ended before the photo arrived.")
        except (OSError, ValueError):
            with GUARD:
                BUSY = False
                MESSAGE = "The upload stopped. Try adding the photo again."
            return self.send(400)
        contrast = self.headers.get("X-Text-Contrast", "0") == "1"
        threading.Thread(target=job, args=(lambda: add_photo(content, coder, contrast),), daemon=True).start()
        self.json(202, {"ok": True})


def main():
    global TOKEN
    os.umask(0o077)
    if BIND in {"0.0.0.0", "::"}:
        raise SystemExit("Set SCAN_CONSOLE_BIND to the server's actual IPv4 address.")
    if EPSON_NATIVE:
        origin = urlsplit(DEVICE.removeprefix("escl:"))
        if not DEVICE.startswith("escl:") or origin.scheme not in {"http", "https"} or not origin.netloc:
            raise SystemExit("Epson native mode requires an escl:http(s)://HOST:PORT device.")
    required = [MAGICK, "tiffcp", "tiff2pdf", "pdfinfo", "tesseract"]
    if DEVICE:
        required.append("scanimage")
    if EPSON_NATIVE:
        required.extend(["curl", "pdftoppm"])
    missing = [command for command in required if which(command) is None]
    if missing:
        raise SystemExit("Missing commands: " + ", ".join(missing))
    STATE.mkdir(parents=True, exist_ok=True)
    if not CONSUME.is_dir() or CONSUME.stat().st_dev != STATE.stat().st_dev:
        raise SystemExit("The output folder must exist on the same filesystem as SCAN_CONSOLE_SPOOL.")
    with (STATE / "server.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit("Another instance is already using this spool.") from None
        secret_path = STATE / "access-token"
        if not secret_path.exists():
            secret_path.write_text(secrets.token_urlsafe(24), encoding="ascii")
        TOKEN = secret_path.read_text(encoding="ascii").strip()
        with ThreadingHTTPServer((BIND, PORT), Handler) as server:
            print(f"Open this private URL: {ORIGIN}/{TOKEN}/", flush=True)
            print(f"PDF output: {CONSUME}", flush=True)
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                pass


if __name__ == "__main__":
    main()
