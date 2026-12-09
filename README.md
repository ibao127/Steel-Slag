# Woo email reader

Pulls the emails out of scanned Woo-release PDFs ("Documenten bij besluit op Woo-verzoek …") and saves them as a plain text file. Each yellow redaction box becomes a marker with its Woo ground, e.g. `[REDACTED 5.1.2e]@minienw.nl`.

Everything runs on GitHub, so you don't install anything.

---

## One-time setup (about 3 minutes)

1. Sign in at [github.com](https://github.com) and click **+** (top right) → **New repository**. Give it a name (e.g. `woo-email-reader`) and click **Create repository**.
2. On the empty repository page, click **uploading an existing file**.
3. Unzip `woo-email-reader.zip` on your computer, open the `woo-email-reader` folder, select **everything inside it** and drag it into the browser window.
   - The `.github` folder is hidden by default. On a Mac press `Cmd + Shift + .` in Finder to show it. On Windows: File Explorer → View → Show → Hidden items. **It must be uploaded**, because it holds the automation.
4. Click **Commit changes**.
5. Open the **Actions** tab. If GitHub asks, click **I understand my workflows, go ahead and enable them**.

## Reading a PDF: paste a link (best for big files)

1. On the Woo publication page (e.g. rijksoverheid.nl), right-click the PDF's download link → **Copy link address**.
2. In your repository: **Actions** → **Extract emails** (left side) → **Run workflow** (right side).
3. Paste the link, click the green **Run workflow** button.
4. Wait about 5 minutes. When the run shows a green tick, the text file is in the **output** folder of the repository. Click it to read it, or use the download button (↓) to save it.

Example link (the staalslakken release of 3 December 2024):

```
https://open.overheid.nl/documenten/25e26693-a306-4fca-a2d2-a499b0eb02ce/file
```

## Reading a PDF: upload it (files up to 25 MB)

Open the **pdfs** folder → **Add file** → **Upload files** → drop the PDF → **Commit changes**. The workflow starts by itself, and the result appears in **output** a few minutes later. Bigger files: use the link method above (the GitHub website won't accept uploads over 25 MB).

---

## What you get

`output/<pdf name>_emails.txt`: every email document in the PDF, in order. Each starts with a header giving its document number and PDF pages, so you can check anything against the original. Reports, presentations, letters and other attachments are left out.

Tick **Also make a spreadsheet** when running the workflow to also get a `.csv` with one row per message (from, to, cc, date, subject, body).

## How it works

- Pages are grouped into documents by the number stamped in each page's bottom-right corner. A document counts as an email when it starts with a header (To/From/Sent/Subject or Van/Aan/Verzonden/Onderwerp).
- Each yellow redaction box is found by colour, its Woo code is read separately, and the box is blanked before the page is read with Tesseract OCR (Dutch + English).
- Recurring OCR slips are fixed automatically: "@" read as "D" next to a redaction, bullets read as "e", "lenW" for IenW, and so on.
- **Hand corrections:** for spots no OCR can read reliably (faint grey or tiny text, text half under a redaction box), the `corrections` folder can hold a list of fixes for a specific PDF, each checked against the page image. They're matched by the PDF's fingerprint, so they apply whatever the file is called. The staalslakken PDF has 15.

## Limits

- It's OCR from a scan. The text is proofread for this PDF, but for new PDFs expect occasional misread characters. Check quotes against the PDF page numbers given in each header.
- The original emails' own typos are kept as written (e.g. "Touw rapport", "milieuhygiensche").
- Detection relies on the standard yellow redaction boxes. Releases redacted with black bars would need `find_boxes()` adjusted.

## Running it on your own computer instead (optional)

Install Python 3.9+ and Tesseract with Dutch (Windows: the [UB Mannheim installer](https://github.com/UB-Mannheim/tesseract/wiki), tick *Dutch*; Mac: `brew install tesseract tesseract-lang`), then:

```
pip install -r requirements.txt
python woo_email_reader.py my.pdf --out output
python woo_email_reader.py "https://open.overheid.nl/documenten/.../file" --out output
```

Options: `--csv` (spreadsheet), `--pages 39-42,47` (only these pages), `--all-pages`, `--skip-done`, `--tesseract PATH`.
