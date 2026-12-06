from __future__ import annotations

import unittest
from types import SimpleNamespace

import _support  # noqa: F401

from commodities.news.tagging import Tagger, tag, tag_labels


class CommodityTaggingTests(unittest.TestCase):
    def test_four_instruments(self) -> None:
        self.assertIn("gold", tag("Gold prices rise").commodities)
        self.assertIn("silver", tag("Silver ETF demand improves").commodities)
        self.assertIn("copper", tag("LME copper stocks fall").commodities)
        self.assertIn("crude", tag("Brent crude climbs").commodities)

    def test_goldman_is_not_gold(self) -> None:
        result = tag("Goldman Sachs warns of an oil glut")
        self.assertNotIn("gold", result.commodities)
        self.assertIn("crude", result.commodities)

    def test_palm_and_olive_oil_are_not_crude(self) -> None:
        self.assertNotIn("crude", tag("Palm oil exports rise").commodities)
        self.assertNotIn("crude", tag("Olive oil prices hit a record").commodities)
        self.assertNotIn("crude", tag("Edible oil demand weakens").commodities)
        self.assertIn("crude", tag("Palm oil and crude oil diverge").commodities)

    def test_build_alone_is_not_inventories(self) -> None:
        self.assertNotIn("inventories", tag("The race to build the first fusion plant").themes)
        result = tag("US crude build surprises the market")
        self.assertIn("inventories", result.themes)
        self.assertIn("crude", result.commodities)

    def test_draw_phrase_is_not_inventories(self) -> None:
        self.assertNotIn("inventories", tag("Investors draw attention to the Fed").themes)
        self.assertIn("inventories", tag("Crude stocks draw more than expected").themes)

    def test_tungsten_refinery_is_not_crude(self) -> None:
        self.assertNotIn("crude", tag("Tungsten refinery starts production").commodities)
        self.assertIn("crude", tag("Crude oil refinery runs rise").commodities)


class ThemeTaggingTests(unittest.TestCase):
    def test_expected_themes(self) -> None:
        result = tag(
            "Gold slips as the dollar rises before the Fed decision; "
            "OPEC+ meets on supply while China stimulus and inventories are in focus"
        )
        for theme in ("fed", "dollar", "china", "opec", "inventories"):
            self.assertIn(theme, result.themes)
        self.assertIn("gold", result.commodities)

    def test_geopolitics_conflict_cue(self) -> None:
        result = tag("Iran war disrupts oil shipments")
        self.assertIn("geopolitics", result.themes)
        self.assertIn("crude", result.commodities)

    def test_incidental_middle_east_is_suppressed(self) -> None:
        result = tag(
            "Ivanhoe Atlantic targets Pakistan copper with Mari Minerals deal",
            "The Middle East is mentioned only as a regional office location.",
        )
        self.assertIn("copper", result.commodities)
        self.assertNotIn("geopolitics", result.themes)

    def test_country_output_story_is_not_geopolitics(self) -> None:
        result = tag(
            "Russian crude production rebounds after a diesel deal",
            "Russian output rose; the story is a supply statistic.",
        )
        self.assertIn("crude", result.commodities)
        self.assertNotIn("geopolitics", result.themes)

    def test_iran_peace_talks_are_geopolitics(self) -> None:
        result = tag("Hegseth downplays Iran peace talks as oil markets wait")
        self.assertIn("geopolitics", result.themes)

    def test_china_country_name_only_from_title(self) -> None:
        self.assertNotIn("china", tag("Copper slips on softer demand", "China was one of several buyers.").themes)
        self.assertIn("china", tag("China property data weakens copper").themes)
        self.assertIn("china", tag("PBOC signals fresh stimulus").themes)

    def test_saudi_only_in_oil_context(self) -> None:
        self.assertNotIn("opec", tag("Saudi Arabia's gold reserves rise").themes)
        self.assertIn("opec", tag("Saudi crude exports rise").themes)


class AliasAndDebugTests(unittest.TestCase):
    def test_config_aliases_are_added(self) -> None:
        instruments = {
            "gold": SimpleNamespace(display_name="Gold", aliases=("yellow metal",)),
            "crude": SimpleNamespace(display_name="Crude", aliases=("black gold",)),
        }
        self.assertIn("gold", tag("Yellow metal gains", instruments=instruments).commodities)
        self.assertIn("crude", tag("Black gold rallies", instruments=instruments).commodities)

    def test_matched_keywords_are_exposed_and_deterministic(self) -> None:
        tagger = Tagger()
        first = tagger.tag("Gold and silver rise as the dollar slips")
        second = tagger.tag("Gold and silver rise as the dollar slips")
        self.assertEqual(first, second)
        self.assertEqual(first.commodities, ("gold", "silver"))
        self.assertIn(("gold", "gold"), first.matches)
        self.assertIn(("dollar", "dollar*"), first.matches)
        self.assertEqual(first.matched["gold"], ("gold",))

    def test_commodity_order_is_stable(self) -> None:
        result = tag("Crude and copper and silver and gold all move")
        self.assertEqual(result.commodities, ("gold", "silver", "copper", "crude"))

    def test_tuple_unpacking_and_tag_labels(self) -> None:
        commodities, themes = tag("Gold rises as the Fed speaks")
        self.assertEqual(commodities, ("gold",))
        self.assertEqual(themes, ("fed",))
        self.assertEqual(tag_labels("Gold rises as the Fed speaks"), (("gold",), ("fed",)))


if __name__ == "__main__":
    unittest.main()
