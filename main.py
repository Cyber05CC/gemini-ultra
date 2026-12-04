# -*- coding: utf-8 -*-
"""
Google AI Ultra 3-Step Injector (Standalone Edition)
Author: arslon.ai

Single-file standalone CLI uniting environment setup, Billing 9.1.0 multi-item
replacement (Step 1 -> Step 2 -> Step 3), live library.db order auto-detection,
and multi-account state tracking into one fast session.
"""
from __future__ import annotations

import argparse
import datetime
import os
import re
import sys
import tempfile
import time
import traceback
from pathlib import Path

from device_bridge import (
    ANSI_CYAN,
    ANSI_DIM,
    ANSI_GREEN,
    ANSI_RED,
    ANSI_RESET,
    ANSI_WHITE,
    ANSI_YELLOW,
    HERE,
    AdbClient,
    FridaSession,
    ensure_root,
    fail,
    get_device_info,
    info,
    ok,
    warn,
)
from plan_a_core import (
    BASE_SKU_CHOICES,
    DEFAULT_ALIAS,
    DEFAULT_BASE_SKU,
    GMAIL_SKU,
    STAGE_ADD_BASE,
    STAGE_ADD_GMAIL,
    STAGE_ADD_ULTRA,
    STAGE_AUTO,
    STAGE_INITIAL,
    STAGE_INSPECT,
    STAGE_STRIP_BASE,
    ULTRA_SKU,
    OfferSelectionError,
    StateError,
    StateStore,
    UserAborted,
    auto_stages_from,
    base_label,
    build_launch_message,
    detect_live_stage,
    products_for_query,
    resolve_base_sku,
    sanitize_alias,
    select_stage_purchase,
    select_strip_purchase,
    summarize_offers,
    validate_stage_state,
)
from updater import check_and_apply_update

BLUE = "\033[94m"
MAGENTA = "\033[95m"
BOLD = "\033[1m"
CYAN = ANSI_CYAN
GREEN = ANSI_GREEN
YELLOW = ANSI_YELLOW
RED = ANSI_RED
WHITE = ANSI_WHITE
DIM = ANSI_DIM
RESET = ANSI_RESET

DARKEN_RAW = [
    "[0;37m     [0;94;44m [0;94m██[0;94;47m▓[0;37m                     [0;94;44m [0;94m██[0;94;47m▓[0;37m  [0;94m▄▄█[0;37m                    [0m",
    "[0;34m▄[0;94;44m▄[0;94m██▀[0;94;44m▀[0;94m███[0;37m [0;94;44m [0;94m███▀[0;94;44m▀[0;94m█[0;94;47m▓[0;36m▄[0;37m [0;94;44m [0;94m███▀[0;94;44m▀[0;94m█[0;94;47m▓[0;36m▄[0;37m [0;94;44m [0;94m███▀[0;94;44m▀[0;94m██[0;36m▄[0;37m [0;94;44m [0;94m███▀[0;94;44m▀[0;94m█[0;94;47m▓[0;36m▄[0;37m [0;94;44m [0;94m███▀[0;94;44m▀[0;94m█[0;94;47m▓[0;36m▄[0m",
    "[0;94;44m [0;94m███[0;37m [0;94;44m [0;94m███[0;37m [0;34m▄[0;94m▄▄▄▄[0;94;44m▄[0;94m███[0;37m [0;94;44m [0;94m███[0;37m [0;94;44m [0;94m███[0;37m [0;94;44m [0;94m███[0;37m [0;94;44m [0;94m███[0;37m [0;94;44m [0;94m███[0;34m▄[0;94;44m▄[0;94m██▀[0;37m [0;94;44m [0;94m███[0;37m [0;94;44m [0;94m███[0m",
    "[0;94;44m [0;94m███[0;37m [0;94;44m [0;94m███[0;37m [0;94;44m [0;94m███[0;37m [0;94;44m █[0;94m██[0;37m [0;94;44m [0;94m███[0;37m      [0;94;44m [0;94m███[0;37m [0;94;44m [0;94m███[0;37m [0;94;44m [0;94m███[0;37m [0;34m▄[0;94m▄▄[0;36m▄[0;37m [0;94;44m [0;94m███[0;37m [0;94;44m [0;94m███[0m",
    "[0;94;44m [0;94m███▄[0;94;44m▄[0;94m███[0;37m [0;94;44m [0;94m███▄[0;94;44m▄[0;94m███[0;37m [0;94;44m [0;94m███[0;37m      [0;94;44m [0;94m███[0;37m [0;94;44m [0;94m███[0;37m [0;94;44m [0;94m███▄[0;94;44m▄[0;94m██[0;94;47m▓[0;37m [0;94;44m [0;94m███[0;37m [0;94;44m [0;94m███[0m",
]
DARKEN_BANNER = "\n".join(re.sub(r"\[(?=[0-9;]+m)", "\033[", ln) for ln in DARKEN_RAW)


