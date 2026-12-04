# -*- coding: utf-8 -*-
"""
Core Plan A billing logic, FRIDA script, state persistence, and live stage detection.
Pure Python module with zero ADB/Frida runtime dependencies so unit tests stay isolated.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

STAGE_INITIAL = "initial"
STAGE_ADD_GMAIL = "add-gmail"
STAGE_ADD_BASE = "add-base"
STAGE_ADD_ULTRA = "add-ultra"
STAGE_STRIP_BASE = "strip-base"
STAGE_INSPECT = "inspect"
STAGE_AUTO = "auto"

BASE_SKU_CHOICES = ("g1.30gb", "g1.100gb", "g1.200gb")
DEFAULT_BASE_SKU = "g1.30gb"
DEFAULT_ALIAS = "darken"
GMAIL_SKU = "g1.workspace_addon"
ULTRA_SKU = "g1.ai.pro"
WITHOUT_PRORATION = 3
KEEP_EXISTING = 6

BASE_LABELS = {
    "g1.30gb": "30GB Lite",
    "g1.100gb": "100GB Plus",
    "g1.200gb": "200GB",
}


class OfferSelectionError(ValueError):
    """Raised when a required paid monthly offer cannot be found."""


class StateError(RuntimeError):
    """Raised when saved state or device prerequisites are invalid."""


class UserAborted(RuntimeError):
    """Raised when the user cancels a checkout stage."""


def _micros(value) -> int | None:
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return None


def base_label(base_sku: str) -> str:
    return BASE_LABELS.get(base_sku, base_sku)


def sanitize_alias(raw: str, default: str = DEFAULT_ALIAS) -> str:
    """Turn an email or user string into a filesystem-safe account alias."""
    s = (raw or "").strip()
    if "@" in s:
        s = s.split("@", 1)[0]
    cleaned = re.sub(r"[^A-Za-z0-9_-]+", "_", s).strip("_-")
    if not cleaned:
        return default
    return cleaned[:40]


def resolve_base_sku(state: dict | None = None, explicit: str = "") -> str:
    if explicit and explicit in BASE_SKU_CHOICES:
        return explicit
    if isinstance(state, dict):
        saved = state.get("base_sku") or ""
        if saved in BASE_SKU_CHOICES:
            return saved
        for prod in state.get("products") or ():
            if prod in BASE_SKU_CHOICES:
                return prod
    return DEFAULT_BASE_SKU


def select_regular_offer(offers: list[dict], product_id: str) -> dict:
    """Select the single-phase paid monthly (P1M) offer for product_id."""
    for row in offers or ():
        if row.get("product") != product_id or not row.get("token"):
            continue
        phases = row.get("phases")
        if not isinstance(phases, list) or len(phases) != 1:
            continue
        recurring = phases[0]
        if recurring.get("period") == "P1M" and (_micros(recurring.get("micros")) or 0) > 0:
            return row
    raise OfferSelectionError(f"No single-phase paid P1M offer found for {product_id}")


def summarize_offers(offers: list[dict]) -> dict[str, dict]:
    """Summarize regular price + free trial options per SKU from Play Billing 9.1.0 query."""
    summary: dict[str, dict] = {}
    for row in offers or ():
        pid = row.get("product") or ""
        if not pid:
            continue
        entry = summary.setdefault(pid, {"regular": "", "trials": [], "offers": []})
        phases = row.get("phases") or []
        phase_str = " -> ".join(
            f"{ph.get('formatted', '?')}/{ph.get('period', '?')}" for ph in phases
        )
        oid = row.get("id") or ""
        entry["offers"].append({"id": oid, "pricing": phase_str, "token": row.get("token") or ""})
        if len(phases) == 1 and phases[0].get("period") == "P1M" and (_micros(phases[0].get("micros")) or 0) > 0:
            if not entry["regular"]:
                entry["regular"] = phase_str
        elif len(phases) >= 2 and (_micros(phases[0].get("micros")) or 0) == 0:
            entry["trials"].append(oid or phases[0].get("period") or "trial")
    return summary


def library_row_to_purchase(raw: str) -> dict | None:
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return None
    token = data.get("purchaseToken") or ""
    products = data.get("productIds") or []
    if not token or not products:
        return None
    return {
        "products": list(products),
        "purchaseToken": token,
        "purchaseTime": int(data.get("purchaseTime") or 0),
        "purchaseState": 1 if data.get("purchaseState") == 0 else 0,
        "autoRenewing": bool(data.get("autoRenewing", False)),
        "orderId": data.get("orderId", ""),
    }


def detect_live_stage(purchases: list[dict], preferred_base: str = "") -> dict:
    """
    Inspect live Google Play subscriptions and determine the account's current Plan A stage.

    Ground truth observed on live Billing 9.1.0 builds:
      - Clean: no active g1.* sub -> ready for 'initial'
      - Base-only recovery: products = [base_sku] -> ready for 'add-gmail'
      - Gmail-only recovery: products = [g1.workspace_addon] -> ready for 'add-base'
      - After Step 1: products = [base_sku, g1.workspace_addon] -> ready for 'add-ultra'
      - After Step 2: products = [base_sku, g1.ai.pro] (base at index 0!) -> ready for 'strip-base'
      - After Step 3: products = [g1.ai.pro] OR [g1.ai.pro, base_sku] (g1.ai.pro moved to index 0!) -> 'complete'
    """
    active = [
        p for p in (purchases or ())
        if p.get("purchaseState", 0) == 1 and p.get("purchaseToken") and any(str(x).startswith("g1.") for x in (p.get("products") or ()))
    ]
    if not active:
        return {
            "stage": "clean",
            "next_stage": STAGE_INITIAL,
            "base_sku": preferred_base or DEFAULT_BASE_SKU,
            "purchase": None,
            "products": [],
            "auto_renewing": True,
        }

    latest = max(active, key=lambda r: int(r.get("purchaseTime") or 0))
    prods = list(latest.get("products") or ())
    pset = set(prods)
    auto_renewing = bool(latest.get("autoRenewing", True))

    if prods and prods[0] == ULTRA_SKU:
        other_base = next((p for p in prods[1:] if p in BASE_SKU_CHOICES), "")
        return {
            "stage": "complete",
            "next_stage": "",
            "base_sku": other_base or preferred_base or DEFAULT_BASE_SKU,
            "purchase": latest,
            "products": prods,
            "auto_renewing": auto_renewing,
        }

    found_base = next((p for p in prods if p in BASE_SKU_CHOICES), "")
    if found_base and GMAIL_SKU in pset:
        return {
            "stage": STAGE_INITIAL,
            "next_stage": STAGE_ADD_ULTRA,
            "base_sku": found_base,
            "purchase": latest,
            "products": prods,
            "auto_renewing": auto_renewing,
        }
    if found_base and ULTRA_SKU in pset:
        return {
            "stage": STAGE_ADD_ULTRA,
            "next_stage": STAGE_STRIP_BASE,
            "base_sku": found_base,
            "purchase": latest,
            "products": prods,
            "auto_renewing": auto_renewing,
        }
    if found_base and pset == {found_base}:
        return {
            "stage": "base-only",
            "next_stage": STAGE_ADD_GMAIL,
            "base_sku": found_base,
            "purchase": latest,
            "products": prods,
            "auto_renewing": auto_renewing,
        }
    if pset == {GMAIL_SKU}:
        return {
            "stage": "gmail-only",
            "next_stage": STAGE_ADD_BASE,
            "base_sku": preferred_base or DEFAULT_BASE_SKU,
            "purchase": latest,
            "products": prods,
            "auto_renewing": auto_renewing,
        }

    return {
        "stage": "other",
        "next_stage": "",
        "base_sku": found_base or preferred_base or DEFAULT_BASE_SKU,
        "purchase": latest,
        "products": prods,
        "auto_renewing": auto_renewing,
    }


def select_stage_purchase(purchases: list[dict], expected_products, previous_tokens=()) -> dict | None:
    expected = set(expected_products)
    prev = {previous_tokens} if isinstance(previous_tokens, str) else set(previous_tokens or ())
    candidates = []
    for row in purchases or ():
        if row.get("purchaseState", 1) != 1:
            continue
        token = row.get("purchaseToken") or ""
        if not token or token in prev:
            continue
        if expected == set(row.get("products") or ()):
            candidates.append(row)
    if not candidates:
        return None
    return max(candidates, key=lambda r: int(r.get("purchaseTime") or 0))


def select_strip_purchase(purchases: list[dict], previous_token: str, base_sku: str = "") -> dict | None:
    """
    Match Stage 3 (strip-base) completion in Play library.db.

    Observed on live Android Play Billing 9.1.0:
      1. Immediate strip: products == [g1.ai.pro] (new token).
      2. Promoted primary (observed live!): products == [g1.ai.pro, <base_sku>]
         where g1.ai.pro moved to index 0 (typically with a new purchaseToken).
    Stage 2 ALWAYS has [<base_sku>, g1.ai.pro] with base at index 0, so requiring
    products[0] == g1.ai.pro prevents false-positives before the user confirms Stage 3.
    """
    immediate = select_stage_purchase(purchases, {ULTRA_SKU}, previous_token)
    if immediate:
        return immediate

    candidates = []
    for row in purchases or ():
        if row.get("purchaseState", 1) != 1:
            continue
        prods = list(row.get("products") or ())
        tok = row.get("purchaseToken") or ""
        if not prods or not tok:
            continue
        if prods[0] == ULTRA_SKU and (tok != previous_token or len(prods) == 1 or (base_sku and base_sku in prods[1:])):
            candidates.append(row)

    if candidates:
        return max(candidates, key=lambda r: int(r.get("purchaseTime") or 0))
    return None


class StateStore:
    """Persist purchase tokens and offer tokens per account alias."""

    VERSION = 1

    def __init__(self, path: str | Path):
        self.path = Path(path)

    @staticmethod
    def empty() -> dict:
        return {
            "version": StateStore.VERSION,
            "latest_token": "",
            "products": [],
            "offer_tokens": {},
            "last_stage": "",
            "base_sku": DEFAULT_BASE_SKU,
            "history": [],
        }

    def load(self) -> dict:
        if not self.path.exists():
            return self.empty()
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise StateError(f"Failed to read state file {self.path.name}: {exc}") from exc
        valid = (
            isinstance(data, dict)
            and data.get("version") == self.VERSION
            and isinstance(data.get("latest_token"), str)
            and isinstance(data.get("products"), list)
            and isinstance(data.get("offer_tokens"), dict)
            and isinstance(data.get("last_stage"), str)
            and isinstance(data.get("history"), list)
        )
        if not valid:
            raise StateError(f"Corrupt state file {self.path.name}; delete or switch alias.")
        if not data.get("base_sku"):
            data["base_sku"] = resolve_base_sku(data)
        return data

    def save(self, state: dict):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.path)

    def sync_from_live(self, purchases: list[dict], offers: list[dict], preferred_base: str = "") -> dict:
        """
        Synchronize local state JSON with live Play library.db + current offer tokens.
        Allows resuming seamlessly even after switching PCs, restarts, or crashed runs.
        """
        live = detect_live_stage(purchases, preferred_base=preferred_base)
        state = self.load()
        base_sku = live["base_sku"]
        state["base_sku"] = base_sku

        purchase = live.get("purchase")
        if purchase:
            state["latest_token"] = purchase["purchaseToken"]
            state["products"] = list(purchase["products"])
        else:
            state["latest_token"] = ""
            state["products"] = []

        stage_map = {
            "clean": "",
            "base-only": "base-only",
            "gmail-only": "gmail-only",
            STAGE_INITIAL: STAGE_INITIAL,
            STAGE_ADD_ULTRA: STAGE_ADD_ULTRA,
            "complete": STAGE_STRIP_BASE,
        }
        if live["stage"] in stage_map:
            state["last_stage"] = stage_map[live["stage"]]

        merged_offers = dict(state.get("offer_tokens") or {})
        for sku in (base_sku, GMAIL_SKU, ULTRA_SKU):
            try:
                merged_offers[sku] = select_regular_offer(offers, sku)["token"]
            except OfferSelectionError:
                pass
        state["offer_tokens"] = merged_offers
        self.save(state)
        return {"live": live, "state": state}

    def record(self, purchase: dict, offer_tokens: dict, stage: str, base_sku: str = "") -> dict:
        token = (purchase or {}).get("purchaseToken") or ""
        if not token:
            raise StateError("Missing latest purchaseToken; refusing to record.")
        state = self.load()
        state["latest_token"] = token
        state["products"] = list(purchase.get("products") or [])
        resolved_base = resolve_base_sku(state, base_sku)
        if resolved_base:
            state["base_sku"] = resolved_base
        merged = dict(state.get("offer_tokens") or {})
        merged.update({k: v for k, v in (offer_tokens or {}).items() if v})
        state["offer_tokens"] = merged
        state["last_stage"] = stage
        state["history"].append({
            "stage": stage,
            "orderId": purchase.get("orderId", ""),
            "purchaseToken": token,
            "products": state["products"],
            "purchaseTime": purchase.get("purchaseTime", 0),
        })
        state["history"] = state["history"][-20:]
        self.save(state)
        return state


def products_for_query(stage: str, base_sku: str = "") -> list[str]:
    active_base = base_sku or DEFAULT_BASE_SKU
    if stage in (STAGE_INITIAL, STAGE_ADD_GMAIL, STAGE_ADD_BASE):
        return [active_base, GMAIL_SKU]
    if stage == STAGE_ADD_ULTRA:
        return [active_base, ULTRA_SKU]
    if stage == STAGE_STRIP_BASE:
        return [ULTRA_SKU]
    return list(dict.fromkeys(list(BASE_SKU_CHOICES) + [GMAIL_SKU, ULTRA_SKU]))


def validate_stage_state(stage: str, state: dict, base_sku: str = "", auto_renewing: bool = True):
    active_base = resolve_base_sku(state, base_sku)
    prods = set(state.get("products") or ())
    if stage == STAGE_INITIAL:
        if prods:
            raise StateError(
                f"Account already has an active subscription ({sorted(prods)}). Use 'Start 3-Step Auto Flow' to continue."
            )
        return
    if not auto_renewing:
        raise StateError(
            "Subscription is cancelled (auto-renew OFF). Open Google Play Subscriptions, tap 'Resubscribe', then click Refresh."
        )
    expected_map = {
        STAGE_ADD_GMAIL: {active_base},
        STAGE_ADD_BASE: {GMAIL_SKU},
        STAGE_ADD_ULTRA: {active_base, GMAIL_SKU},
        STAGE_STRIP_BASE: {active_base, ULTRA_SKU},
    }
    if stage not in expected_map:
        return
    expected_prods = expected_map[stage]
    if prods != expected_prods or not state.get("latest_token"):
        raise StateError(
            f"Account state ({state.get('last_stage') or 'clean'}: {sorted(prods)}) "
            f"does not match prerequisites for '{stage}' (expected {sorted(expected_prods)})."
        )


def build_launch_message(stage: str, offers: list[dict], state: dict, base_sku: str = "") -> dict:
    active_base = resolve_base_sku(state, base_sku)
    saved_tokens = state.get("offer_tokens") or {}
    old_token = "" if stage == STAGE_INITIAL else (state.get("latest_token") or "")
    if stage != STAGE_INITIAL and not old_token:
        raise StateError("Missing purchaseToken from previous stage; run prior step first.")

    if stage == STAGE_INITIAL:
        items = [
            {"product": active_base, "offerToken": select_regular_offer(offers, active_base)["token"], "keep": False},
            {"product": GMAIL_SKU, "offerToken": select_regular_offer(offers, GMAIL_SKU)["token"], "keep": False},
        ]
    elif stage == STAGE_ADD_GMAIL:
        base_tok = saved_tokens.get(active_base) or select_regular_offer(offers, active_base)["token"]
        items = [
            {"product": active_base, "offerToken": base_tok, "keep": True},
            {"product": GMAIL_SKU, "offerToken": select_regular_offer(offers, GMAIL_SKU)["token"], "keep": False},
        ]
    elif stage == STAGE_ADD_BASE:
        gmail_tok = saved_tokens.get(GMAIL_SKU) or select_regular_offer(offers, GMAIL_SKU)["token"]
        items = [
            {"product": GMAIL_SKU, "offerToken": gmail_tok, "keep": True},
            {"product": active_base, "offerToken": select_regular_offer(offers, active_base)["token"], "keep": False},
        ]
    elif stage == STAGE_ADD_ULTRA:
        base_tok = saved_tokens.get(active_base) or select_regular_offer(offers, active_base)["token"]
        items = [
            {"product": active_base, "offerToken": base_tok, "keep": True},
            {
                "product": ULTRA_SKU,
                "offerToken": select_regular_offer(offers, ULTRA_SKU)["token"],
                "keep": False,
                "replaceFrom": GMAIL_SKU,
                "replacementMode": WITHOUT_PRORATION,
            },
        ]
    elif stage == STAGE_STRIP_BASE:
        ultra_tok = saved_tokens.get(ULTRA_SKU) or select_regular_offer(offers, ULTRA_SKU)["token"]
        items = [{"product": ULTRA_SKU, "offerToken": ultra_tok, "keep": True}]
    else:
        raise ValueError(f"Unsupported stage: {stage}")

    return {
        "action": "launch",
        "stage": stage,
        "baseSku": active_base,
        "oldToken": old_token,
        "items": items,
        "expectedProducts": [row["product"] for row in items],
    }


def auto_stages_from(current_stage: str) -> list[str]:
    if current_stage == "clean":
        return [STAGE_INITIAL, STAGE_ADD_ULTRA, STAGE_STRIP_BASE]
    if current_stage == "base-only":
        return [STAGE_ADD_GMAIL, STAGE_ADD_ULTRA, STAGE_STRIP_BASE]
    if current_stage == "gmail-only":
        return [STAGE_ADD_BASE, STAGE_ADD_ULTRA, STAGE_STRIP_BASE]
    if current_stage == STAGE_INITIAL:
        return [STAGE_ADD_ULTRA, STAGE_STRIP_BASE]
    if current_stage == STAGE_ADD_ULTRA:
        return [STAGE_STRIP_BASE]
    return []


FRIDA_JS = r'''// Plan A: Billing 9.1.0 Item-level replacement (manual Play checkout confirmation)
var dexLoader = null, ctxRef = null, clientRef = null;
var stateListenerRef = null, purchaseListenerRef = null;
var pdMap = {}, replacementParamsClass = null, billingReady = false, pending = [];
var KEEP_EXISTING = 6;
var seqId = 1;
var MODULE_PATH = "/data/local/tmp/module_910.apk";

function uniq(prefix) { return "pa." + prefix + Date.now() + "_" + (seqId++); }
function L(v) { Java.classFactory.loader = v; }
function S(v) { send(v); }

function getActivity() {
  L(null);
  var fallback = null;
  try {
    var AT = Java.use("android.app.ActivityThread");
    var Activity = Java.use("android.app.Activity");
    var activities = AT.currentActivityThread().mActivities.value;
    var iterator = activities.values().iterator();
    while (iterator.hasNext()) {
      var record = iterator.next();
      try {
        var field = record.getClass().getDeclaredField("activity");
        field.setAccessible(true);
        var activity = Java.cast(field.get(record), Activity);
        if (!activity || activity.isFinishing() || activity.isDestroyed()) continue;
        fallback = activity;
        var pField = record.getClass().getDeclaredField("paused");
        pField.setAccessible(true);
        if (!pField.getBoolean(record)) return activity;
      } catch (_e) {}
    }
  } catch (e) {
    S({ev: "error", where: "getActivity", message: String(e)});
  }
  return fallback;
}

function acknowledgeToken(token) {
  L(dexLoader);
  if (!token) { S({ev: "acknowledged", code: 0, message: "empty"}); return; }
  var APP = Java.use("com.android.billingclient.api.AcknowledgePurchaseParams");
  var Listener = Java.use("com.android.billingclient.api.AcknowledgePurchaseResponseListener");
  var listener = Java.registerClass({
    name: uniq("A"),
    implements: [Listener],
    methods: {
      onAcknowledgePurchaseResponse: function(result) {
        try {
          S({ev: "acknowledged", code: result.getResponseCode(), message: String(result.getDebugMessage() || "")});
        } catch (e) {
          S({ev: "acknowledged", code: -1, message: String(e)});
        }
      }
    }
  });
  var params = APP.newBuilder().setPurchaseToken(String(token)).build();
  clientRef.acknowledgePurchase(params, listener.$new());
}

function queryPurchases() {
  L(dexLoader);
  var QPP = Java.use("com.android.billingclient.api.QueryPurchasesParams");
  var Listener = Java.use("com.android.billingclient.api.PurchasesResponseListener");
  var Purchase = Java.use("com.android.billingclient.api.Purchase");
  var listener = Java.registerClass({
    name: uniq("P"),
    implements: [Listener],
    methods: {
      onQueryPurchasesResponse: function(result, purchaseList) {
        try {
          L(dexLoader);
          var code = result.getResponseCode();
          if (code !== 0) {
            S({ev: "purchases", code: code, rawRows: [], unackTokens: [], message: String(result.getDebugMessage() || "")});
            return;
          }
          var rawRows = [];
          var unackTokens = [];
          for (var i = 0; purchaseList && i < purchaseList.size(); i++) {
            var p = Java.cast(purchaseList.get(i), Purchase);
            rawRows.push(String(p.getOriginalJson()));
            try {
              if (!p.isAcknowledged()) unackTokens.push(String(p.getPurchaseToken()));
            } catch (_ack) {}
          }
          S({ev: "purchases", code: 0, rawRows: rawRows, unackTokens: unackTokens});
        } catch (e) {
          S({ev: "purchases", code: -1, rawRows: [], unackTokens: [], message: String(e)});
        }
      }
    }
  });
  clientRef.queryPurchasesAsync(
    QPP.newBuilder().setProductType("subs").build(),
    listener.$new()
  );
}

function queryProducts(products) {
  L(dexLoader);
  var Product = Java.use("com.android.billingclient.api.QueryProductDetailsParams$Product");
  var Params = Java.use("com.android.billingclient.api.QueryProductDetailsParams");
  var Listener = Java.use("com.android.billingclient.api.ProductDetailsResponseListener");
  var callback = Java.registerClass({
    name: uniq("Q"),
    implements: [Listener],
    methods: {
      onProductDetailsResponse: function(result, detailsOrResult, maybeList) {
        try {
          L(dexLoader);
          var list = maybeList || (detailsOrResult && detailsOrResult.getProductDetailsList
            ? detailsOrResult.getProductDetailsList() : detailsOrResult);
          var code = result.getResponseCode();
          if (code !== 0) {
            S({ev: "error", where: "queryProducts", code: code,
               message: String(result.getDebugMessage() || "")});
            return;
          }
          var PD = Java.use("com.android.billingclient.api.ProductDetails");
          var Offer = Java.use("com.android.billingclient.api.ProductDetails$SubscriptionOfferDetails");
          var Phase = Java.use("com.android.billingclient.api.ProductDetails$PricingPhase");
          var rows = [];
          for (var i = 0; list && i < list.size(); i++) {
            var pd = Java.cast(list.get(i), PD);
            var productId = String(pd.getProductId());
            pdMap[productId] = pd;
            var offers = pd.getSubscriptionOfferDetails();
            if (!offers) continue;
            for (var j = 0; j < offers.size(); j++) {
              var offer = Java.cast(offers.get(j), Offer);
              var phaseList = offer.getPricingPhases().getPricingPhaseList();
              var phases = [];
              for (var k = 0; k < phaseList.size(); k++) {
                var phase = Java.cast(phaseList.get(k), Phase);
                phases.push({
                  micros: String(phase.getPriceAmountMicros()),
                  period: String(phase.getBillingPeriod()),
                  cycles: phase.getBillingCycleCount(),
                  formatted: String(phase.getFormattedPrice())
                });
              }
              rows.push({
                product: productId,
                id: String(offer.getOfferId()),
                token: String(offer.getOfferToken()),
                title: String(pd.getTitle()),
                phases: phases
              });
            }
          }
          S({ev: "offers", rows: rows});
        } catch (e) {
          S({ev: "error", where: "onProductDetails", message: String(e)});
        }
      }
    }
  });
  var requested = Java.use("java.util.ArrayList").$new();
  for (var i = 0; i < products.length; i++) {
    requested.add(Product.newBuilder().setProductId(products[i]).setProductType("subs").build());
  }
  clientRef.queryProductDetailsAsync(Params.newBuilder().setProductList(requested).build(), callback.$new());
}

function launch(message) {
  S({ev: "launch_stage", detail: "begin"});
  L(dexLoader);
  if (!replacementParamsClass) throw new Error("Billing 9.1.0 item-level replacement API missing");
  var PDP = Java.use("com.android.billingclient.api.BillingFlowParams$ProductDetailsParams");
  var BFP = Java.use("com.android.billingclient.api.BillingFlowParams");
  var list = Java.use("java.util.ArrayList").$new();
  for (var i = 0; i < message.items.length; i++) {
    var item = message.items[i];
    var pd = pdMap[item.product];
    if (!pd) throw new Error("ProductDetails not loaded: " + item.product);
    var builder = PDP.newBuilder().setProductDetails(pd);
    if (item.keep) {
      var kept = replacementParamsClass.newBuilder()
        .setOldProductId(item.product).setReplacementMode(KEEP_EXISTING).build();
      builder = builder.setSubscriptionProductReplacementParams(kept);
    } else {
      if (!item.offerToken) throw new Error("Missing offerToken: " + item.product);
      builder = builder.setOfferToken(item.offerToken);
      if (item.replaceFrom) {
        var replacement = replacementParamsClass.newBuilder()
          .setOldProductId(item.replaceFrom).setReplacementMode(item.replacementMode).build();
        builder = builder.setSubscriptionProductReplacementParams(replacement);
      }
    }
    list.add(builder.build());
  }
  var flow = BFP.newBuilder().setProductDetailsParamsList(list);
  if (message.oldToken) {
    var SUP = Java.use("com.android.billingclient.api.BillingFlowParams$SubscriptionUpdateParams");
    var update = SUP.newBuilder().setOldPurchaseToken(message.oldToken);
    if (message.replacementMode) update = update.setSubscriptionReplacementMode(message.replacementMode);
    flow = flow.setSubscriptionUpdateParams(update.build());
  }
  S({ev: "launch_stage", detail: "params_built", items: message.items.length});
  var params = flow.build();
  L(null);
  var Handler = Java.use("android.os.Handler");
  var Looper = Java.use("android.os.Looper");
  var Runnable = Java.use("java.lang.Runnable");
  var tries = 0;
  var runner = Java.registerClass({
    name: uniq("R"),
    implements: [Runnable],
    methods: {
      run: function() {
        try {
          var act = getActivity();
          if (!act) {
            if (tries < 6) {
              tries++;
              Handler.$new(Looper.getMainLooper()).postDelayed(runner.$new(), 300);
              return;
            }
            S({ev: "error", where: "launch", message: "No active Activity found"});
            return;
          }
          L(dexLoader);
          var Activity = Java.use("android.app.Activity");
          var result = clientRef.launchBillingFlow(Java.cast(act, Activity), params);
          S({
            ev: "launched",
            stage: message.stage,
            code: result.getResponseCode(),
            message: String(result.getDebugMessage() || "")
          });
        } catch (e) {
          S({ev: "error", where: "launchBillingFlow", message: String(e)});
        }
      }
    }
  });
  Handler.$new(Looper.getMainLooper()).post(runner.$new());
}

function handle(message) {
  Java.perform(function() {
    try {
      if (message.action === "query") queryProducts(message.products || []);
      else if (message.action === "query_purchases") queryPurchases();
      else if (message.action === "acknowledge") acknowledgeToken(message.token);
      else if (message.action === "launch") launch(message);
      else if (message.action === "ping") S({ev: "pong", ready: billingReady});
      else if (message.action === "cleanup") {
        billingReady = false;
        if (clientRef) { try { clientRef.endConnection(); } catch (_ec) {} }
        S({ev: "cleaned"});
      }
    } catch (e) {
      S({ev: "error", where: String(message.action || "command"), message: String(e)});
    }
  });
}

function commandHandler(message) {
  if (message && message.action === "cleanup") {
    handle(message);
  } else if (!billingReady) {
    pending.push(message);
  } else {
    handle(message);
  }
  recv("command", commandHandler);
}
recv("command", commandHandler);

function boot() {
  Java.perform(function() {
    try {
      L(null);
      ctxRef = Java.use("android.app.ActivityThread").currentApplication().getApplicationContext();
      var Dex = Java.use("dalvik.system.DexClassLoader");
      dexLoader = Dex.$new(MODULE_PATH, ctxRef.getCodeCacheDir().getAbsolutePath(), null, ctxRef.getClassLoader());
      L(dexLoader);
      var BillingClient = Java.use("com.android.billingclient.api.BillingClient");
      var PurchaseListener = Java.use("com.android.billingclient.api.PurchasesUpdatedListener");
      var listener = Java.registerClass({
        name: uniq("L"),
        implements: [PurchaseListener],
        methods: {
          onPurchasesUpdated: function(result, _purchases) {
            S({
              ev: "purchase_cb",
              code: result.getResponseCode(),
              message: String(result.getDebugMessage() || "")
            });
          }
        }
      });
      purchaseListenerRef = listener.$new();
      var builder = BillingClient.newBuilder(ctxRef).setListener(purchaseListenerRef);
      try {
        var Pending = Java.use("com.android.billingclient.api.PendingPurchasesParams");
        builder.enablePendingPurchases(Pending.newBuilder().enableOneTimeProducts().build());
      } catch (_) {
        try { builder.enablePendingPurchases(); } catch (_) {}
      }
      clientRef = builder.build();
      try {
        replacementParamsClass = Java.use("com.android.billingclient.api.BillingFlowParams$ProductDetailsParams$SubscriptionProductReplacementParams");
      } catch (_) {
        replacementParamsClass = null;
      }
      var StateListener = Java.use("com.android.billingclient.api.BillingClientStateListener");
      var stateListener = Java.registerClass({
        name: uniq("S"),
        implements: [StateListener],
        methods: {
          onBillingSetupFinished: function(result) {
            var code = result.getResponseCode();
            if (code !== 0) {
              S({ev: "error", where: "billingSetup", code: code,
                 message: String(result.getDebugMessage() || "")});
              return;
            }
            if (!replacementParamsClass) {
              S({ev: "error", where: "billingSetup", message: "Billing 9.1.0 replacement API not found"});
              return;
            }
            billingReady = true;
            S({ev: "ready"});
            for (var i = 0; i < pending.length; i++) handle(pending[i]);
            pending = [];
          },
          onBillingServiceDisconnected: function() {
            billingReady = false;
            S({ev: "disconnected"});
          }
        }
      });
      stateListenerRef = stateListener.$new();
      clientRef.startConnection(stateListenerRef);
    } catch (e) {
      S({ev: "error", where: "boot", message: String(e)});
    }
  });
}

var tries = 0;
var timer = setInterval(function() {
  try {
    L(null);
    var app = Java.use("android.app.ActivityThread").currentApplication();
    tries++;
    if (app || tries > 15) { clearInterval(timer); boot(); }
  } catch (_) {
    tries++;
    if (tries > 15) { clearInterval(timer); boot(); }
  }
}, 250);
'''
