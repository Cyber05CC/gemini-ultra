import json
import tempfile
import unittest
from pathlib import Path

import plan_a_core as core

BASE30 = "g1.30gb"
BASE100 = "g1.100gb"
GMAIL = core.GMAIL_SKU
ULTRA = core.ULTRA_SKU


def phase(micros, period="P1M", formatted=None):
    return {"micros": str(micros), "period": period, "cycles": 1, "formatted": formatted or str(micros)}


def offer(product, offer_id, token, phases):
    return {"product": product, "id": offer_id, "token": token, "phases": phases}


def purchase(products, token, when=100, order_id="SOP.1"):
    return {
        "products": list(products),
        "purchaseToken": token,
        "purchaseTime": when,
        "purchaseState": 1,
        "autoRenewing": True,
        "orderId": order_id,
    }


class PlanACoreTests(unittest.TestCase):
    def setUp(self):
        self.offers = [
            offer(BASE30, "null", "tok-30", [phase(10680000000, formatted="UZS 10,680.00")]),
            offer(BASE100, "null", "tok-100", [phase(23880000000, formatted="UZS 23,880.00")]),
            offer(GMAIL, "eft-12m", "tok-gmail-free", [phase(0, "P1Y", "Free"), phase(24000000000, "P1M", "UZS 24,000.00")]),
            offer(GMAIL, "null", "tok-gmail", [phase(24000000000, formatted="UZS 24,000.00")]),
            offer(ULTRA, "null", "tok-ultra", [phase(2399880000000, formatted="UZS 2,399,880.00")]),
        ]

    def test_detect_live_stage_matches_real_device_transitions(self):
        self.assertEqual(core.detect_live_stage([])["stage"], "clean")

        s1 = core.detect_live_stage([purchase([BASE30, GMAIL], "t1", 100)])
        self.assertEqual(s1["stage"], core.STAGE_INITIAL)
        self.assertEqual(s1["next_stage"], core.STAGE_ADD_ULTRA)
        self.assertEqual(s1["base_sku"], BASE30)

        s2 = core.detect_live_stage([purchase([BASE30, ULTRA], "t2", 200)])
        self.assertEqual(s2["stage"], core.STAGE_ADD_ULTRA)
        self.assertEqual(s2["next_stage"], core.STAGE_STRIP_BASE)

        # Real device behavior observed on SOP.3328-5694-9461-61586:
        # g1.ai.pro promoted to index 0 with new purchaseToken, base stays at index 1 until cycle end
        s3 = core.detect_live_stage([purchase([ULTRA, BASE30], "t3", 300)])
        self.assertEqual(s3["stage"], "complete")
        self.assertEqual(s3["next_stage"], "")

        s3_solo = core.detect_live_stage([purchase([ULTRA], "t4", 400)])
        self.assertEqual(s3_solo["stage"], "complete")

    def test_select_strip_purchase_accepts_promoted_ultra_primary_and_solo(self):
        prev_tok = "tok-stage2"
        # Stage 2 order still has base at index 0 -> MUST NOT falsely match Stage 3!
        still_stage2 = [purchase([BASE30, ULTRA], prev_tok, 200)]
        self.assertIsNone(core.select_strip_purchase(still_stage2, prev_tok, BASE30))

        # Promoted primary order (observed live!) with NEW purchaseToken
        promoted = [purchase([ULTRA, BASE30], "tok-stage3-new", 300)]
        res = core.select_strip_purchase(promoted, prev_tok, BASE30)
        self.assertIsNotNone(res)
        self.assertEqual(res["purchaseToken"], "tok-stage3-new")

        # Immediate strip solo [ULTRA]
        solo = [purchase([ULTRA], "tok-solo", 350)]
        self.assertEqual(core.select_strip_purchase(solo, prev_tok, BASE30)["purchaseToken"], "tok-solo")

    def test_sync_from_live_recovers_after_crash_without_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = core.StateStore(Path(tmp) / "fresh.json")
            res = store.sync_from_live([purchase([BASE100, GMAIL], "t1_100", 100)], self.offers)
            self.assertEqual(res["live"]["stage"], core.STAGE_INITIAL)
            st = store.load()
            self.assertEqual(st["last_stage"], core.STAGE_INITIAL)
            self.assertEqual(st["base_sku"], BASE100)
            self.assertEqual(st["latest_token"], "t1_100")

            # Can immediately build Stage 2 launch message without needing prior file!
            msg = core.build_launch_message(core.STAGE_ADD_ULTRA, self.offers, st, BASE100)
            self.assertEqual(msg["items"][0], {"product": BASE100, "offerToken": "tok-100", "keep": True})
            self.assertEqual(msg["items"][1]["product"], ULTRA)
            self.assertEqual(msg["items"][1]["replaceFrom"], GMAIL)
            self.assertEqual(msg["items"][1]["replacementMode"], 3)

    def test_strip_base_uses_keep_true(self):
        state = {
            "version": 1,
            "latest_token": "tok2",
            "products": [BASE30, ULTRA],
            "offer_tokens": {ULTRA: "tok-ultra"},
            "last_stage": core.STAGE_ADD_ULTRA,
            "base_sku": BASE30,
            "history": [],
        }
        msg = core.build_launch_message(core.STAGE_STRIP_BASE, self.offers, state, BASE30)
        self.assertEqual(msg["items"], [{"product": ULTRA, "offerToken": "tok-ultra", "keep": True}])
        self.assertEqual(msg["oldToken"], "tok2")

    def test_sanitize_alias_and_summarize_offers(self):
        self.assertEqual(core.sanitize_alias("darkenae2005@gmail.com"), "darkenae2005")
        self.assertEqual(core.sanitize_alias("   "), "darken")
        self.assertEqual(core.DEFAULT_ALIAS, "darken")
        summary = core.summarize_offers(self.offers)
        self.assertIn("UZS 10,680.00/P1M", summary[BASE30]["regular"])
        self.assertIn("eft-12m", summary[GMAIL]["trials"])

    def test_base_only_and_gmail_only_recovery_flows(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = core.StateStore(Path(tmp) / "darken.json")
            # User bought 100GB base alone without Gmail Add On
            res = store.sync_from_live([purchase([BASE100], "tok-base-only", 150)], self.offers)
            self.assertEqual(res["live"]["stage"], "base-only")
            self.assertEqual(res["live"]["base_sku"], BASE100)
            self.assertEqual(
                core.auto_stages_from("base-only"),
                [core.STAGE_ADD_GMAIL, core.STAGE_ADD_ULTRA, core.STAGE_STRIP_BASE],
            )
            msg = core.build_launch_message(core.STAGE_ADD_GMAIL, self.offers, res["state"], BASE100)
            self.assertEqual(msg["oldToken"], "tok-base-only")
            self.assertEqual(msg["items"], [
                {"product": BASE100, "offerToken": "tok-100", "keep": True},
                {"product": GMAIL, "offerToken": "tok-gmail", "keep": False},
            ])

            # Gmail Add On alone without Base Plan
            res_g = store.sync_from_live([purchase([GMAIL], "tok-gmail-only", 160)], self.offers, preferred_base=BASE30)
            self.assertEqual(res_g["live"]["stage"], "gmail-only")
            self.assertEqual(
                core.auto_stages_from("gmail-only"),
                [core.STAGE_ADD_BASE, core.STAGE_ADD_ULTRA, core.STAGE_STRIP_BASE],
            )
            msg_g = core.build_launch_message(core.STAGE_ADD_BASE, self.offers, res_g["state"], BASE30)
            self.assertEqual(msg_g["items"], [
                {"product": GMAIL, "offerToken": "tok-gmail", "keep": True},
                {"product": BASE30, "offerToken": "tok-30", "keep": False},
            ])

    def test_cancelled_subscription_and_clean_reset_guards(self):
        cancelled = purchase([BASE30, GMAIL], "tok-canc", 100)
        cancelled["autoRenewing"] = False
        live = core.detect_live_stage([cancelled])
        self.assertEqual(live["stage"], core.STAGE_INITIAL)
        self.assertFalse(live["auto_renewing"])

        with tempfile.TemporaryDirectory() as tmp:
            store = core.StateStore(Path(tmp) / "darken.json")
            res = store.sync_from_live([cancelled], self.offers)
            with self.assertRaises(core.StateError):
                core.validate_stage_state(core.STAGE_ADD_ULTRA, res["state"], BASE30, auto_renewing=False)
            # Switching to a clean account clears stale token/products
            clean_res = store.sync_from_live([], self.offers)
            self.assertEqual(clean_res["state"]["latest_token"], "")
            self.assertEqual(clean_res["state"]["products"], [])
        self.assertIn("queryPurchasesAsync", core.FRIDA_JS)
        self.assertIn("QueryPurchasesParams", core.FRIDA_JS)
        self.assertIn("acknowledgePurchase", core.FRIDA_JS)
        self.assertIn("AcknowledgePurchaseParams", core.FRIDA_JS)


if __name__ == "__main__":
    unittest.main()