def _fix_stdio():
    if sys.platform == "win32":
        try:
            os.system("")
        except Exception:
            pass
    for stream in (sys.stdout, sys.stderr, sys.stdin):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def print_banner():
    print(DARKEN_BANNER)
    print(f"{CYAN}{'═' * 72}{RESET}")
    print(f"          {BOLD}{WHITE}Google AI Ultra 3-Step Injector (Billing 9.1.0){RESET}")
    print(f"                       {DIM}Powered by {YELLOW}arslon.ai{RESET}")
    print(f"{CYAN}{'═' * 72}{RESET}\n")


def get_states_dir() -> Path:
    candidates = [HERE / "states"]
    if sys.platform == "win32":
        local_app = os.environ.get("LOCALAPPDATA")
        if local_app:
            candidates.append(Path(local_app) / "GeminiUltra" / "states")
    candidates.append(Path(tempfile.gettempdir()) / "GeminiUltra" / "states")
    for c in candidates:
        try:
            c.mkdir(parents=True, exist_ok=True)
            probe = c / f".w_{os.getpid()}.tmp"
            probe.write_bytes(b"1")
            probe.unlink(missing_ok=True)
            return c
        except OSError:
            continue
    return Path(tempfile.gettempdir())


def _stage_badge(live_stage: str, products: list[str]) -> str:
    prods_str = ", ".join(products) if products else "none"
    if live_stage == "clean":
        return f"{CYAN}Clean Account{RESET} -> {WHITE}Ready for Step 1 (or Auto [1]){RESET}"
    if live_stage == STAGE_INITIAL:
        return f"{YELLOW}Step 1 Active{RESET} ({prods_str}) -> {GREEN}Ready for Step 2{RESET}"
    if live_stage == STAGE_ADD_ULTRA:
        return f"{YELLOW}Step 2 Active{RESET} ({prods_str}) -> {GREEN}Ready for Step 3{RESET}"
    if live_stage == "complete":
        return f"{GREEN}ULTRA ACTIVE{RESET} ({prods_str})"
    return f"{RED}Other Sub Active{RESET} ({prods_str})"


