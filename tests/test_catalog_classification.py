import unittest

from bs4 import BeautifulSoup

from scripts.scrape_superpsx_full_catalog import extract_visible_links, kind, link_context


class CatalogClassificationTests(unittest.TestCase):
    def test_explicit_update_terms(self):
        for label in ("Update 1.07", "Patch 1.12", "Actualización 1.05", "Parche del juego"):
            with self.subTest(label=label):
                self.assertEqual(kind(label), "update")

    def test_explicit_dlc_terms(self):
        for label in ("DLC", "Add-on pack", "Season Pass", "Character Pass", "Expansion Pack", "Contenido descargable"):
            with self.subTest(label=label):
                self.assertEqual(kind(label), "dlc")

    def test_game_version_is_not_misclassified(self):
        self.assertEqual(kind("EA Sports FC 27 v1.07"), "game")
        self.assertEqual(kind("God of War CUSA07410"), "game")

    def test_nearby_sibling_label_is_used_as_context(self):
        soup = BeautifulSoup(
            "<main><div><strong>Game Updates</strong><p><a href='/mirror'>Mocha</a></p></div>"
            "<div><strong>Additional DLC</strong><p><a href='/dlc'>Mocha</a></p></div></main>",
            "html.parser",
        )
        links = soup.find_all("a")
        update_context, _, _ = link_context(links[0], soup.main, "https://example.test/game/")
        dlc_context, _, _ = link_context(links[1], soup.main, "https://example.test/game/")
        self.assertEqual(kind(update_context), "update")
        self.assertEqual(kind(dlc_context), "dlc")

    def test_explicit_mocha_anchors_are_captured_verbatim_from_entire_document(self):
        html = """
        <html><body>
          <main><article><p>Game page</p></article></main>
          <footer>
            <a href="https://mocha.my/share/UmHycYUk3eNLsbpMur7s4Q39hH5c1DCW"
               class="spsx-btn spsx-host" data-host="mocha">Mocha</a>
            <a href="https://mocha.my/share/AnotherExactShareId"
               class="spsx-btn spsx-host" data-host="mocha"><span>Mocha</span></a>
          </footer>
        </body></html>
        """
        soup = BeautifulSoup(html, "html.parser")
        links = extract_visible_links(
            soup, "https://www.superpsx.com/example/",
            {"name": "Example Game", "url": "https://www.superpsx.com/example/"},
            None, {}, set()
        )
        mocha_urls = [item["url"] for item in links if item["host_family"] == "mocha"]
        self.assertEqual(mocha_urls, [
            "https://mocha.my/share/UmHycYUk3eNLsbpMur7s4Q39hH5c1DCW",
            "https://mocha.my/share/AnotherExactShareId",
        ])

    def test_section_heading_is_used_as_context(self):
        soup = BeautifulSoup(
            "<main><h2>Updates</h2><p><a href='/files/update-1.10'>Mocha mirror</a></p>"
            "<h2>DLC</h2><p><a href='/files/season-pass'>Mocha mirror</a></p></main>",
            "html.parser",
        )
        links = soup.find_all("a")
        update_context, _, update_heading = link_context(links[0], soup.main, "https://example.test/game/")
        dlc_context, _, dlc_heading = link_context(links[1], soup.main, "https://example.test/game/")
        self.assertEqual(kind(update_context), "update")
        self.assertEqual(update_heading, "Updates")
        self.assertEqual(kind(dlc_context), "dlc")
        self.assertEqual(dlc_heading, "DLC")


if __name__ == "__main__":
    unittest.main()
