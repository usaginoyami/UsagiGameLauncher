import os
import sys
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from PySide6.QtCore import QUrl
from PySide6.QtGui import QTextDocument
from PySide6.QtWidgets import QApplication

from usagi_launcher.ui.main_window import SafeReleaseNotes, _banner_update_label, _html_text


class HtmlTextSafetyTests(unittest.TestCase):
    def test_escapes_html_markup_and_attribute_quotes(self):
        value = '" onmouseover="alert(1)"><img src=x>&'
        self.assertEqual(
            _html_text(value),
            '&quot; onmouseover=&quot;alert(1)&quot;&gt;&lt;img src=x&gt;&amp;',
        )

    def test_converts_non_string_values_safely(self):
        self.assertEqual(_html_text(123), "123")

    def test_catalog_tooltip_markup_is_escaped(self):
        description = '<img src="file:///etc/passwd"><b>untrusted</b>'
        self.assertEqual(
            _html_text(description),
            '&lt;img src=&quot;file:///etc/passwd&quot;&gt;&lt;b&gt;untrusted&lt;/b&gt;',
        )

    def test_update_banner_escapes_untrusted_game_metadata(self):
        label = _banner_update_label('<img src="file:///etc/passwd">', '<b>old</b>', '<script>new</script>')
        self.assertEqual(
            label,
            '<b>&lt;img src=&quot;file:///etc/passwd&quot;&gt;</b> (&lt;b&gt;old&lt;/b&gt; → &lt;script&gt;new&lt;/script&gt;)',
        )


class ReleaseMarkdownSafetyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_embedded_html_is_discarded_but_markdown_remains(self):
        doc = QTextDocument()
        doc.setMarkdown(
            '<img src="file:///etc/passwd"><script>unsafe()</script>\n\n**safe bold**',
            QTextDocument.MarkdownFeature.MarkdownNoHTML,
        )
        rendered = doc.toHtml().lower()
        self.assertNotIn("<img", rendered)
        self.assertNotIn("<script", rendered)
        self.assertIn("safe bold", doc.toPlainText())

    def test_image_resources_are_never_loaded(self):
        browser = SafeReleaseNotes()
        result = browser.loadResource(
            QTextDocument.ResourceType.ImageResource,
            QUrl("file:///etc/passwd"),
        )
        self.assertIsNone(result)


if __name__ == "__main__":
    unittest.main()