def print_dashboard(adb: AdbClient, dev_info: dict, sess: FridaSession, alias: str, base_sku: str, sync_res: dict):
    live = sync_res["live"]
    offers_summary = summarize_offers(sess._cached_offers)
    accts = ", ".join(dev_info.get("accounts") or ()) or "None"
    model = f"{dev_info.get('brand', '')} {dev_info.get('model', '')}".strip() or "Android"
    android_ver = dev_info.get("android", "")
    model_str = f"{model} (Android {android_ver}, {dev_info.get('abi', '?')})" if android_ver else model

    w = 90
    bar = "─" * w
    print(f"\n{BLUE}┌{bar}┐{RESET}")
    print(f"{BLUE}│{RESET}                           {BOLD}{WHITE}GOOGLE AI ULTRA — 3-STEP CONSOLE{RESET}                             {BLUE}│{RESET}")
    print(f"{BLUE}├{bar}┤{RESET}")
    print(f"{BLUE}│{RESET}  Device   : {WHITE}{adb.serial}{RESET}  |  {DIM}{model_str}{RESET}  |  Root: {GREEN}Yes{RESET}  |  G1 PID: {CYAN}{sess.g1_pid}{RESET}")
    print(f"{BLUE}│{RESET}  Account  : {GREEN}{accts}{RESET}   {DIM}(alias: {alias}){RESET}")
    print(f"{BLUE}│{RESET}  Base SKU : {CYAN}{base_sku}{RESET} ({base_label(base_sku)})  {DIM}— press 'b' to switch 30GB/100GB/200GB{RESET}")
    print(f"{BLUE}│{RESET}  Status   : {_stage_badge(live['stage'], live['products'])}")
    print(f"{BLUE}├{bar}┤{RESET}")
    print(f"{BLUE}│{RESET}  {BOLD}{MAGENTA}[Live Play Billing 9.1.0 Prices]{RESET}")
    for sku, label in (
        ("g1.30gb", "30GB Lite "),
        ("g1.100gb", "100GB Plus"),
        ("g1.200gb", "200GB     "),
        (GMAIL_SKU, "Gmail Add "),
        (ULTRA_SKU, "AI Ultra  "),
    ):
        ent = offers_summary.get(sku) or {}
        reg = ent.get("regular") or ""
        trials = ent.get("trials") or []
        marker = f"{GREEN}*{RESET}" if sku == base_sku else " "
        if reg:
            t_txt = f"  {DIM}(trials: {', '.join(trials)}){RESET}" if trials else ""
            print(f"{BLUE}│{RESET}  {marker} {WHITE}{sku:<19}{RESET} ({label}) : {GREEN}{reg}{RESET}{t_txt}")
        else:
            print(f"{BLUE}│{RESET}  {marker} {DIM}{sku:<19} ({label}) : Not returned{RESET}")

    print(f"{BLUE}├{bar}┤{RESET}")
    print(f"{BLUE}│{RESET}  {BOLD}Actions:{RESET}")
    print(f"{BLUE}│{RESET}   {GREEN}[1]{RESET}  Fast 3-Step Auto   : Auto-runs remaining steps (1 -> 2 -> 3) with instant detection")
    print(f"{BLUE}│{RESET}   {CYAN}[2]{RESET}  Step 1 Only        : {base_label(base_sku)} + Gmail Add On")
    print(f"{BLUE}│{RESET}   {CYAN}[3]{RESET}  Step 2 Only        : Keep {base_label(base_sku)}, replace Gmail -> AI Ultra ({GREEN}0 today{RESET})")
    print(f"{BLUE}│{RESET}   {CYAN}[4]{RESET}  Step 3 Only        : Remove {base_label(base_sku)}, keep AI Ultra Only ({GREEN}0 today{RESET})")
    print(f"{BLUE}│{RESET}   {YELLOW}[b]{RESET}  Switch Base SKU    : Toggle g1.30gb / g1.100gb / g1.200gb")
    print(f"{BLUE}│{RESET}   {YELLOW}[p]{RESET}  Refresh Offers/DB  : Re-query Play Billing offers & active subscriptions")
    print(f"{BLUE}│{RESET}   {YELLOW}[a]{RESET}  Switch Alias       : Change local state file name (current: {alias})")
    print(f"{BLUE}│{RESET}   {YELLOW}[c]{RESET}  Play Subscriptions : Open Subscriptions page on device (verify / cancel auto-renew)")
    print(f"{BLUE}│{RESET}   {YELLOW}[r]{RESET}  Re-attach Frida    : Restart Google One & refresh Billing 9.1.0 hook")
    print(f"{BLUE}│{RESET}   {RED}[q]{RESET}  Quit               : Clean up Frida & exit")
    print(f"{BLUE}└{bar}┘{RESET}\n")


def _poll_keypress_nonblocking() -> str | None:
    if sys.platform != "win32":
        return None
    try:
        import msvcrt
        if not msvcrt.kbhit():
            return None
        ch = msvcrt.getwch()
        if ch in ("\x00", "\xe0"):
            if msvcrt.kbhit():
                msvcrt.getwch()
            return None
        return ch
    except Exception:
        return None


