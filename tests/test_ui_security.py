import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from usagi_launcher.ui.main_window import _html_text


class HtmlTextSafetyTests(unittest.TestCase):
    def test_escapes_html_markup_and_attribute_quotes(self):
        value = '" onmouseover="alert(1)"><img src=x>&'
        self.assertEqual(
            _html_text(value),
            '&quot; onmouseover=&quot;alert(1)&quot;&gt;&lt;img src=x&gt;&amp;',
        )

    def test_converts_non_string_values_safely(self):
        self.assertEqual(_html_text(123), "123")


if __name__ == "__main__":
    unittest.main()
