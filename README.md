# Paperless Scan Console

A touch-friendly web console for turning loose sheets, receipts, and phone photos into one PDF for [Paperless-ngx](https://docs.paperless-ngx.com/). Run it on a Linux computer connected to your scanner, then open it on a tablet beside the printer.

![Tablet scan controls and a three-page draft with a sample invoice and receipt](docs/images/tablet.png)

## Scan a document

| What you have | What to tap |
| --- | --- |
| A stack of loose sheets | **Feeder**. All pages from one pass go into the current draft. |
| Sheets and a small receipt | **Feeder + short receipts**. Put the receipt on the glass before starting. |
| Small loose receipts | **Short receipts**. Use the 21 × 11 cm strip from the glass’s marked corner. Two receipts can go side by side if they fit. |
| A long receipt, a bound page, or receipts outside the strip | **Full glass**. |
| A page or receipt on your phone | **Add photo**. It goes into the same draft as the scanned pages. |

On the Epson WF-2750, the short strip took about 12 seconds at 300 dpi. A full-glass pass took about 25 seconds. Check the preview for clipped edges before sending. With two receipts on the glass, a single pass keeps both on one PDF page. Make two passes if you want separate pages.

Scans default to 300 dpi in color. **Both sides** guides you through a manual second pass and puts each back after its front. The console tries to orient pages automatically, and the preview lets you rotate by 90°, remove a page, or undo a removal before sending. Use **Auto-send bundles** to send as soon as the feeder and glass passes finish.

<p align="center">
  <img src="docs/images/phone-preview.png" width="360" alt="Phone preview of a sample receipt with a Rotate 90° control">
</p>

## Set up

### Install dependencies

You need Linux, Python 3.9 or later, SANE for scanner capture, ImageMagick, Poppler, LibTIFF tools, and Tesseract with English and orientation data. The Python server uses the standard library.

On Arch Linux:

```sh
sudo pacman -S python sane imagemagick poppler libtiff tesseract tesseract-data-eng tesseract-data-osd curl
```

On other distributions, install the packages that provide `scanimage`, `magick` or `convert`, `pdfinfo`, `pdftoppm`, `tiffcp`, `tiff2pdf`, `tesseract`, and `curl`. HEIC photos require an ImageMagick build with HEIC support.

### Run locally

```sh
git clone https://github.com/IMBeniamin/paperless-scan-console.git
cd paperless-scan-console
python3 server.py
```

Open the private URL printed by the server, including its trailing slash. This setup lets you try **Add photo** and saves the exported PDF in `~/.local/share/paperless-scan-console/`.

### Connect the scanner and Paperless

1. Run `scanimage -L` on the computer running the console. Copy the device name. The SANE compatibility path expects source names `ADF` and `Flatbed`, and mode `Color`. Check with `scanimage -d 'DEVICE' --help` if your scanner differs.
2. Locate the Paperless consume folder on the host. For Docker, use the host side of the volume mounted as the consume directory. The folder must already exist and be on the same filesystem as the spool so the console can move each completed PDF into it atomically. Run the console as a user that can write there and whose PDF files Paperless can read. The console creates private files by default, so use the same UID for both services or grant access explicitly. [Paperless-ngx setup](https://docs.paperless-ngx.com/setup/)
3. Substitute your scanner name, the **computer’s** LAN IP, and your folder paths. Restart with the new settings.

```sh
SCAN_CONSOLE_DEVICE='escl:https://192.0.2.20:443' \
SCAN_CONSOLE_BIND='192.0.2.10' \
SCAN_CONSOLE_SPOOL='/srv/paperless/scan-spool' \
SCAN_CONSOLE_CONSUME_DIR='/srv/paperless/consume' \
python3 server.py
```

Open the printed URL on the tablet while it’s on the same trusted network. Keep the token URL private. The console serves HTTP and shares a single draft among browsers using the URL. Keep the port local to your trusted LAN. If the tablet can’t connect, check the bind IP and whether the computer’s firewall permits the configured port from the tablet.

**Epson WF-2750:** If SANE returns only one page from a multi-sheet feeder pass, add `SCAN_CONSOLE_EPSON_NATIVE=1` to the launch command. Use the SANE device in the form `escl:http(s)://HOST:PORT`. This mode downloads the scanner’s complete PDF directly, then closes the Epson’s scan job so the feeder is ready for the next stack. HTTPS in this mode accepts the scanner’s self-signed certificate. The flatbed still uses SANE. Other models may need different source names or scan geometry.

| Variable | Default |
| --- | --- |
| `SCAN_CONSOLE_BIND` | `127.0.0.1` |
| `SCAN_CONSOLE_PORT` | `8765` |
| `SCAN_CONSOLE_DEVICE` | Unset, photo mode |
| `SCAN_CONSOLE_SPOOL` | `~/.local/share/paperless-scan-console` |
| `SCAN_CONSOLE_CONSUME_DIR` | Spool root, for local PDF export |
| `SCAN_CONSOLE_EPSON_NATIVE` | `0` |

### Check a send

**Queued** means the finished PDF reached the consume folder. Paperless performs OCR, date detection, and indexing separately. Check Paperless’s task list if a document doesn’t appear. If the consume directory is a network mount, see the [consumer polling settings](https://docs.paperless-ngx.com/configuration/#document-consumption).

## License

[MIT](LICENSE)