def _print_stage_instructions(message: dict):
    stage = message["stage"]
    lbl = base_label(message.get("baseSku") or DEFAULT_BASE_SKU)
    print(f"\n{CYAN}{'─' * 72}{RESET}")
    if stage == STAGE_INITIAL:
        print(f"  {BOLD}{WHITE}STEP 1/3: {lbl} + Gmail Professional Add On{RESET}")
        print(f"  {YELLOW}Check on Play sheet:{RESET} Today's total & renewal price, then tap {GREEN}Subscribe{RESET}.")
    elif stage == STAGE_ADD_GMAIL:
        print(f"  {BOLD}{WHITE}RECOVERY (1B): Keep {lbl} + Attach Gmail Professional Add On{RESET}")
        print(f"  {YELLOW}Check on Play sheet:{RESET} {lbl} kept + Gmail Add On added -> tap {GREEN}Subscribe{RESET}.")
    elif stage == STAGE_ADD_BASE:
        print(f"  {BOLD}{WHITE}RECOVERY (1B): Keep Gmail Add On + Attach {lbl}{RESET}")
        print(f"  {YELLOW}Check on Play sheet:{RESET} Gmail Add On kept + {lbl} added -> tap {GREEN}Subscribe{RESET}.")
    elif stage == STAGE_ADD_ULTRA:
        print(f"  {BOLD}{WHITE}STEP 2/3: Keep {lbl} + Replace Gmail -> Google AI Ultra (30 TB){RESET}")
        print(f"  {YELLOW}Check on Play sheet:{RESET} Notice says {WHITE}\"removing Gmail Professional Add On\"{RESET}, today {GREEN}0.00{RESET} -> tap {GREEN}Subscribe{RESET}.")
    elif stage == STAGE_STRIP_BASE:
        print(f"  {BOLD}{WHITE}STEP 3/3: Remove {lbl}, Keep Google AI Ultra (30 TB) Only{RESET}")
        print(f"  {YELLOW}Check on Play sheet:{RESET} Notice says {WHITE}\"removing ...\"{RESET}, today {GREEN}0.00{RESET} -> tap {GREEN}Subscribe{RESET}.")
    print(f"  {DIM}Auto-detecting purchase in Play library.db... Press [c] to cancel or [Enter] to force check.{RESET}")
    print(f"{CYAN}{'─' * 72}{RESET}", flush=True)


def _match_stage_result(stage: str, purchases: list[dict], expected_products: list[str], prev_tokens: set[str], old_token: str, base_sku: str) -> dict | None:
    if stage == STAGE_STRIP_BASE:
        return select_strip_purchase(purchases, old_token, base_sku=base_sku)
    return select_stage_purchase(purchases, expected_products, prev_tokens)


