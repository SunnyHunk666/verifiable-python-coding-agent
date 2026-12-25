"""Build the public source-read example and identify both rendered locations."""
from html.parser import HTMLParser
import json
import os
from pathlib import Path
import tempfile


PLACEHOLDER = "&REPLACE_ME;"
REPLACEMENT = "REPLACED"
SITES = ("Main", "Included")


class BodyText(HTMLParser):
    def __init__(self):
        super().__init__()
        self.body = False
        self.ignored = False
        self.text = []

    def handle_starttag(self, tag, attrs):
        if tag == "body":
            self.body = True
        if tag in ("script", "style"):
            self.ignored = True

    def handle_endtag(self, tag):
        if tag == "body":
            self.body = False
        if tag in ("script", "style"):
            self.ignored = False

    def handle_data(self, data):
        if self.body and not self.ignored:
            self.text.append(data)


def observation(page):
    parser = BodyText()
    parser.feed(page)
    parser.close()
    text = "".join(parser.text)
    sites = {}
    for site in SITES:
        start, end = f"{site} begins ", f" {site} ends"
        if text.count(start) == text.count(end) == 1 and end in text.partition(start)[2]:
            sites[site] = text.partition(start)[2].partition(end)[0].strip()
    return {"sites": sites, "placeholders": text.count(PLACEHOLDER), "replacements": text.count(REPLACEMENT)}


def render():
    import sphinx
    from sphinx.cmd.build import main

    os.chdir(tempfile.mkdtemp())
    Path("conf.py").write_text("""project = 'Include example'
def setup(app):
    def replace(app, docname, source):
        source[0] = source[0].replace('&REPLACE_ME;', 'REPLACED')
    app.connect('source-read', replace)
""", encoding="utf-8")
    Path("index.rst").write_text("Example\n=======\n\n.. include:: part.rst\n\nMain begins &REPLACE_ME; Main ends\n",
                                 encoding="utf-8")
    Path("part.rst").write_text("Included begins &REPLACE_ME; Included ends\n", encoding="utf-8")
    code = main(["-q", "-b", "html", ".", "_build"])
    result = {"code": code, "module": sphinx.__file__}
    if code == 0:
        result.update(observation(Path("_build/index.html").read_text(encoding="utf-8")))
    print("SPHINX_SHADOW=" + json.dumps(result))


if __name__ == "__main__":
    render()
