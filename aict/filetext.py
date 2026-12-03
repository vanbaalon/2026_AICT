"""What an agent should be told about a file it received: where it is, and its text when that can be read cheaply.

Text files (.md .tex .txt .py .wl .json .csv .bib …) are quoted in the message itself (the first part, with the total
length). PDFs get their text extracted next to them (`NAME.pdf.txt`, with `pdftotext` when installed) and quoted;
Claude Code can also open the PDF itself (Read tool, `pages`). Notebooks (.ipynb, Wolfbook .wb) and Word files
(.docx) are turned into plain text the same way. Pictures: the agent is told to open them (it cannot see them otherwise).
"""
import json, os, re, shutil, subprocess, zipfile

TEXT_EXT = {".md", ".markdown", ".txt", ".tex", ".bib", ".py", ".wl", ".wls", ".m", ".nb", ".json", ".csv", ".tsv",
            ".yaml", ".yml", ".toml", ".log", ".cpp", ".hpp", ".c", ".h", ".jl", ".rs", ".sh", ".html", ".xml", ".rst"}
IMAGE_EXT = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"}
QUOTE = 6000


def extract(path):
    """(text, how) for a file whose content can be read as text, else (None, None)."""
    ext = os.path.splitext(path)[1].lower()
    try:
        if ext in TEXT_EXT:
            with open(path, encoding="utf-8", errors="replace") as f:
                return f.read(400000), "text"
        if ext == ".pdf":
            if shutil.which("pdftotext"):
                r = subprocess.run(["pdftotext", "-layout", path, "-"], capture_output=True, timeout=120)
                if r.returncode == 0 and r.stdout.strip():
                    return r.stdout.decode("utf-8", errors="replace"), "pdf"
            return None, None
        if ext in (".ipynb", ".wb"):
            with open(path, encoding="utf-8") as f:
                nb = json.load(f)
            out = []
            for c in nb.get("cells", []):
                src = c.get("source") if "source" in c else c.get("value", "")
                src = "".join(src) if isinstance(src, list) else (src or "")
                kind = c.get("cell_type") or ("markdown" if c.get("kind") == 1 else "code")
                out.append(src if kind == "markdown" else f"```\n{src}\n```")
            return "\n\n".join(out), "notebook"
        if ext == ".docx":
            with zipfile.ZipFile(path) as z:
                xml = z.read("word/document.xml").decode("utf-8", errors="replace")
            xml = re.sub(r"</w:p>", "\n", xml)
            return re.sub(r"<[^>]+>", "", xml), "docx"
    except (OSError, ValueError, KeyError, zipfile.BadZipFile, subprocess.SubprocessError):
        pass
    return None, None


def note(path, who="someone", quote=QUOTE):
    """The lines added to an agent's message about one received file."""
    ext = os.path.splitext(path)[1].lower()
    if ext in IMAGE_EXT:
        return f"📎 {who} sent a picture, saved at: {path}\n   Open this file to look at it."
    text, how = extract(path)
    lines = [f"📎 {who} sent a file, saved at: {path}"]
    if text is None:
        if ext == ".pdf":
            lines.append("   It is a PDF: open it (Claude Code's Read tool reads PDFs; give `pages` for long ones).")
        else:
            lines.append("   Open this file to read it.")
        return "\n".join(lines)
    if how in ("pdf", "notebook", "docx"):
        side = path + ".txt"
        try:
            with open(side, "w", encoding="utf-8") as f:
                f.write(text)
            lines.append(f"   Its text: {side}" + ("  (the PDF itself has the figures and formulas as typeset)" if how == "pdf" else ""))
        except OSError:
            pass
    body = text.strip()
    cut = len(body) > quote
    lines.append(f"   Content{' (first ' + str(quote) + ' of ' + str(len(body)) + ' characters; read the file for the rest)' if cut else ''}:")
    lines.append("~~~~\n" + body[:quote] + ("\n…" if cut else "") + "\n~~~~")
    return "\n".join(lines)
