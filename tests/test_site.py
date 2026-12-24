"""项目网站（site/）的静态检查：引用有效、版本号与代码一致。"""
import re
import unittest
from html.parser import HTMLParser
from pathlib import Path

from open_ai_coworker import __version__

ROOT = Path(__file__).resolve().parent.parent
SITE = ROOT / "site"
REPO_FILE = re.compile(
    r"https://github\.com/zhanglunet/open-ai-coworker/(?:blob|tree)/main/([^#]+)"
)


class _Page(HTMLParser):
    def __init__(self, path: Path):
        super().__init__()
        self.refs: list[str] = []
        self.ids: set[str] = set()
        self.inline: list[str] = []
        self.feed(path.read_text(encoding="utf-8"))

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        self.refs += [attrs[key] for key in ("href", "src") if attrs.get(key)]
        if attrs.get("id"):
            self.ids.add(attrs["id"])
        if tag == "style" or "style" in attrs or (tag == "script" and "src" not in attrs):
            self.inline.append(tag)


class SiteTest(unittest.TestCase):
    def setUp(self):
        self.pages = {path.name: _Page(path) for path in SITE.glob("*.html")}

    def test_references_exist(self):
        self.assertIn("index.html", self.pages)
        for name, page in self.pages.items():
            for ref in page.refs:
                with self.subTest(page=name, ref=ref):
                    if ref.startswith("#"):
                        self.assertIn(ref[1:], page.ids)
                    elif ref.startswith("/"):
                        self.assertTrue((SITE / (ref[1:] or "index.html")).is_file())
                    elif match := REPO_FILE.fullmatch(ref):
                        self.assertTrue((ROOT / match.group(1)).exists())
                    else:
                        self.assertTrue(ref.startswith("https://"))

    def test_no_inline_code_blocked_by_csp(self):
        for name, page in self.pages.items():
            self.assertEqual(page.inline, [], name)

    def test_version_matches_package(self):
        text = (SITE / "index.html").read_text(encoding="utf-8")
        self.assertEqual(set(re.findall(r"v(\d+\.\d+\.\d+)", text)), {__version__})


if __name__ == "__main__":
    unittest.main()
