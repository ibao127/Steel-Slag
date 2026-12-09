Optional hand corrections, applied after OCR.

One `.json` file per PDF. It is matched to the PDF by its SHA-256 fingerprint (`pdf_sha256`), so it works whatever the file is called.
The `corrections` list holds `{"find": "...", "replace": "...", "note": "..."}` entries; each `find` text is replaced in the output.
Use this for spots the OCR can't read (faint or tiny text, text half-covered by a redaction box),
after checking them against the PDF.