def run_single_stage(sess: FridaSession, store: StateStore, stage: str, base_sku: str, interactive: bool = True) -> dict:
    # Sync state with live Play DB + cached/fresh offers first
    offers = sess._cached_offers or sess.query_offers(products_for_query(STAGE_INSPECT, base_sku))
    purchases_before = sess.read_purchases()
    sync_res = store.sync_from_live(purchases_before, offers, preferred_base=base_sku)
    live = sync_res["live"]
    state = sync_res["state"]
    if live["stage"] in (STAGE_INITIAL, STAGE_ADD_ULTRA, "base-only", "complete"):
        active_base = live["base_sku"]
    else:
        active_base = base_sku or resolve_base_sku(state)

    validate_stage_state(stage, state, active_base, auto_renewing=live.get("auto_renewing", True))
    needed_prods = products_for_query(stage, active_base)
    offers = sess.query_offers(needed_prods)
    message = build_launch_message(stage, offers, state, active_base)

    prev_tokens = {r.get("purchaseToken") for r in purchases_before if r.get("purchaseToken")}
    if message["oldToken"]:
        prev_tokens.add(message["oldToken"])

    info(f"Launching Play checkout for '{stage}' (base={active_base})...")
    sess.launch(message)
    _print_stage_instructions(message)

    purchase = None
    last_db_check = 0.0
    start_t = time.monotonic()
    cb_cancel_seen = False

    while True:
        now = time.monotonic()

        # Check Play Billing PurchasesUpdatedListener callback
        cb = sess.poll_purchase_cb()
        if cb is not None:
            code = cb.get("code")
            if code == 0:
                ok("Play Billing returned RESULT_OK! Verifying order in library.db...")
                for _ in range(8):
                    purchase = _match_stage_result(
                        stage, sess.read_purchases(), message["expectedProducts"], prev_tokens, message["oldToken"], active_base
                    )
                    if purchase:
                        break
                    time.sleep(0.8)
                if purchase:
                    break
            elif code == 1:
                if not cb_cancel_seen:
                    cb_cancel_seen = True
                    warn("Play checkout was closed/cancelled (RESULT_CANCELED). Checking library.db once...")
                    purchase = _match_stage_result(
                        stage, sess.read_purchases(), message["expectedProducts"], prev_tokens, message["oldToken"], active_base
                    )
                    if purchase:
                        break
                    if interactive:
                        try:
                            ans = input(f"{YELLOW}Checkout cancelled. Re-open stage '{stage}' [r], force check [y], or abort [N]? {RESET}").strip().lower()
                        except EOFError:
                            ans = ""
                        if ans == "r":
                            sess.launch(message)
                            _print_stage_instructions(message)
                            cb_cancel_seen = False
                            continue
                        if ans in ("y", "yes", "\u0443"):
                            purchase = _match_stage_result(
                                stage, sess.read_purchases(), message["expectedProducts"], prev_tokens, message["oldToken"], active_base
                            )
                            if purchase:
                                break
                        raise UserAborted(f"Stage '{stage}' cancelled by user.")
                    raise UserAborted(f"Stage '{stage}' cancelled in Play.")
            else:
                warn(f"Play Billing callback code={code} ({cb.get('message', '')})")

        # Periodic live library.db poll every 1.4s
        if now - last_db_check >= 1.4:
            last_db_check = now
            purchase = _match_stage_result(
                stage, sess.read_purchases(), message["expectedProducts"], prev_tokens, message["oldToken"], active_base
            )
            if purchase:
                ok(f"Detected completed order in library.db ({time.monotonic() - start_t:.1f}s)!")
                break

        # Non-blocking keyboard control (Windows)
        if interactive:
            key = _poll_keypress_nonblocking()
            if key:
                low = key.lower()
                if low in ("c", "q", "n", "\x1b"):
                    print()
                    raise UserAborted(f"Cancelled waiting during stage '{stage}'.")
                if key in ("\r", "\n") or low in ("y", "\u0443"):
                    info("Checking library.db now...")
                    purchase = _match_stage_result(
                        stage, sess.read_purchases(), message["expectedProducts"], prev_tokens, message["oldToken"], active_base
                    )
                    if purchase:
                        break
                    warn("Order not yet reflected in library.db; still watching (or press 'c' to cancel)...")

        time.sleep(0.25)

    offer_tokens = {row["product"]: row["offerToken"] for row in message["items"]}
    saved = store.record(purchase, offer_tokens, stage, base_sku=active_base)
    ok(f"Stage '{stage}' complete! Active products: {saved['products']} (order: {purchase.get('orderId', '?')})")
    return saved


def run_auto_flow(sess: FridaSession, store: StateStore, base_sku: str):
    offers = sess.query_offers(products_for_query(STAGE_INSPECT, base_sku))
    sync_res = store.sync_from_live(sess.read_purchases(), offers, preferred_base=base_sku)
    live = sync_res["live"]

    if live["stage"] == "complete":
        ok(f"This account ALREADY has Google AI Ultra active ({live['products']})!")
        return
    if live["stage"] == "other":
        warn(f"Account already has a non-Plan-A Google One subscription: {live['products']}")
        return
    if live["stage"] != "clean" and not live.get("auto_renewing", True):
        raise StateError(
            "Subscription is cancelled (auto-renew OFF). Open Play Subscriptions, tap 'Resubscribe', then resume."
        )

    plan = auto_stages_from(live["stage"])
    active_base = live["base_sku"] if live["stage"] not in ("clean", "gmail-only") else base_sku
    info(f"Starting Fast Auto Flow from '{live['stage']}' -> stages {plan} (base={active_base})")

    for stg in plan:
        run_single_stage(sess, store, stg, active_base, interactive=True)
        # Brief settle pause between stages in the same Play session
        if stg != STAGE_STRIP_BASE:
            time.sleep(0.8)

    ok("ALL 3 STAGES COMPLETE! Open Google One to confirm Ultra (30 TB) and cancel auto-renew in Play Subscriptions.")


def parse_args(argv=None):
    p = argparse.ArgumentParser(description="Google AI Ultra 3-Step Injector (arslon.ai)")
    p.add_argument("--cli", action="store_true", help="Launch terminal CLI mode instead of desktop GUI")
    p.add_argument("-s", "--serial", default=os.environ.get("ANDROID_SERIAL") or "", help="ADB device serial")
    p.add_argument("--alias", default="", help="State alias (default: auto from Google email)")
    p.add_argument("--base-sku", default="", choices=("",) + BASE_SKU_CHOICES, help="Base storage SKU")
    p.add_argument("--stage", default="", choices=("", STAGE_INSPECT, STAGE_INITIAL, STAGE_ADD_ULTRA, STAGE_STRIP_BASE, STAGE_AUTO),
                   help="Run a specific stage directly in CLI mode")
    p.add_argument("--no-update", action="store_true", help="Skip automatic GitHub update check")
    return p.parse_args(argv)


def _write_crash_log(reason: str, tb_text: str = "") -> Path | None:
    stamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    payload = f"=== Gemini Ultra Crash Log ({stamp}) ===\nReason: {reason}\n\n{tb_text}\n"
    for cand in (HERE / "Gemini_error.log", Path(tempfile.gettempdir()) / "Gemini_error.log"):
        try:
            with cand.open("a", encoding="utf-8") as f:
                f.write(payload)
            return cand
        except OSError:
            continue
    return None


def _pause_before_exit():
    try:
        if sys.stdin and sys.stdin.isatty():
            input(f"\n{YELLOW}Press Enter to close...{RESET}")
    except (EOFError, KeyboardInterrupt, OSError):
        pass


def _run_app():
    _fix_stdio()
    args = parse_args()
    print_banner()
    if not args.no_update:
        def cli_log(lvl, msg):
            ({"info": info, "ok": ok, "warn": warn, "fail": fail}.get(lvl, info))(msg)
        if check_and_apply_update(log_cb=cli_log):
            sys.exit(0)

    adb = AdbClient(serial=args.serial)
    info(f"adb: {adb.exe}")
    serial = adb.pick()
    ok(f"Connected device: {serial}")
    ensure_root(adb)
    ok(f"Root access: active ({'direct adbd' if adb.direct_root else 'su'})")

    dev_info = get_device_info(adb)
    accts = dev_info.get("accounts") or []
    ok(f"Google Account: {', '.join(accts) if accts else 'None detected'}")

    states_dir = get_states_dir()
    alias = sanitize_alias(args.alias or (accts[0] if accts else DEFAULT_ALIAS))
    store = StateStore(states_dir / f"{alias}.json")

    sess = FridaSession(adb)
    info("Preparing Billing 9.1.0 module & frida-server...")
    sess.ensure_environment(dev_info)
    ok(f"frida-server {sess.frida_ver} ready")

    try:
        info("Attaching to Google One (fast attach)...")
        try:
            pid = sess.attach(restart_g1=False)
        except Exception:
            info("Restarting Google One cleanly and re-attaching...")
            pid = sess.attach(restart_g1=True)
        ok(f"Billing 9.1.0 ready (Google One PID: {pid})")

        base_sku = args.base_sku or resolve_base_sku(store.load())
        info("Syncing live offers & Play library.db...")
        offers = sess.query_offers(products_for_query(STAGE_INSPECT, base_sku))
        sync_res = store.sync_from_live(sess.read_purchases(), offers, preferred_base=base_sku)
        if not args.base_sku:
            base_sku = sync_res["live"]["base_sku"]

        if args.stage:
            if args.stage == STAGE_INSPECT:
                print_dashboard(adb, dev_info, sess, alias, base_sku, sync_res)
                return
            if args.stage == STAGE_AUTO:
                run_auto_flow(sess, store, base_sku)
            else:
                run_single_stage(sess, store, args.stage, base_sku, interactive=True)
            return

        while True:
            print_dashboard(adb, dev_info, sess, alias, base_sku, sync_res)
            try:
                raw = input(f"{BOLD}{CYAN}>{RESET} ").strip()
            except EOFError:
                break
            if not raw:
                continue
            low = raw.lower()
            if low in ("q", "quit", "exit"):
                break
            try:
                if low == "1":
                    run_auto_flow(sess, store, base_sku)
                elif low == "2":
                    run_single_stage(sess, store, STAGE_INITIAL, base_sku, interactive=True)
                elif low == "3":
                    run_single_stage(sess, store, STAGE_ADD_ULTRA, base_sku, interactive=True)
                elif low == "4":
                    run_single_stage(sess, store, STAGE_STRIP_BASE, base_sku, interactive=True)
                elif low == "b":
                    idx = (BASE_SKU_CHOICES.index(base_sku) + 1) % len(BASE_SKU_CHOICES) if base_sku in BASE_SKU_CHOICES else 0
                    base_sku = BASE_SKU_CHOICES[idx]
                    ok(f"Switched Base SKU -> {base_sku} ({base_label(base_sku)})")
                elif low == "p":
                    info("Refreshing live offers & subscription DB...")
                elif low == "a":
                    new_a = input(f"{YELLOW}Enter alias [{alias}]: {RESET}").strip()
                    if new_a:
                        alias = sanitize_alias(new_a)
                        store = StateStore(states_dir / f"{alias}.json")
                        ok(f"Active alias -> {alias}")
                elif low == "c":
                    sess.open_play_subscriptions()
                    ok("Opened Google Play Subscriptions on device.")
                    continue
                elif low == "r":
                    info("Restarting Google One & re-attaching...")
                    sess.attach(restart_g1=True)
                else:
                    warn("Unknown command. Choose 1-4, b, p, a, c, r, or q.")
                    continue

                offers = sess.query_offers(products_for_query(STAGE_INSPECT, base_sku))
                sync_res = store.sync_from_live(sess.read_purchases(), offers, preferred_base=base_sku)
            except UserAborted as exc:
                warn(str(exc))
                offers = sess._cached_offers or sess.query_offers(products_for_query(STAGE_INSPECT, base_sku))
                sync_res = store.sync_from_live(sess.read_purchases(), offers, preferred_base=base_sku)
            except (OfferSelectionError, StateError, RuntimeError) as exc:
                fail(str(exc))
    finally:
        sess.close(stop_server=True)
        info("Session closed and Frida cleaned up.")


def parse_args_safe():
    p = argparse.ArgumentParser(add_help=False)
    p.add_argument("--cli", action="store_true")
    p.add_argument("--stage", default="")
    return p.parse_known_args()


def main():
    args, _unknown = parse_args_safe()
    if not args.cli and not args.stage:
        from ui_app import launch_gui
        launch_gui()
        return
    non_interactive = "--stage" in sys.argv
    try:
        _run_app()
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else (1 if exc.code else 0)
        if code != 0 and not non_interactive:
            _pause_before_exit()
        raise
    except KeyboardInterrupt:
        print()
        sys.exit(0)
    except StateError as exc:
        fail(str(exc))
        log_path = _write_crash_log(repr(exc), traceback.format_exc())
        if log_path:
            print(f"{DIM}[i] Diagnostic log: {log_path}{RESET}", flush=True)
        if not non_interactive:
            _pause_before_exit()
        sys.exit(1)
    except Exception as exc:
        tb = traceback.format_exc()
        fail(str(exc))
        print(f"{DIM}{tb}{RESET}", flush=True)
        log_path = _write_crash_log(repr(exc), tb)
        if log_path:
            warn(f"Crash log saved: {log_path}")
        if not non_interactive:
            _pause_before_exit()
        sys.exit(1)


if __name__ == "__main__":
    main()
